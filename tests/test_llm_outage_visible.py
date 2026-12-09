"""
test_llm_outage_visible.py -- Pins the fixes for the 2026-09-25 to
2026-12-06 Kimi outage.

For ten weeks every evaluation failed with HTTP 429 and the workflow stayed
green. Three things hid it, and each has a test class here:

  * the 429 body (Moonshot's `exceeded_current_quota_error`) was thrown away,
    and the agent runtime dropped the exception, so the stored record said
    only "Agent run failed at the API level";
  * the fail-loud guard compared ERROR against ALL evaluations, including
    NOT_EVALUATED ones that never called the API, so it never fired;
  * jobs are marked seen before scoring, so every failed job (the Hirewell
    "Product Engineer, AI" posting among them) was never tried again.

No network: HTTP is faked at the requests.Session level, the LLM client is
scripted, and every DB lives in tmp_path.
"""
import json
import os
import sqlite3

import pytest

import decision_agent as da
import deduplicator
import job_evaluator as je
import kimi_client
import tracker_updater
from agent_runtime import run_agent
from kimi_client import KimiAPIError, KimiClient


# ─── fakes ───────────────────────────────────────────────────────────────────

class FakeResponse:
    def __init__(self, status, body=None, text=None, headers=None):
        self.status_code = status
        self._body = body
        self.text = text if text is not None else json.dumps(body or {})
        self.headers = headers or {}
        self.reason = "Too Many Requests" if status == 429 else "Error"

    def json(self):
        if self._body is None:
            raise ValueError("no JSON")
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise AssertionError("raise_for_status must not be relied on")


QUOTA_BODY = {"error": {
    "type": "exceeded_current_quota_error",
    "message": "Your account org-x is suspended, please check your plan and billing details"}}
RATE_BODY = {"error": {
    "type": "rate_limit_reached_error",
    "message": "Your account reached max request rate"}}
OK_BODY = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}}],
           "usage": {"prompt_tokens": 1, "completion_tokens": 1}, "model": "kimi-k2.6"}


@pytest.fixture
def http(monkeypatch):
    """Scripted responses for session.post; records every call and sleep."""
    box = {"responses": [], "posts": 0, "sleeps": []}

    def fake_post(self, url, headers=None, json=None, timeout=None):
        box["posts"] += 1
        return box["responses"].pop(0)

    monkeypatch.setattr(kimi_client.requests.Session, "post", fake_post)
    monkeypatch.setattr(kimi_client.time, "sleep", lambda s: box["sleeps"].append(s))
    return box


def _client():
    return KimiClient(api_key="test-key", base_url="https://example.test/v1")


MESSAGES = [{"role": "user", "content": "hi"}]


# ─── 1. the provider's reason survives ───────────────────────────────────────

class TestKimiErrorsCarryTheirBody:
    def test_quota_429_is_not_retried_and_names_the_cause(self, http):
        http["responses"] = [FakeResponse(429, QUOTA_BODY)]
        with pytest.raises(RuntimeError) as exc:
            _client().chat_completion(MESSAGES, model="kimi-k2.6")
        assert http["posts"] == 1, "an empty balance does not refill between retries"
        assert http["sleeps"] == []
        assert "exceeded_current_quota_error" in str(exc.value)
        assert "429" in str(exc.value)

    def test_rate_limit_429_is_retried_and_keeps_its_message(self, http):
        http["responses"] = [FakeResponse(429, RATE_BODY)] * 3
        with pytest.raises(RuntimeError) as exc:
            _client().chat_completion(MESSAGES, model="kimi-k2.6")
        assert http["posts"] == 3
        assert "rate_limit_reached_error" in str(exc.value)

    def test_rate_limit_recovers_on_a_later_attempt(self, http):
        http["responses"] = [FakeResponse(429, RATE_BODY), FakeResponse(200, OK_BODY)]
        out = _client().chat_completion(MESSAGES, model="kimi-k2.6")
        assert out["content"] == "hi"
        assert http["posts"] == 2

    def test_retry_after_is_honoured_and_capped(self, http):
        http["responses"] = [FakeResponse(429, RATE_BODY, headers={"Retry-After": "9"}),
                             FakeResponse(429, RATE_BODY, headers={"Retry-After": "3600"}),
                             FakeResponse(200, OK_BODY)]
        _client().chat_completion(MESSAGES, model="kimi-k2.6")
        assert http["sleeps"] == [9.0, kimi_client.MAX_RETRY_AFTER_SEC]

    def test_non_json_server_error_keeps_its_text(self, http):
        http["responses"] = [FakeResponse(502, None, text="upstream gateway down")] * 3
        with pytest.raises(RuntimeError) as exc:
            _client().chat_completion(MESSAGES, model="kimi-k2.6")
        assert "upstream gateway down" in str(exc.value)

    def test_error_classification(self):
        assert KimiAPIError(429, "exceeded_current_quota_error", "x").fatal
        assert KimiAPIError(403, "", "Your account is not active").fatal
        assert not KimiAPIError(429, "rate_limit_reached_error", "slow down").fatal
        assert not KimiAPIError(429, "engine_overloaded_error", "busy").fatal


