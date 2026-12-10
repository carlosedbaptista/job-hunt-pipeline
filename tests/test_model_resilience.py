"""
test_model_resilience.py -- Pins the phase 2 Kimi resilience layer.

Kimi is the model provider; no other provider is integrated. When the Kimi
account ran out of balance, every evaluation failed for ten weeks, so these
tests pin how Kimi calls now behave, with scripted fake model attempts. No
network, no real key, no personal data: every prompt below is fictional.

  * the primary Kimi model is tried first, then the optional fallback
    Kimi model on the same account;
  * transient errors (429 rate limit, 5xx) retry the same model a bounded
    number of times, then fall through to the fallback model;
  * permanent errors (auth, quota/billing, unknown model) are never
    retried on that model and move straight to the fallback model;
  * the run budget caps calls, and a cost cap with an unpriced model
    fails closed instead of pretending to enforce it;
  * the attempt trace records source/model/latency/tokens/cost and never
    prompts, profile data or keys;
  * no Kimi key, or Kimi not answering at all, raises. Nothing is
    fabricated.
"""
import json

import pytest

import kimi_client
import model_resilience as mp
import pricing
from kimi_client import KimiClient
from model_resilience import (BudgetExceeded, KimiResilience, ModelAttempt,
                              ModelCallError, RunBudget)

MESSAGES = [{"role": "user", "content": "fictional prompt about a fictional job"}]


@pytest.fixture(autouse=True)
def _clean_trace(monkeypatch):
    monkeypatch.setattr(mp, "SESSION_TRACE", [])
    pricing._cache = None
    yield
    pricing._cache = None


def _ok(content="ok", model="m", prompt=10, completion=5):
    return {"content": content, "tool_calls": [],
            "usage": {"prompt_tokens": prompt,
                      "completion_tokens": completion},
            "model": model}


class Scripted:
    """A provider replaying a queue of results/exceptions, counting calls."""

    def __init__(self, name, model, script):
        self.name = name
        self.model = model
        self.script = list(script)
        self.calls = 0

    def complete_once(self, messages, model=None, **kwargs):
        self.calls += 1
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _err(name, status, text, kind=None, retry_after=None):
    return ModelCallError(name, text, status=status,
                         kind=kind or mp.classify(status, text),
                         retry_after=retry_after)


def _router(providers, **kwargs):
    kwargs.setdefault("sleep", lambda seconds: None)
    return KimiResilience(providers, **kwargs)


class TestFallbackModelOrder:
    def test_primary_model_wins_when_it_answers(self):
        first = Scripted("kimi", "kimi-primary", [_ok("from first", "kimi-primary")])
        second = Scripted("kimi-fallback", "kimi-fallback-model", [_ok("from second", "kimi-fallback-model")])
        out = _router([first, second]).chat_completion(MESSAGES)
        assert out["content"] == "from first"
        assert out["provider"] == "kimi"
        assert second.calls == 0

    def test_permanent_error_moves_to_fallback_model_without_retry(self):
        first = Scripted("kimi", "kimi-primary", [
            _err("kimi", 401, "HTTP 401 invalid api key")])
        second = Scripted("kimi-fallback", "kimi-fallback-model", [_ok("rescued", "kimi-fallback-model")])
        out = _router([first, second]).chat_completion(MESSAGES)
        assert out["content"] == "rescued"
        assert first.calls == 1, "auth errors do not fix themselves on retry"
        assert second.calls == 1

    def test_quota_429_is_permanent_for_that_account_only(self):
        first = Scripted("kimi", "kimi-primary", [
            _err("kimi", 429,
                 "HTTP 429 exceeded_current_quota_error: insufficient balance")])
        second = Scripted("kimi-fallback", "kimi-fallback-model", [_ok("rescued", "kimi-fallback-model")])
        out = _router([first, second]).chat_completion(MESSAGES)
        assert out["model"] == "kimi-fallback-model"
        assert first.calls == 1

    def test_unknown_model_404_moves_on(self):
        first = Scripted("kimi", "kimi-primary", [
            _err("kimi", 404, "HTTP 404 model not found")])
        second = Scripted("kimi-fallback", "kimi-fallback-model", [_ok("rescued", "kimi-fallback-model")])
        assert _router([first, second]).chat_completion(MESSAGES)["model"] == "kimi-fallback-model"
        assert first.calls == 1


