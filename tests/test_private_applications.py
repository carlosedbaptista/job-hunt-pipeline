"""
test_private_applications.py -- Pins that applications stay out of the
public repo.

tracker/jobs.db is committed to a public repo, and until 2026-12-08 it also
held the `applications` table: which companies the candidate applied to and
what they answered. Applications now live in their own gitignored DB, reach
the repo only encrypted (agents/tracker_vault.sh, key TRACKER_KEY), and the
public dashboard, commit messages and CI logs no longer name them.
"""
import os
import re
import shutil
import sqlite3
import subprocess
import sys

import pytest

import dashboard
import tracker_updater

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VAULT = os.path.join(ROOT, "agents", "tracker_vault.sh")
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")


def _legacy_jobs_db(path, rows):
    """A jobs.db as it was: seen_jobs plus an applications table."""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE seen_jobs (hash TEXT PRIMARY KEY, company TEXT)")
    conn.execute("INSERT INTO seen_jobs VALUES ('h1', 'Public Job AG')")
    conn.execute("""CREATE TABLE applications (
        id INTEGER PRIMARY KEY AUTOINCREMENT, company TEXT, title TEXT, url TEXT,
        date_applied TEXT, status TEXT, response_type TEXT, notes TEXT)""")
    for company, title, status in rows:
        conn.execute("INSERT INTO applications (company, title, date_applied, status) "
                     "VALUES (?, ?, '2026-08-24', ?)", (company, title, status))
    conn.commit()
    conn.close()


def _tables(path):
    conn = sqlite3.connect(path)
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    return names


@pytest.fixture
def paths(tmp_path, monkeypatch):
    apps = str(tmp_path / "tracker" / "applications.db")
    jobs = str(tmp_path / "tracker" / "jobs.db")
    os.makedirs(os.path.dirname(jobs))
    monkeypatch.setattr(tracker_updater, "DB_PATH", apps)
    monkeypatch.setattr(tracker_updater, "JOBS_DB_PATH", jobs)
    return {"apps": apps, "jobs": jobs, "tmp": tmp_path}


class TestSeparateDatabase:
    def test_default_is_not_the_public_jobs_db(self):
        assert not tracker_updater.DB_PATH.endswith("jobs.db")
        assert tracker_updater.DB_PATH != tracker_updater.JOBS_DB_PATH

    def test_gitignored(self):
        lines = open(os.path.join(ROOT, ".gitignore"), encoding="utf-8").read().splitlines()
        assert "tracker/applications.db" in lines


class TestMigration:
    def test_moves_rows_and_drops_the_public_table(self, paths):
        _legacy_jobs_db(paths["jobs"], [("Secret AG", "AI Engineer", "sent"),
                                        ("Other AG", "ML Intern", "recommended")])
        assert tracker_updater.migrate_from_jobs_db() == 2
        assert "applications" not in _tables(paths["jobs"])
        assert "seen_jobs" in _tables(paths["jobs"]), "dedup state must survive"
        apps = {(a["company"], a["status"]) for a in tracker_updater.get_all_applications()}
        assert apps == {("Secret AG", "sent"), ("Other AG", "recommended")}

    def test_vacuum_leaves_no_trace_in_the_file(self, paths):
        _legacy_jobs_db(paths["jobs"], [("Very Secret Employer AG", "AI Engineer", "sent")])
        tracker_updater.migrate_from_jobs_db()
        assert b"Very Secret Employer" not in open(paths["jobs"], "rb").read()

    def test_idempotent_and_keeps_existing_rows(self, paths):
        tracker_updater.record_application("Secret AG", "AI Engineer", "https://x")
        _legacy_jobs_db(paths["jobs"], [("Secret AG", "AI Engineer", "recommended")])
        assert tracker_updater.migrate_from_jobs_db() == 0
        assert tracker_updater.migrate_from_jobs_db() == 0
        apps = tracker_updater.get_all_applications()
        assert [(a["company"], a["status"]) for a in apps] == [("Secret AG", "sent")]

    def test_missing_jobs_db_is_a_no_op(self, paths):
        assert tracker_updater.migrate_from_jobs_db() == 0
        assert not os.path.exists(paths["jobs"])