class TestRuntimeKeepsTheError:
    class Boom:
        def chat_completion(self, *a, **k):
            raise RuntimeError("Kimi failed after all models: HTTP 429 exceeded_current_quota_error: suspended")

    class Fine:
        def chat_completion(self, *a, **k):
            return {"content": "ok", "tool_calls": [], "usage": {}, "model": "fake"}

    def test_error_text_is_returned(self):
        result = run_agent(self.Boom(), "sys", "user", [])
        assert result["stopped_reason"] == "error"
        assert "exceeded_current_quota_error" in result["error"]
        assert result["error"].startswith("RuntimeError: ")

    def test_no_error_key_value_on_success(self):
        assert run_agent(self.Fine(), "sys", "user", [])["error"] is None


# ─── shared agent-mode setup ─────────────────────────────────────────────────

GOOD_DESC = ("Build LLM agent workflows and data pipelines in Python and SQL. "
             "English is our working language. ") * 6


def _job(description=GOOD_DESC, **overrides):
    job = {"company": "ACME", "title": "AI Platform Engineer",
           "location": "Zurich", "url": "https://x/1", "portal": "test",
           "description": description}
    job.update(overrides)
    return job


class Scripted:
    def __init__(self, responses):
        self.responses = list(responses)

    def chat_completion(self, *a, **k):
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def _decide(score=85):
    args = json.dumps({"score": score, "decision": "APPLY", "rationale": "fits",
                       "concerns": [], "hard_blockers": [],
                       "language_requirement": "none"})
    return {"content": None, "usage": {}, "model": "fake",
            "tool_calls": [{"id": "c1", "type": "function",
                            "function": {"name": "record_decision", "arguments": args}}]}


def _final():
    return {"content": "done", "tool_calls": [], "usage": {}, "model": "fake"}


QUOTA_ERR = RuntimeError("Kimi failed after all models: HTTP 429 "
                         "exceeded_current_quota_error: account suspended")


@pytest.fixture
def agent_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("EVALUATION_MODE", "agent")
    monkeypatch.setattr(je, "PROFILE_IS_FALLBACK", False)
    monkeypatch.setattr(da.time, "sleep", lambda *_: None)
    monkeypatch.setattr(tracker_updater, "DB_PATH", str(tmp_path / "tracker.db"))
    os.makedirs("digests", exist_ok=True)
    return tmp_path


def _inject(monkeypatch, *clients):
    queue = list(clients)
    monkeypatch.setattr(da, "KimiClient", lambda *a, **k: queue.pop(0))


def _write_jobs(jobs):
    with open("digests/new_jobs_latest.json", "w", encoding="utf-8") as f:
        json.dump(jobs, f)


class TestErrorRecordsSayWhy:
    def test_agent_record_carries_the_provider_reason(self, agent_env, monkeypatch):
        _inject(monkeypatch, Scripted([QUOTA_ERR]))
        rec = da.evaluate_job(_job())
        assert rec["decision"] == "ERROR"
        assert rec["score"] is None
        assert "exceeded_current_quota_error" in rec["red_flags"][0]
        assert rec["retry_next_run"] is True

    def test_a_rejected_request_is_not_queued_for_retry(self, agent_env, monkeypatch):
        _inject(monkeypatch, Scripted([RuntimeError(
            "Kimi failed after all models: HTTP 400 content_filter: high risk")]))
        rec = da.evaluate_job(_job())
        assert rec["decision"] == "ERROR"
        assert rec["retry_next_run"] is False

    def test_a_model_that_never_decides_is_not_queued_for_retry(
            self, agent_env, monkeypatch):
        monkeypatch.setenv("AGENT_MAX_ITERATIONS", "1")
        _inject(monkeypatch, Scripted([_final(), _final(), _final()]))
        rec = da.evaluate_job(_job())
        assert rec["decision"] == "ERROR"
        assert rec["retry_next_run"] is False


