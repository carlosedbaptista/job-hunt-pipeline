"""Pytest bootstrap: makes agents/ and src/ importable like the CI scripts do
(they rely on sys.path tricks relative to the repo root)."""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Order matters, and it is reversed on purpose: each insert(0) pushes to the
# front, so the LAST entry here ends up first on sys.path. src/ must win,
# because agents/gdrive_uploader.py is a stale duplicate of
# src/gdrive_uploader.py -- different env var names, an older Drive scope,
# and nothing imports it. With agents/ first, `import gdrive_uploader` in a
# test silently loaded the dead copy and asserted against the wrong module.
for d in (".", "agents", "src"):
    p = os.path.join(ROOT, d)
    if p not in sys.path:
        sys.path.insert(0, p)


@pytest.fixture(autouse=True)
def _no_real_error_log(monkeypatch):
    """Every test runs against a mocked LLM; keep the resulting synthetic
    errors out of digests/evaluation_errors.txt (a real, committed log)."""
    monkeypatch.setattr("job_evaluator.log_error", lambda msg: None)



@pytest.fixture(autouse=True)
def _no_real_candidate_facts(tmp_path, monkeypatch):
    """config/candidate_facts.json is real PII on the owner's machine. No
    test may read it: point the fact base at paths that do not exist."""
    import fact_base
    monkeypatch.setattr(fact_base, "FACTS_PATH", str(tmp_path / "no_facts.json"))
    monkeypatch.setattr(fact_base, "PROFILE_PATH", str(tmp_path / "no_profile.json"))


@pytest.fixture(autouse=True)
def _no_real_seen_jobs(tmp_path, monkeypatch):
    """The evaluators now release failed jobs from seen_jobs at the end of
    main(). Point that at a scratch path so no test, whatever its working
    directory, can delete rows from the committed tracker/jobs.db."""
    import deduplicator
    monkeypatch.setattr(deduplicator, "DB_PATH", str(tmp_path / "seen_jobs.db"))
    # Same for the applications tracker: ingestion now consults it for
    # already-applied jobs, and no test may read the owner's real history.
    monkeypatch.setattr(deduplicator, "APPLICATIONS_DB_PATH",
                        str(tmp_path / "no_applications.db"))


@pytest.fixture(autouse=True)
def _no_borderline_resampling(monkeypatch):
    """Borderline jobs are normally scored three times and the median kept.
    In the suite that triples the mocked calls and adds a real sleep between
    them for no benefit, so it is off unless a test asks for it."""
    monkeypatch.setenv("BORDERLINE_SAMPLES", "0")


@pytest.fixture(autouse=True)
def _no_real_private_storage(tmp_path, monkeypatch):
    """Approvals/audit state is operational data. No test may read or write
    the owner's real private storage: point it at a scratch directory."""
    monkeypatch.setenv("PRIVATE_STORAGE_DIR", str(tmp_path / "private-storage"))


@pytest.fixture(autouse=True)
def _no_network_resolution(monkeypatch):
    """Resolution before scoring is mandatory in production and would fetch
    official pages. The suite never touches the network: it records
    resolution_disabled_by_env instead, and resolution tests inject fakes
    or set the env back explicitly."""
    monkeypatch.setenv("RESOLVE_BEFORE_SCORING", "0")
