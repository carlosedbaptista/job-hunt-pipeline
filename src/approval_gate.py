"""Recorded human approval gate for external actions.

"Nothing is sent automatically" used to be true by absence: no code path
sent anything to an employer. This module turns it into recorded state
that code enforces before any external action can run:

    pending -> approved -> consumed   (exactly one guarded execution)
    pending -> rejected
    pending/approved -> revoked | expired

An approval binds one job, one action and one document version (SHA-256
of the exact bytes). Changing the document, the job or the action after
approval invalidates the match; the guarded executor refuses and the
executor callable is never invoked. Approvals are single-use and expire
(default 72h, ``APPROVAL_TTL_HOURS``).

Agents may *request* approval. Only a human approves, through the CLI in
this module, in the private copy. There is deliberately no agent tool
that approves, and no tool that submits: ``execute_guarded`` is the only
door an external action may pass through, and it demands a live approval.

State and the audit trail live in private storage (src/private_storage.py)
and carry metadata only: ids, action, state transitions, timestamps,
approver identity and the document hash. Never document content, posting
text or profile fields.
"""
import argparse
import hashlib
import json
import os
import secrets
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from private_storage import PrivateStorage

# External actions are anything that leaves the system toward a third
# party. Notifications to the candidate's own inbox are not external
# actions and do not pass through this gate.
EXTERNAL_ACTIONS = (
    "submit_application",
    "send_email_to_employer",
    "send_followup_to_employer",
    "upload_document",
    "external_contact",
)

STATES = ("pending", "approved", "rejected", "revoked", "expired", "consumed")
DEFAULT_TTL_HOURS = 72


class ApprovalError(Exception):
    """Base error for approval-gate refusals."""


class ApprovalBlocked(ApprovalError):
    """No live approval matches this action; execution is refused."""


def _now(now=None):
    return now or datetime.now(timezone.utc)


def _iso(moment):
    return moment.astimezone(timezone.utc).isoformat()


def _parse(value):
    return datetime.fromisoformat(value) if value else None


