"""The pipeline drafts; it never sends anything to an employer.

The README and the author's CV both say "nothing is sent automatically".
This file turns that sentence into something CI checks:

1. Behaviour: every code path that sends mail is run against a fake SMTP
   server, with a recruiter address deliberately present in its input. The
   only envelope recipient ever allowed is GMAIL_RECIPIENT, the candidate.
2. Structure: no module outside a short allowlist can open an SMTP
   connection, make an HTTP write call, or drive a browser. A new outbound
   channel has to be added to an allowlist here, on purpose, in review.
"""
import ast
import json
import os
import sqlite3
import smtplib
import sys
from datetime import datetime, timedelta, timezone
from email import message_from_string
from email.utils import getaddresses

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CANDIDATE = "candidate@example.invalid"
SENDER = "pipeline-bot@example.invalid"
RECRUITER = "recruiter@employer.example"


class FakeSMTP:
    """Records every envelope instead of talking to a server."""
    sent = []

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def ehlo(self, *a, **k):
        pass

    def starttls(self, *a, **k):
        pass

    def login(self, *a, **k):
        pass

    def quit(self):
        pass

    def sendmail(self, from_addr, to_addrs, msg):
        to = [to_addrs] if isinstance(to_addrs, str) else list(to_addrs)
        FakeSMTP.sent.append({"to": to, "msg": msg})
        return {}

    def send_message(self, msg, from_addr=None, to_addrs=None):
        to = to_addrs or [a for _, a in getaddresses(
            msg.get_all("To", []) + msg.get_all("Cc", []) + msg.get_all("Bcc", []))]
        return self.sendmail(from_addr, to, msg.as_string())


@pytest.fixture
def outbox(monkeypatch, tmp_path):
    FakeSMTP.sent = []
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setenv("GMAIL_SENDER", SENDER)
    monkeypatch.setenv("GMAIL_RECIPIENT", CANDIDATE)
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "not-a-real-password")
    monkeypatch.chdir(tmp_path)
    os.makedirs("digests", exist_ok=True)
    return FakeSMTP.sent


def assert_only_the_candidate_was_mailed(outbox):
    assert outbox, "the code path under test sent nothing -- the test proves nothing"
    for mail in outbox:
        assert mail["to"] == [CANDIDATE]
        headers = message_from_string(mail["msg"])
        visible = [a for _, a in getaddresses(
            headers.get_all("To", []) + headers.get_all("Cc", []) + headers.get_all("Bcc", []))]
        assert visible == [CANDIDATE]


def job_eval_mentioning_a_recruiter(score=92):
    return {
        "score": score,
        "decision": "APPLY",
        "hard_blockers": [],
        "red_flags": [],
        "key_match_points": ["Python, LLM APIs"],
        "job": {
            "company": "Example AG",
            "title": "AI Software Engineer",
            "location": "Zurich",
            "url": "https://jobs.example/123",
            "portal": "adzuna",
            "description": f"Send your CV to {RECRUITER}. Python, LLMs.",
        },
    }


class TestEveryMailGoesToTheCandidate:
    def test_daily_digest(self, outbox):
        import email_notifier
        digest = {"generated_at": datetime.now().isoformat(), "total_evaluated": 1,
                  "top_jobs": [job_eval_mentioning_a_recruiter()]}
        with open("digests/digest_latest.json", "w", encoding="utf-8") as f:
            json.dump(digest, f)
        assert email_notifier.notify_digest()
        assert_only_the_candidate_was_mailed(outbox)

    def test_quiet_day_heartbeat(self, outbox):
        import email_notifier
        digest = {"generated_at": datetime.now().isoformat(), "total_evaluated": 0,
                  "top_jobs": []}
        assert email_notifier.send_quiet_day_heartbeat(digest)
        assert_only_the_candidate_was_mailed(outbox)

    def test_high_score_alert(self, outbox):
        import high_score_alert
        assert high_score_alert.send_alert(job_eval_mentioning_a_recruiter(95))
        assert_only_the_candidate_was_mailed(outbox)

    def test_generated_cv_and_cover_letter(self, outbox, tmp_path):
        import doc_generator
        cv = tmp_path / "cv.docx"
        cv.write_bytes(b"not really a docx")
        assert doc_generator._email_docs_to_candidate(
            str(tmp_path), "AI Software Engineer", "Example AG", 92, [str(cv)])
        assert_only_the_candidate_was_mailed(outbox)

    def test_follow_up_draft_with_a_recruiter_on_file(self, outbox, tmp_path, monkeypatch):
        """The one path that knows a recruiter's address: it must still mail
        only the candidate, who forwards the draft himself (or not)."""
        import agents.followup_sender as followup_sender
        import agents.tracker_updater as tracker_updater
        db = str(tmp_path / "jobs.db")
        monkeypatch.setattr(tracker_updater, "DB_PATH", db)
        monkeypatch.setattr(followup_sender, "DB_PATH", db)
        tracker_updater.init_applications_table()
        applied = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO applications (company, title, date_applied, status, recruiter_email) "
                "VALUES (?, ?, ?, 'sent', ?)",
                ("Example AG", "AI Software Engineer", applied, RECRUITER))
        monkeypatch.setattr(followup_sender, "generate_followup_email_package",
                            lambda app: {"subject": "Following up", "body": "Hello"})

        assert followup_sender.draft_followups()
        assert_only_the_candidate_was_mailed(outbox)
        # The address is shown to the candidate inside the draft, nowhere else.
        assert RECRUITER in outbox[0]["msg"]


