"""Phase 4: recorded human approval gate + private storage outside git.

Fictional data only. The gate must block every external action without a
live, matching approval, and storage must refuse any git worktree.
"""
import os
from datetime import datetime, timedelta, timezone

import pytest

from approval_gate import (ApprovalBlocked, ApprovalError, ApprovalGate,
                           document_hash)
from private_storage import (PrivateStorage, UnsafeStoragePath,
                             migrate_legacy_operational_data,
                             resolve_storage_root)

NOW = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
HASH = document_hash(b"fictional CV version 1")
OTHER_HASH = document_hash(b"fictional CV version 2")


@pytest.fixture
def gate(tmp_path):
    return ApprovalGate(storage=PrivateStorage(root=str(tmp_path / "private")))


def _approved(gate, now=NOW):
    record = gate.request("job-123", "submit_application", HASH,
                          requested_by="orchestrator", now=now)
    return gate.approve(record["approval_id"], approver="candidate", now=now)


class TestApprovalGateBlocks:
    def test_pending_approval_blocks_execution(self, gate):
        record = gate.request("job-123", "submit_application", HASH,
                              requested_by="orchestrator", now=NOW)
        calls = []
        with pytest.raises(ApprovalBlocked):
            gate.execute_guarded(record["approval_id"], "submit_application",
                                 "job-123", HASH,
                                 lambda: calls.append(1), now=NOW)
        assert calls == []

    def test_unknown_approval_blocks(self, gate):
        with pytest.raises(ApprovalBlocked):
            gate.check("apr_missing", "submit_application", "job-123", HASH,
                       now=NOW)

    def test_rejected_and_revoked_block(self, gate):
        rejected = gate.request("job-1", "submit_application", HASH,
                                requested_by="orchestrator", now=NOW)
        gate.reject(rejected["approval_id"], approver="candidate", now=NOW)
        with pytest.raises(ApprovalBlocked):
            gate.check(rejected["approval_id"], "submit_application",
                       "job-1", HASH, now=NOW)

        approved = _approved(gate)
        gate.revoke(approved["approval_id"], actor="candidate", now=NOW)
        with pytest.raises(ApprovalBlocked):
            gate.check(approved["approval_id"], "submit_application",
                       "job-123", HASH, now=NOW)

    def test_document_change_after_approval_blocks(self, gate):
        approved = _approved(gate)
        with pytest.raises(ApprovalBlocked, match="hash mismatch"):
            gate.check(approved["approval_id"], "submit_application",
                       "job-123", OTHER_HASH, now=NOW)

    def test_wrong_job_or_action_blocks(self, gate):
        approved = _approved(gate)
        with pytest.raises(ApprovalBlocked):
            gate.check(approved["approval_id"], "submit_application",
                       "job-999", HASH, now=NOW)
        with pytest.raises(ApprovalBlocked):
            gate.check(approved["approval_id"], "send_email_to_employer",
                       "job-123", HASH, now=NOW)

    def test_expired_approval_blocks_and_transitions(self, gate):
        approved = _approved(gate)
        later = NOW + timedelta(hours=73)
        with pytest.raises(ApprovalBlocked, match="expired"):
            gate.check(approved["approval_id"], "submit_application",
                       "job-123", HASH, now=later)
        assert gate.get(approved["approval_id"], now=later)["state"] == "expired"

    def test_unknown_action_is_refused_at_request(self, gate):
        with pytest.raises(ApprovalError):
            gate.request("job-1", "apply_everywhere", HASH,
                         requested_by="orchestrator", now=NOW)