def document_hash(data):
    """SHA-256 of the exact document bytes an approval binds to."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def file_hash(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ttl_hours(env=None):
    env = os.environ if env is None else env
    raw = (env.get("APPROVAL_TTL_HOURS") or "").strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_TTL_HOURS
    return value if value > 0 else DEFAULT_TTL_HOURS


class ApprovalGate:
    """Approval state machine persisted in private storage."""

    def __init__(self, storage=None, env=None):
        self.storage = storage or PrivateStorage(env=env)
        self.env = env

    # -- persistence ---------------------------------------------------
    def _save(self, record):
        self.storage.write_json("approvals", f"{record['approval_id']}.json",
                                record)

    def _load(self, approval_id):
        record = self.storage.read_json("approvals", f"{approval_id}.json")
        if record is None:
            raise ApprovalBlocked(f"unknown approval id: {approval_id}")
        return record

    def _audit(self, record, event, actor, now):
        self.storage.append_jsonl("audit", "approvals.jsonl", {
            "at": _iso(now),
            "event": event,
            "approval_id": record["approval_id"],
            "job_id": record["job_id"],
            "action": record["action"],
            "document_sha256": record["document_sha256"],
            "actor": actor,
            "state": record["state"],
        })

    def audit_trail(self):
        return self.storage.read_jsonl("audit", "approvals.jsonl")

    # -- lifecycle -------------------------------------------------------
    def request(self, job_id, action, document_sha256, requested_by,
                now=None):
        """An agent (or script) asks a human to approve one external action."""
        if action not in EXTERNAL_ACTIONS:
            raise ApprovalError(
                f"unknown external action {action!r}; "
                f"expected one of {EXTERNAL_ACTIONS}")
        if not job_id or not document_sha256:
            raise ApprovalError("job_id and document_sha256 are required")
        moment = _now(now)
        record = {
            "approval_id": "apr_" + secrets.token_hex(8),
            "job_id": str(job_id),
            "action": action,
            "document_sha256": document_sha256,
            "state": "pending",
            "requested_by": requested_by,
            "requested_at": _iso(moment),
            "approver": None,
            "approved_at": None,
            "expires_at": None,
            "decided_at": None,
            "consumed_at": None,
        }
        self._save(record)
        self._audit(record, "requested", requested_by, moment)
        return record

    def _transition(self, approval_id, allowed_from, new_state, actor, now,
                    **fields):
        moment = _now(now)
        record = self._load(approval_id)
        self._expire_if_stale(record, moment)
        if record["state"] not in allowed_from:
            raise ApprovalBlocked(
                f"approval {approval_id} is {record['state']}; "
                f"cannot become {new_state}")
        record["state"] = new_state
        record.update(fields)
        self._save(record)
        self._audit(record, new_state, actor, moment)
        return record

    def approve(self, approval_id, approver, now=None):
        """Human decision. No agent tool exposes this."""
        moment = _now(now)
        expires = moment + timedelta(hours=ttl_hours(self.env))
        return self._transition(
            approval_id, ("pending",), "approved", approver, moment,
            approver=approver, approved_at=_iso(moment),
            decided_at=_iso(moment), expires_at=_iso(expires))

    def reject(self, approval_id, approver, now=None):
        moment = _now(now)
        return self._transition(
            approval_id, ("pending",), "rejected", approver, moment,
            approver=approver, decided_at=_iso(moment))

    def revoke(self, approval_id, actor, now=None):
        moment = _now(now)
        return self._transition(
            approval_id, ("pending", "approved"), "revoked", actor, moment,
            decided_at=_iso(moment))

    def _expire_if_stale(self, record, moment):
        if record["state"] not in ("pending", "approved"):
            return record
        deadline = _parse(record.get("expires_at")) or (
            _parse(record["requested_at"])
            + timedelta(hours=ttl_hours(self.env)))
        if moment > deadline:
            record["state"] = "expired"
            record["decided_at"] = _iso(moment)
            self._save(record)
            self._audit(record, "expired", "system", moment)
        return record

    def get(self, approval_id, now=None):
        record = self._load(approval_id)
        return self._expire_if_stale(record, _now(now))

    def list_by_state(self, state, now=None):
        moment = _now(now)
        records = []
        for name in self.storage.list_names("approvals"):
            if not name.endswith(".json"):
                continue
            record = self.storage.read_json("approvals", name)
            if record is None:
                continue
            record = self._expire_if_stale(record, moment)
            if record["state"] == state:
                records.append(record)
        return sorted(records, key=lambda r: r["requested_at"])

    # -- the gate itself ---------------------------------------------------
    def check(self, approval_id, action, job_id, document_sha256, now=None):
        """Return the live approval or raise ApprovalBlocked. No side
        effect beyond lazy expiry; execution goes through execute_guarded."""
        record = self.get(approval_id, now=now)
        problems = []
        if record["state"] != "approved":
            problems.append(f"state is {record['state']}, not approved")
        if record["action"] != action:
            problems.append(
                f"approved action is {record['action']}, not {action}")
        if record["job_id"] != str(job_id):
            problems.append("approval is for a different job")
        if record["document_sha256"] != document_sha256:
            problems.append(
                "document changed after approval (hash mismatch)")
        if problems:
            raise ApprovalBlocked(
                f"external action blocked: {'; '.join(problems)}")
        return record

    def execute_guarded(self, approval_id, action, job_id,
                        document_sha256, executor, now=None):
        """Run `executor` exactly once, only behind a live approval.

        The approval is consumed before the executor runs: if the external
        action crashes halfway, the same approval can never silently retry
        it. A new human decision is required, which is the point.
        """
        moment = _now(now)
        record = self.check(approval_id, action, job_id, document_sha256,
                            now=moment)
        record["state"] = "consumed"
        record["consumed_at"] = _iso(moment)
        self._save(record)
        self._audit(record, "consumed", "system", moment)
        return executor()


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Human approval gate (private copy only). "
                    "Agents request; only a human approves.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("request", help="Request approval for one action")
    p.add_argument("--job-id", required=True)
    p.add_argument("--action", required=True, choices=EXTERNAL_ACTIONS)
    p.add_argument("--document", required=True,
                   help="Path to the exact document version to bind")
    p.add_argument("--requested-by", default="pipeline")

    for name in ("approve", "reject", "revoke"):
        p = sub.add_parser(name, help=f"{name} an approval (human only)")
        p.add_argument("approval_id")
        p.add_argument("--approver", required=True)

    p = sub.add_parser("list", help="List approvals by state")
    p.add_argument("--state", default="pending", choices=STATES)

    p = sub.add_parser("check", help="Check an approval without consuming it")
    p.add_argument("approval_id")
    p.add_argument("--job-id", required=True)
    p.add_argument("--action", required=True, choices=EXTERNAL_ACTIONS)
    p.add_argument("--document", required=True)

    args = parser.parse_args(argv)
    gate = ApprovalGate()
    try:
        if args.command == "request":
            record = gate.request(args.job_id, args.action,
                                  file_hash(args.document),
                                  args.requested_by)
        elif args.command == "approve":
            record = gate.approve(args.approval_id, args.approver)
        elif args.command == "reject":
            record = gate.reject(args.approval_id, args.approver)
        elif args.command == "revoke":
            record = gate.revoke(args.approval_id, args.approver)
        elif args.command == "list":
            print(json.dumps(gate.list_by_state(args.state), indent=2))
            return 0
        else:  # check
            record = gate.check(args.approval_id, args.action, args.job_id,
                                file_hash(args.document))
    except ApprovalError as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(record, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