# ─── Structure: where outbound traffic is allowed to come from ─────────────

SCANNED_DIRS = ("agents", "src", "config")

# Modules allowed to open an SMTP connection. Each one is exercised above.
SMTP_ALLOWED = {
    "agents/email_notifier.py",
    "agents/followup_sender.py",
    "agents/high_score_alert.py",
}
# HTTP write calls (.post/.put/.patch, or urllib Request with a body):
# the LLM API, Google's OAuth token endpoint for the candidate's own Drive,
# and the candidate-configured notification webhook (https only, URL from
# NOTIFY_WEBHOOK_URL, payload addressed to the candidate, never an employer).
HTTP_WRITE_ALLOWED = {
    "src/kimi_client.py",
    "src/gdrive_uploader.py",
    "config/setup_oauth2.py",
    "agents/email_notifier.py",
}
# Anything that can fill in or submit a web form has no place here at all.
FORBIDDEN_IMPORTS = {"selenium", "playwright", "mechanize", "mechanicalsoup",
                     "splinter", "pyautogui", "webbrowser", "pyppeteer"}


def _python_files():
    for d in SCANNED_DIRS:
        for dirpath, _, files in os.walk(os.path.join(ROOT, d)):
            for name in files:
                if name.endswith(".py"):
                    path = os.path.join(dirpath, name)
                    yield os.path.relpath(path, ROOT).replace(os.sep, "/"), path


def _parse(path):
    with open(path, encoding="utf-8") as f:
        return ast.parse(f.read(), filename=path)


def _imported_roots(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            yield node.module.split(".")[0]


def _http_write_calls(tree):
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name in ("post", "put", "patch"):
            yield node.lineno
        elif name == "Request" and (len(node.args) > 1 or any(k.arg == "data" for k in node.keywords)):
            yield node.lineno
        elif any(k.arg == "method" and isinstance(k.value, ast.Constant)
                 and str(k.value.value).upper() in ("POST", "PUT", "PATCH") for k in node.keywords):
            yield node.lineno


class TestOutboundChannelsAreAllowlisted:
    def test_the_scan_sees_the_code(self):
        files = dict(_python_files())
        assert "agents/email_notifier.py" in files and "src/kimi_client.py" in files

    def test_only_allowlisted_modules_use_smtp(self):
        offenders = [rel for rel, path in _python_files()
                     if "smtplib" in set(_imported_roots(_parse(path))) and rel not in SMTP_ALLOWED]
        assert offenders == []

    def test_no_browser_or_form_automation(self):
        offenders = {rel: sorted(set(_imported_roots(_parse(path))) & FORBIDDEN_IMPORTS)
                     for rel, path in _python_files()}
        assert {k: v for k, v in offenders.items() if v} == {}

    def test_http_writes_only_to_llm_drive_and_candidate_webhook(self):
        offenders = {rel: list(_http_write_calls(_parse(path)))
                     for rel, path in _python_files() if rel not in HTTP_WRITE_ALLOWED}
        assert {k: v for k, v in offenders.items() if v} == {}