class TestTransientRetry:
    def test_rate_limit_429_retries_then_recovers(self):
        sleeps = []
        provider = Scripted("kimi", "kimi-primary", [
            _err("kimi", 429, "HTTP 429 rate_limit_reached_error"),
            _ok("recovered", "kimi-primary")])
        router = KimiResilience([provider], sleep=sleeps.append)
        assert router.chat_completion(MESSAGES)["content"] == "recovered"
        assert provider.calls == 2
        assert sleeps == [2]

    def test_5xx_retries_are_bounded_then_fall_through(self):
        first = Scripted("kimi", "kimi-primary", [
            _err("kimi", 503, "HTTP 503 overloaded")] * 3)
        second = Scripted("kimi-fallback", "kimi-fallback-model", [_ok("rescued", "kimi-fallback-model")])
        out = _router([first, second]).chat_completion(MESSAGES)
        assert out["model"] == "kimi-fallback-model"
        assert first.calls == 3, "bounded: three attempts, never a loop"

    def test_retry_after_hint_is_honoured(self):
        sleeps = []
        provider = Scripted("kimi", "kimi-primary", [
            _err("kimi", 429, "HTTP 429 rate limit", retry_after=9.0),
            _ok("recovered", "kimi-primary")])
        KimiResilience([provider], sleep=sleeps.append).chat_completion(MESSAGES)
        assert sleeps == [9.0]


class TestFailClosed:
    def test_no_kimi_model_configured_raises(self):
        with pytest.raises(ModelCallError, match="no Kimi model"):
            _router([]).chat_completion(MESSAGES)

    def test_kimi_not_answering_raises_with_each_reason(self):
        first = Scripted("kimi", "kimi-primary", [
            _err("kimi", 401, "HTTP 401 invalid api key")])
        second = Scripted("kimi-fallback", "kimi-fallback-model", [
            _err("kimi-fallback", 429, "HTTP 429 exceeded_current_quota_error: quota")])
        with pytest.raises(RuntimeError) as exc:
            _router([first, second]).chat_completion(MESSAGES)
        assert "kimi:" in str(exc.value)
        assert "kimi-fallback" in str(exc.value)
        assert "exceeded_current_quota_error" in str(exc.value)

    def test_explicit_model_must_be_configured(self):
        attempts = [Scripted("kimi", "kimi-primary", [_ok()]),
                    Scripted("kimi-fallback", "kimi-fallback-model", [_ok()])]
        with pytest.raises(ModelCallError, match="not configured"):
            _router(attempts).chat_completion(MESSAGES, model="nope-1")

    def test_explicit_model_selects_its_provider(self):
        first = Scripted("kimi", "kimi-primary", [_ok("primary answer", "kimi-primary")])
        second = Scripted("kimi-fallback", "kimi-fallback-model", [_ok("fallback answer", "kimi-fallback-model")])
        out = _router([first, second]).chat_completion(MESSAGES, model="kimi-fallback-model")
        assert out["content"] == "fallback answer"
        assert first.calls == 0