class TestPublicDashboard:
    @pytest.mark.parametrize("status", ["sent", "rejected", "interview_scheduled",
                                        "positive_response", "responded"])
    def test_private_statuses_are_reduced_to_tracked(self, status):
        out = dashboard.public_application_status(
            {"status": status, "date_applied": "2026-08-24",
             "response_type": "interview_invite", "notes": "salary talk"})
        assert out == {"status": "tracked"}

    def test_recommendation_stays_visible(self):
        assert dashboard.public_application_status(
            {"status": "recommended", "date_applied": None}) == {"status": "recommended"}

    def test_tracked_never_renders_as_no_action(self):
        src = open(os.path.join(ROOT, "src", "dashboard.py"), encoding="utf-8").read()
        js = src[src.index("function getApplicationInfo"):]
        assert js.index('app.status === "tracked"') < js.index('"No action"')


class TestWorkflows:
    def _read(self, name):
        return open(os.path.join(WORKFLOWS, name), encoding="utf-8").read()

    @pytest.mark.parametrize("name", ["job-hunt-scheduler.yml", "add-job.yml",
                                      "track-application.yml"])
    def test_every_writer_opens_and_seals(self, name):
        text = self._read(name)
        assert "tracker_vault.sh open" in text
        assert "tracker_vault.sh seal" in text
        assert text.index("tracker_vault.sh open") < text.index("tracker_vault.sh seal")
        assert "git add tracker/applications.db.enc" in text

    def test_no_workflow_commits_the_plaintext(self):
        for name in os.listdir(WORKFLOWS):
            for line in self._read(name).splitlines():
                if "git add" in line:
                    assert not re.search(r"applications\.db(?!\.enc)", line), (name, line)

    def test_track_application_keeps_names_out_of_public_logs(self):
        text = self._read("track-application.yml")
        assert "inputs.company" not in text and "inputs.title" not in text
        assert "$COMPANY" not in text.split("git commit")[1].split("\n")[0]
        assert "> /tmp/track.log" in text


needs_openssl = pytest.mark.skipif(
    not (shutil.which("openssl") and shutil.which("bash")), reason="needs openssl and bash")


@needs_openssl
class TestVault:
    def _run(self, paths, command, key="correct horse battery staple"):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
               "HOME": str(paths["tmp"]),
               "APPLICATIONS_DB_PATH": paths["apps"],
               "JOBS_DB_PATH": paths["jobs"],
               "PYTHON": sys.executable}
        if key is not None:
            env["TRACKER_KEY"] = key
        return subprocess.run(["bash", VAULT, command], env=env, cwd=str(paths["tmp"]),
                              capture_output=True, text=True)

    def test_round_trip_migrates_and_encrypts(self, paths):
        _legacy_jobs_db(paths["jobs"], [("Very Secret Employer AG", "AI Engineer", "sent")])
        assert self._run(paths, "open").returncode == 0
        assert "applications" not in _tables(paths["jobs"])
        assert self._run(paths, "seal").returncode == 0
        sealed = open(paths["apps"] + ".enc", "rb").read()
        assert sealed.startswith(b"Salted__")
        assert b"Very Secret Employer" not in sealed

        os.remove(paths["apps"])
        assert self._run(paths, "open").returncode == 0
        conn = sqlite3.connect(paths["apps"])
        assert conn.execute("SELECT company FROM applications").fetchall() == [
            ("Very Secret Employer AG",)]
        conn.close()

    def test_unchanged_tracker_is_not_rewritten(self, paths):
        _legacy_jobs_db(paths["jobs"], [("A AG", "AI Engineer", "sent")])
        self._run(paths, "open")
        self._run(paths, "seal")
        first = open(paths["apps"] + ".enc", "rb").read()
        result = self._run(paths, "seal")
        assert "unchanged" in result.stdout
        assert open(paths["apps"] + ".enc", "rb").read() == first

    def test_wrong_key_stops_and_leaves_no_plaintext(self, paths):
        _legacy_jobs_db(paths["jobs"], [("A AG", "AI Engineer", "sent")])
        self._run(paths, "open")
        self._run(paths, "seal")
        os.remove(paths["apps"])
        result = self._run(paths, "open", key="wrong key")
        assert result.returncode == 1
        assert not os.path.exists(paths["apps"])

    def test_without_a_key_nothing_moves(self, paths):
        _legacy_jobs_db(paths["jobs"], [("A AG", "AI Engineer", "sent")])
        result = self._run(paths, "open", key=None)
        assert result.returncode == 0
        assert "TRACKER_KEY not configured" in result.stdout
        assert "applications" in _tables(paths["jobs"]), "rows must not be dropped unsealed"
        assert self._run(paths, "seal", key=None).returncode == 0
        assert not os.path.exists(paths["apps"] + ".enc")