class TestApprovalGateExecutesOnce:
    def test_approved_action_runs_exactly_once(self, gate):
        approved = _approved(gate)
        calls = []
        result = gate.execute_guarded(
            approved["approval_id"], "submit_application", "job-123", HASH,
            lambda: calls.append("sent") or "done", now=NOW)
        assert result == "done"
        assert calls == ["sent"]
        assert gate.get(approved["approval_id"], now=NOW)["state"] == "consumed"
        with pytest.raises(ApprovalBlocked):
            gate.execute_guarded(approved["approval_id"],
                                 "submit_application", "job-123", HASH,
                                 lambda: calls.append("again"), now=NOW)
        assert calls == ["sent"]

    def test_failed_executor_still_consumes_approval(self, gate):
        approved = _approved(gate)

        def boom():
            raise RuntimeError("network died halfway")

        with pytest.raises(RuntimeError):
            gate.execute_guarded(approved["approval_id"],
                                 "submit_application", "job-123", HASH,
                                 boom, now=NOW)
        assert gate.get(approved["approval_id"], now=NOW)["state"] == "consumed"

    def test_audit_trail_is_metadata_only(self, gate):
        approved = _approved(gate)
        gate.execute_guarded(approved["approval_id"], "submit_application",
                             "job-123", HASH, lambda: None, now=NOW)
        trail = gate.audit_trail()
        assert [row["event"] for row in trail] == [
            "requested", "approved", "consumed"]
        for row in trail:
            assert row["approver"] if "approver" in row else True
            assert set(row) == {"at", "event", "approval_id", "job_id",
                                "action", "document_sha256", "actor", "state"}
        assert trail[1]["actor"] == "candidate"

    def test_pending_listing_for_orchestrator(self, gate):
        gate.request("job-1", "submit_application", HASH,
                     requested_by="orchestrator", now=NOW)
        _approved(gate)
        pending = gate.list_by_state("pending", now=NOW)
        assert [r["job_id"] for r in pending] == ["job-1"]


class TestPrivateStorage:
    def test_root_inside_git_worktree_is_refused(self, tmp_path):
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        with pytest.raises(UnsafeStoragePath):
            resolve_storage_root(root=str(repo / "data"))
        with pytest.raises(UnsafeStoragePath):
            PrivateStorage(root=str(repo))

    def test_env_root_inside_git_worktree_is_refused(self, tmp_path):
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        with pytest.raises(UnsafeStoragePath):
            PrivateStorage(env={"PRIVATE_STORAGE_DIR": str(repo / "state")})

    def test_write_read_roundtrip_and_permissions(self, tmp_path):
        storage = PrivateStorage(root=str(tmp_path / "private"))
        path = storage.write_json("state", "run.json", {"counts": {"CH": 3}})
        assert storage.read_json("state", "run.json") == {"counts": {"CH": 3}}
        if os.name == "posix":
            assert oct(os.stat(path).st_mode)[-3:] == "600"
            assert oct(os.stat(os.path.dirname(path)).st_mode)[-3:] == "700"

    def test_path_traversal_and_unknown_namespace_refused(self, tmp_path):
        storage = PrivateStorage(root=str(tmp_path / "private"))
        with pytest.raises(Exception):
            storage.write_json("state", "../escape.json", {})
        with pytest.raises(Exception):
            storage.write_json("secrets", "x.json", {})

    def test_migration_dry_run_copies_nothing(self, tmp_path):
        source = tmp_path / "legacy"
        (source / "data").mkdir(parents=True)
        (source / "data" / "history.json").write_text("[]", encoding="utf-8")
        storage = PrivateStorage(root=str(tmp_path / "private"))
        result = migrate_legacy_operational_data(str(source), storage)
        assert result["dry_run"] is True
        assert result["copied"] == 0
        assert [f["relative_path"] for f in result["files"]] == [
            os.path.join("data", "history.json")]
        assert storage.list_names("history") == []

    def test_migration_copies_and_keeps_source(self, tmp_path):
        source = tmp_path / "legacy"
        (source / "tracker").mkdir(parents=True)
        (source / "tracker" / "jobs.db").write_bytes(b"fictional")
        storage = PrivateStorage(root=str(tmp_path / "private"))
        result = migrate_legacy_operational_data(str(source), storage,
                                                 dry_run=False)
        assert result["copied"] == 1
        copied = (tmp_path / "private" / "history" / "legacy" / "tracker"
                  / "jobs.db")
        assert copied.read_bytes() == b"fictional"
        assert (source / "tracker" / "jobs.db").exists()

    def test_migration_refuses_destination_inside_source(self, tmp_path):
        source = tmp_path / "legacy"
        source.mkdir()
        storage = PrivateStorage(root=str(source / "private"))
        with pytest.raises(UnsafeStoragePath):
            migrate_legacy_operational_data(str(source), storage)