# ─── 2. the guard fires on the outage's real shape ───────────────────────────

class TestFailLoudCountsOnlyAttempts:
    @pytest.mark.parametrize("decisions, expected", [
        (["ERROR", "NOT_EVALUATED", "NOT_EVALUATED"], True),   # the outage
        (["ERROR", "ERROR"], True),
        (["ERROR", "APPLY", "NOT_EVALUATED"], False),           # partial failure
        (["NOT_EVALUATED", "NOT_EVALUATED"], False),            # no call was made
        ([], False),
    ])
    def test_all_attempted_failed(self, decisions, expected):
        assert je.all_attempted_failed([{"decision": d} for d in decisions]) is expected

    def test_agent_main_exits_1_when_errors_hide_behind_not_evaluated(
            self, agent_env, monkeypatch):
        _write_jobs([_job(url="https://x/1"),
                     _job("too short", company="Blind AG", url="https://x/2")])
        _inject(monkeypatch, Scripted([QUOTA_ERR]))
        with pytest.raises(SystemExit) as exc:
            da.main()
        assert exc.value.code == 1

    def test_rules_main_exits_1_when_errors_hide_behind_not_evaluated(
            self, agent_env, monkeypatch):
        monkeypatch.setenv("EVALUATION_MODE", "rules")

        def down(*a, **k):
            raise QUOTA_ERR
        monkeypatch.setattr(je, "call_kimi_json", down)
        monkeypatch.setattr(je.time, "sleep", lambda *_: None)
        _write_jobs([_job(url="https://x/1"),
                     _job("too short", company="Blind AG", url="https://x/2")])
        with pytest.raises(SystemExit) as exc:
            je.main()
        assert exc.value.code == 1


# ─── 3. failed jobs come back ────────────────────────────────────────────────

def _seed_seen(db_path, jobs, status="new"):
    deduplicator.init_db(db_path)
    conn = sqlite3.connect(db_path)
    for j in jobs:
        h = deduplicator.make_hash(j["company"], j["title"], j["location"])
        conn.execute("INSERT INTO seen_jobs (hash, company, title, location, status) "
                     "VALUES (?, ?, ?, ?, ?)", (h, j["company"], j["title"], j["location"], status))
    conn.commit()
    conn.close()


def _seen_companies(db_path):
    conn = sqlite3.connect(db_path)
    rows = {r[0] for r in conn.execute("SELECT company FROM seen_jobs")}
    conn.close()
    return rows


class TestFailedJobsAreReleased:
    def test_forget_jobs_removes_only_new_rows(self, tmp_path):
        db = str(tmp_path / "jobs.db")
        _seed_seen(db, [_job(company="Gone AG")])
        _seed_seen(db, [_job(company="Applied AG")], status="applied")
        removed = deduplicator.forget_jobs(
            [_job(company="Gone AG"), _job(company="Applied AG")], db_path=db)
        assert removed == 1
        assert _seen_companies(db) == {"Applied AG"}

    def test_forget_jobs_prefers_the_stored_hash(self, tmp_path):
        db = str(tmp_path / "jobs.db")
        _seed_seen(db, [_job(company="Hash AG")])
        h = deduplicator.make_hash("Hash AG", "AI Platform Engineer", "Zurich")
        # Fields changed after ingestion (e.g. a backfilled location): the
        # ingest-time hash still identifies the row.
        job = _job(company="Hash AG", location="Somewhere else", hash=h)
        assert deduplicator.forget_jobs([job], db_path=db) == 1

    def test_missing_db_is_not_created(self, tmp_path):
        db = str(tmp_path / "nope" / "jobs.db")
        assert deduplicator.forget_jobs([_job()], db_path=db) == 0
        assert not os.path.exists(db)

    def test_main_releases_failed_job_and_keeps_scored_one(self, agent_env, monkeypatch):
        ok, failed = _job(company="Scored AG"), _job(company="Hirelike AG")
        _seed_seen(deduplicator.DB_PATH, [ok, failed])
        _write_jobs([ok, failed])
        _inject(monkeypatch, Scripted([_decide(), _final()]), Scripted([QUOTA_ERR]))
        da.main()  # one success: no exit
        assert _seen_companies(deduplicator.DB_PATH) == {"Scored AG"}