class TestBudget:
    def test_call_cap_refuses_before_the_extra_call(self):
        provider = Scripted("kimi", "kimi-primary", [_ok(), _ok(), _ok()])
        router = _router([provider], budget=RunBudget(max_calls=2))
        router.chat_completion(MESSAGES)
        router.chat_completion(MESSAGES)
        with pytest.raises(BudgetExceeded, match="budget exhausted"):
            router.chat_completion(MESSAGES)
        assert provider.calls == 2

    def test_retries_count_against_the_call_cap(self):
        provider = Scripted("kimi", "kimi-primary", [
            _err("kimi", 503, "HTTP 503 overloaded"),
            _err("kimi", 503, "HTTP 503 overloaded"),
            _ok()])
        router = _router([provider], budget=RunBudget(max_calls=2))
        with pytest.raises(BudgetExceeded):
            router.chat_completion(MESSAGES)
        assert provider.calls == 2

    def test_cost_cap_with_unpriced_model_fails_closed(self, tmp_path, monkeypatch):
        table = tmp_path / "pricing.json"
        table.write_text(json.dumps({"models": {}}), encoding="utf-8")
        monkeypatch.setattr(pricing, "PRICING_PATH", str(table))
        provider = Scripted("kimi", "kimi-primary", [_ok()])
        router = _router([provider], budget=RunBudget(max_cost_usd=1.0))
        with pytest.raises(BudgetExceeded, match="no configured price"):
            router.chat_completion(MESSAGES)
        assert provider.calls == 0, "refused before spending anything"

    def test_cost_cap_stops_after_known_spend_reaches_it(self, tmp_path, monkeypatch):
        table = tmp_path / "pricing.json"
        table.write_text(json.dumps({"models": {"kimi-primary": {
            "input_per_1m_usd": 1.0, "output_per_1m_usd": 1.0}}}),
            encoding="utf-8")
        monkeypatch.setattr(pricing, "PRICING_PATH", str(table))
        # 10k in + 10k out at USD 1/1M = USD 0.02 per call; cap 0.03.
        provider = Scripted("kimi", "kimi-primary", [
            _ok(model="kimi-primary", prompt=10_000, completion=10_000)] * 3)
        router = _router([provider], budget=RunBudget(max_cost_usd=0.03))
        router.chat_completion(MESSAGES)
        router.chat_completion(MESSAGES)
        with pytest.raises(BudgetExceeded, match="known spend"):
            router.chat_completion(MESSAGES)
        assert provider.calls == 2


class TestTrace:
    def test_trace_records_metadata_and_never_content(self):
        first = Scripted("kimi", "kimi-primary", [
            _err("kimi", 503, "HTTP 503 overloaded")] * 3)
        second = Scripted("kimi-fallback", "kimi-fallback-model", [_ok("secret answer text", "kimi-fallback-model")])
        _router([first, second]).chat_completion(MESSAGES)
        trace = mp.trace_snapshot()
        assert [row["outcome"] for row in trace] == ["error"] * 3 + ["ok"]
        ok_row = trace[-1]
        assert ok_row["source"] == "kimi-fallback"
        assert ok_row["model"] == "kimi-fallback-model"
        assert ok_row["prompt_tokens"] == 10
        assert ok_row["completion_tokens"] == 5
        assert ok_row["latency_ms"] >= 0
        assert "cost_usd" in ok_row
        blob = json.dumps(trace)
        assert "fictional prompt" not in blob
        assert "secret answer" not in blob
        assert "api_key" not in blob


class TestEnvironmentWiring:
    def _clear(self, monkeypatch):
        for name in ("KIMI_API_KEY", "KIMI_MODEL", "KIMI_MODEL_FALLBACK",
                     "MODEL_RUN_MAX_CALLS", "MODEL_RUN_MAX_COST_USD"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(kimi_client, "KIMI_API_KEY", "")

    def test_no_kimi_key_fails_closed(self, monkeypatch):
        self._clear(monkeypatch)
        with pytest.raises(ValueError, match="KIMI_API_KEY not configured"):
            KimiClient()

    def test_kimi_only_single_model_by_default(self, monkeypatch):
        self._clear(monkeypatch)
        monkeypatch.setenv("KIMI_API_KEY", "fictional-kimi-key")
        client = KimiClient()
        assert [a.name for a in client.attempts] == ["kimi"]
        assert client.attempts[0].model == "kimi-k2.6"

    def test_fallback_model_joins_only_when_configured(self, monkeypatch):
        self._clear(monkeypatch)
        monkeypatch.setenv("KIMI_API_KEY", "fictional-kimi-key")
        monkeypatch.setenv("KIMI_MODEL_FALLBACK", "kimi-fallback-model")
        client = KimiClient()
        assert [a.name for a in client.attempts] == ["kimi", "kimi-fallback"]
        assert client.attempts[1].model == "kimi-fallback-model"

    def test_model_attempt_adapter(self):
        seen = {}

        def complete(messages, model=None, **kwargs):
            seen["model"] = model
            return _ok(model=model)

        attempt = ModelAttempt("kimi", "kimi-primary", complete)
        out = _router([attempt]).chat_completion(MESSAGES)
        assert seen["model"] == "kimi-primary"
        assert out["provider"] == "kimi"
