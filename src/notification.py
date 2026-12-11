"""Short, actionable run notification with approval pendencies.

The old digest e-mail was a wall of jobs the candidate stopped opening.
This module builds ONE structured payload per run, ordered by what needs
a human decision, and dispatches it through small testable adapters:

    urgent    approval expiring within 24h, or a visible failure
    attention a job worth deciding, a blocked document, a pending approval
    quiet     nothing needs the human; proof of life only

Adapters: ``file`` (private storage, the safe default), ``console``,
``email`` (injected sender callable; the Gmail path in email_notifier) and
``webhook`` (injected transport, https URL from the environment, no hosted
channel invented or defaulted). ``NOTIFY_CHANNELS`` selects adapters;
unknown names and adapter failures are reported in the result, never
swallowed. The dispatch trace carries metadata only: urgency, counts,
channel names and ok/error type. Job titles and questions live only in the
payload delivered to the candidate's own channels. Nothing here sends
anything to an employer, and no adapter can approve or submit.
"""
import html
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from utils import effective_decision

URGENCY_ORDER = ("quiet", "attention", "urgent")
EXPIRING_SOON_HOURS = 24
MAX_ITEMS = 5


def _parse(value):
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _field(job_eval, field, default=""):
    job = job_eval.get("job") if isinstance(job_eval, dict) else None
    if isinstance(job, dict) and job.get(field):
        return job[field]
    return (job_eval or {}).get(field) or default


def build_notification(digest=None, documents=None, approvals=None,
                       failures=None, now=None):
    """Deterministic payload from run state. All inputs are plain dicts so
    tests and adapters never need the live pipeline."""
    digest = digest or {}
    documents = documents or []
    approvals = approvals or []
    failures = [str(f) for f in (failures or []) if str(f).strip()]
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)

    decide = []
    for job_eval in digest.get("top_jobs") or []:
        decision = effective_decision(job_eval)
        if decision in ("APPLY", "REVIEW"):
            decide.append({
                "company": str(_field(job_eval, "company", "Unknown")),
                "title": str(_field(job_eval, "title", "Unknown")),
                "location": str(_field(job_eval, "location")),
                "score": job_eval.get("score"),
                "decision": decision,
                "url": str(_field(job_eval, "url")),
            })
    decide.sort(key=lambda j: (j["decision"] != "APPLY", -(j["score"] or 0)))

    blocked = []
    ready = 0
    for doc in documents:
        if doc.get("claims_status") == "blocked":
            questions = doc.get("questions") or []
            blocked.append({
                "company": str(doc.get("company") or "Unknown"),
                "title": str(doc.get("title") or "Unknown"),
                "questions": [str(q.get("question") if isinstance(q, dict) else q)
                              for q in questions[:MAX_ITEMS]],
                "question_count": len(questions),
            })
        elif doc.get("files") or doc.get("link"):
            ready += 1

    pending = []
    expiring_soon = 0
    for record in approvals:
        if record.get("state") != "pending":
            continue
        deadline = _parse(record.get("expires_at")) or (
            (_parse(record.get("requested_at")) or moment)
            + timedelta(hours=72))
        hours_left = (deadline - moment).total_seconds() / 3600
        if hours_left <= EXPIRING_SOON_HOURS:
            expiring_soon += 1
        pending.append({
            "approval_id": str(record.get("approval_id") or ""),
            "job_id": str(record.get("job_id") or ""),
            "action": str(record.get("action") or ""),
            "expires_at": deadline.isoformat(),
            "hours_left": round(hours_left, 1),
        })
    pending.sort(key=lambda p: p["hours_left"])

    errors = int(digest.get("evaluation_errors") or 0)
    if failures or errors:
        failures = failures + ([f"{errors} evaluation error(s)"] if errors else [])

    if expiring_soon or failures:
        urgency = "urgent"
    elif decide or blocked or pending or ready:
        urgency = "attention"
    else:
        urgency = "quiet"

    counts = {
        "evaluated": int(digest.get("total_evaluated") or 0),
        "decide": len(decide),
        "apply": sum(1 for j in decide if j["decision"] == "APPLY"),
        "blocked_documents": len(blocked),
        "documents_ready": ready,
        "pending_approvals": len(pending),
        "expiring_soon": expiring_soon,
        "failures": len(failures),
    }
    headline = {
        "urgent": "Action needed",
        "attention": "Decisions waiting",
        "quiet": "Quiet run, system OK",
    }[urgency]
    subject = (f"Job Hunt: {headline} - {counts['decide']} to decide, "
               f"{counts['pending_approvals']} approval(s) pending, "
               f"{counts['blocked_documents']} blocked")
    return {
        "urgency": urgency,
        "subject": subject,
        "generated_at": moment.isoformat(),
        "counts": counts,
        "decide": decide[:MAX_ITEMS],
        "blocked_documents": blocked[:MAX_ITEMS],
        "pending_approvals": pending[:MAX_ITEMS],
        "failures": failures[:MAX_ITEMS],
        "note": "Nothing has been sent to any employer. Approvals are "
                "decided by the human in the private copy.",
    }


