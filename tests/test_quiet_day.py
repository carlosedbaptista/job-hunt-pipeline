"""A quiet day (nothing new to evaluate) is a healthy run, not a failure.

Until 2026-12-08 digest_generator exited 1 when the evaluator wrote its
deliberate empty list. The scheduled run went red, the dashboard and the
orchestrator were skipped, and digest_latest.json stayed the PREVIOUS run's,
so the quiet-day heartbeat in email_notifier could never fire.
"""
import json
import os
import runpy

import pytest

import digest_generator
import email_notifier

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "agents", "digest_generator.py")


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    os.makedirs("digests", exist_ok=True)
    return tmp_path


def _write_evaluations(records):
    with open("digests/job_evaluations_latest.json", "w", encoding="utf-8") as f:
        json.dump(records, f)


class TestQuietDayDigest:
    def test_empty_evaluations_produce_an_empty_digest(self, workdir):
        _write_evaluations([])
        digest, top_jobs = digest_generator.generate_digest()
        assert digest["total_evaluated"] == 0
        assert top_jobs == []
        text = digest_generator.format_digest_text(digest, top_jobs)
        assert "Total jobs evaluated: 0" in text
        assert "Quiet day" in text

    def test_missing_evaluations_file_is_still_a_failure(self, workdir):
        """No file at all means the evaluator never ran -- that must stay loud."""
        assert digest_generator.generate_digest() is None

    def test_script_exits_zero_and_replaces_the_previous_digest(self, workdir):
        stale = {"generated_at": "2026-12-05T09:00:00", "total_evaluated": 3,
                 "top_jobs": [{"score": 80}]}
        with open("digests/digest_latest.json", "w", encoding="utf-8") as f:
            json.dump(stale, f)
        _write_evaluations([])

        runpy.run_path(SCRIPT, run_name="__main__")  # SystemExit would fail the test

        with open("digests/digest_latest.json", encoding="utf-8") as f:
            latest = json.load(f)
        assert latest["total_evaluated"] == 0
        assert latest["top_jobs"] == []

    def test_script_without_evaluations_file_exits_non_zero(self, workdir):
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(SCRIPT, run_name="__main__")
        assert exc.value.code == 1


class TestQuietDayReachesTheHeartbeat:
    def test_notifier_sends_the_heartbeat_not_the_previous_top_jobs(self, workdir, monkeypatch):
        _write_evaluations([])
        runpy.run_path(SCRIPT, run_name="__main__")

        sent = {}
        monkeypatch.setattr(email_notifier, "send_quiet_day_heartbeat",
                            lambda digest: sent.setdefault("heartbeat", digest) or True)
        monkeypatch.setattr(email_notifier, "send_email",
                            lambda *a, **k: pytest.fail("a full digest e-mail was sent on a quiet day"))
        assert email_notifier.notify_digest()
        assert sent["heartbeat"]["total_evaluated"] == 0