def format_text(payload):
    lines = [payload["subject"], ""]
    if payload["failures"]:
        lines.append("Failures (visible, not hidden):")
        lines += [f"  - {f}" for f in payload["failures"]]
    if payload["decide"]:
        lines.append("Jobs worth your decision:")
        for job in payload["decide"]:
            lines.append(f"  - {job['decision']} {job['score']}/100 "
                         f"{job['title']} at {job['company']} "
                         f"({job['location']}) {job['url']}".rstrip())
    if payload["blocked_documents"]:
        lines.append("Documents blocked at the claim gate (no draft sent):")
        for doc in payload["blocked_documents"]:
            lines.append(f"  - {doc['title']} at {doc['company']}: "
                         f"{doc['question_count']} question(s)")
            lines += [f"      ? {q}" for q in doc["questions"]]
    if payload["pending_approvals"]:
        lines.append("Approvals pending your decision:")
        for item in payload["pending_approvals"]:
            lines.append(f"  - {item['approval_id']} {item['action']} "
                         f"job {item['job_id']}, expires in "
                         f"{item['hours_left']}h ({item['expires_at']})")
    if payload["urgency"] == "quiet":
        lines.append("Nothing needs a decision this run.")
    lines += ["", payload["note"]]
    return "\n".join(lines)


def format_html(payload):
    esc = lambda v: html.escape(str(v), quote=True)
    parts = [f"<h2>{esc(payload['subject'])}</h2>"]
    if payload["failures"]:
        parts.append("<p><strong>Failures:</strong></p><ul>" + "".join(
            f"<li>{esc(f)}</li>" for f in payload["failures"]) + "</ul>")
    if payload["decide"]:
        parts.append("<p><strong>Jobs worth your decision:</strong></p><ul>"
                     + "".join(
                         f"<li>{esc(j['decision'])} {esc(j['score'])}/100 "
                         f"{esc(j['title'])} at {esc(j['company'])}</li>"
                         for j in payload["decide"]) + "</ul>")
    if payload["blocked_documents"]:
        parts.append("<p><strong>Documents blocked, questions for you:"
                     "</strong></p><ul>" + "".join(
                         f"<li>{esc(d['title'])} at {esc(d['company'])}: "
                         f"{esc(d['question_count'])} question(s)</li>"
                         for d in payload["blocked_documents"]) + "</ul>")
    if payload["pending_approvals"]:
        parts.append("<p><strong>Approvals pending:</strong></p><ul>"
                     + "".join(
                         f"<li>{esc(p['approval_id'])} {esc(p['action'])}, "
                         f"expires in {esc(p['hours_left'])}h</li>"
                         for p in payload["pending_approvals"]) + "</ul>")
    parts.append(f"<p>{esc(payload['note'])}</p>")
    return "\n".join(parts)


class FileAdapter:
    """Default safe channel: payload in private storage, outside git."""
    name = "file"

    def __init__(self, storage=None):
        self.storage = storage

    def send(self, payload):
        if self.storage is None:
            from private_storage import PrivateStorage
            self.storage = PrivateStorage()
        self.storage.write_json("notifications", "latest.json", payload)
        return {"channel": self.name, "ok": True}


class ConsoleAdapter:
    name = "console"

    def __init__(self, stream=None):
        self.stream = stream or sys.stdout

    def send(self, payload):
        print(format_text(payload), file=self.stream)
        return {"channel": self.name, "ok": True}


class EmailAdapter:
    """Wraps an injected sender(subject, html, text) -> bool. The Gmail
    credentials stay in email_notifier; this adapter invents no channel."""
    name = "email"

    def __init__(self, sender):
        self.sender = sender

    def send(self, payload):
        ok = bool(self.sender(payload["subject"], format_html(payload),
                              format_text(payload)))
        return {"channel": self.name, "ok": ok,
                **({} if ok else {"error": "sender returned False"})}


class WebhookAdapter:
    """POSTs the payload through an injected transport(url, json) -> status.
    URL must be https and come from configuration; no default endpoint."""
    name = "webhook"

    def __init__(self, url, transport):
        self.url = str(url or "").strip()
        self.transport = transport

    def send(self, payload):
        if not self.url.lower().startswith("https://"):
            return {"channel": self.name, "ok": False,
                    "error": "webhook URL missing or not https"}
        status = self.transport(self.url, payload)
        ok = 200 <= int(status) < 300
        return {"channel": self.name, "ok": ok,
                **({} if ok else {"error": f"HTTP {status}"})}


def adapters_from_env(env=None, storage=None, email_sender=None,
                      webhook_transport=None):
    """Build adapters named in NOTIFY_CHANNELS (default: file). Unknown or
    unconfigured channels become visible error entries, not silent skips."""
    env = os.environ if env is None else env
    names = [n.strip().lower() for n in
             (env.get("NOTIFY_CHANNELS") or "file").split(",") if n.strip()]
    adapters, errors = [], []
    for name in names:
        if name == "file":
            adapters.append(FileAdapter(storage))
        elif name == "console":
            adapters.append(ConsoleAdapter())
        elif name == "email" and email_sender is not None:
            adapters.append(EmailAdapter(email_sender))
        elif name == "webhook" and webhook_transport is not None:
            adapters.append(WebhookAdapter(env.get("NOTIFY_WEBHOOK_URL"),
                                           webhook_transport))
        else:
            errors.append({"channel": name, "ok": False,
                           "error": "unknown or unconfigured channel"})
    return adapters, errors


def dispatch(payload, adapters, storage=None, pre_errors=None):
    """Send through every adapter; one failure never hides the others.
    Returns per-channel results and writes a metadata-only trace."""
    results = list(pre_errors or [])
    for adapter in adapters:
        try:
            results.append(adapter.send(payload))
        except Exception as exc:  # visible failure, other channels continue
            results.append({"channel": getattr(adapter, "name", "?"),
                            "ok": False, "error": type(exc).__name__})
    if storage is not None:
        storage.append_jsonl("trace", "notifications.jsonl", {
            "at": payload["generated_at"],
            "urgency": payload["urgency"],
            "counts": payload["counts"],
            "channels": [{"channel": r["channel"], "ok": r["ok"]}
                         for r in results],
        })
    return {"urgency": payload["urgency"], "results": results,
            "ok": all(r["ok"] for r in results) if results else False}
