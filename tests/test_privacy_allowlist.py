"""Public-repo privacy allowlist.

Operational data belongs in the private copy/storage, never in tracked
files here. This test fails if a data path, an orphan lockfile, or a
secret-shaped value becomes tracked.
"""
import os
import re
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FORBIDDEN_PREFIXES = ("data/", "digests/", "tracker/", "generated_docs/")
SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"AKIA[0-9A-Z]{16}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)")


def _private_copy_signal(env, remote_url):
    """True only for the named private production copy.

    GitHub Actions always sets GITHUB_REPOSITORY to owner/repo, even when
    checkout leaves no usable origin remote, so both signals are read.
    Anything else, including no signal at all, is the public copy and the
    allowlist fails safe there.
    """
    if (env.get("GITHUB_REPOSITORY") or "").endswith("/job-hunt-private"):
        return True
    return "job-hunt-private" in (remote_url or "")


def _is_private_copy():
    """The private production copy tracks operational data by design."""
    out = subprocess.run(["git", "remote", "get-url", "origin"], cwd=ROOT,
                         capture_output=True, text=True)
    return _private_copy_signal(os.environ, out.stdout)


def _tracked():
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True,
                         text=True, check=True).stdout
    return [line.strip() for line in out.splitlines() if line.strip()]


@pytest.mark.skipif(_is_private_copy(),
                    reason="private copy tracks operational data by design")
def test_no_operational_data_paths_are_tracked():
    tracked = _tracked()
    offenders = [p for p in tracked if p.startswith(FORBIDDEN_PREFIXES)]
    assert offenders == []


@pytest.mark.skipif(_is_private_copy(),
                    reason="private copy keeps its own .gitignore")
def test_gitignore_blocks_operational_data():
    with open(os.path.join(ROOT, ".gitignore"), encoding="utf-8") as f:
        ignored = {line.strip() for line in f}
    for path in ("data/", "digests/", "tracker/", "generated_docs/"):
        assert path in ignored


@pytest.mark.skipif(_is_private_copy(),
                    reason="private copy keeps its node lockfile by design")
def test_no_orphan_package_lock():
    tracked = {p for p in _tracked() if os.path.exists(os.path.join(ROOT, p))}
    if "package-lock.json" in tracked:
        assert "package.json" in tracked


def _secret_scan_paths(tracked, private_copy):
    """Secret scan scope: every tracked file in public; in the private
    copy every tracked file outside the operational data trees, whose
    job-posting text is third-party content, not committed code. Code,
    config and docs are scanned in both copies."""
    if not private_copy:
        return list(tracked)
    return [p for p in tracked if not p.startswith(FORBIDDEN_PREFIXES)]


def test_no_secret_shaped_values_in_tracked_text():
    offenders = []
    for rel in _secret_scan_paths(_tracked(), _is_private_copy()):
        path = os.path.join(ROOT, rel)
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except (OSError, UnicodeDecodeError):
            continue
        if SECRET_RE.search(text):
            offenders.append(rel)
    assert offenders == []


def test_private_copy_detected_from_actions_env_without_remote():
    env = {"GITHUB_REPOSITORY": "carlosedbaptista/job-hunt-private"}
    assert _private_copy_signal(env, "") is True


def test_private_copy_detected_from_remote_without_env():
    url = "https://github.com/carlosedbaptista/job-hunt-private.git"
    assert _private_copy_signal({}, url) is True


def test_public_copy_is_not_private_by_env_or_remote():
    env = {"GITHUB_REPOSITORY": "carlosedbaptista/job-hunt-pipeline"}
    url = "https://github.com/carlosedbaptista/job-hunt-pipeline.git"
    assert _private_copy_signal(env, url) is False
    assert _private_copy_signal({}, "") is False


def test_secret_scan_scope_keeps_code_in_both_copies():
    tracked = ["agents/x.py", "config/y.json", "data/history/z.json",
               "digests/d.md", "tracker/t.json", "generated_docs/g.md"]
    assert _secret_scan_paths(tracked, private_copy=False) == tracked
    assert _secret_scan_paths(tracked, private_copy=True) == [
        "agents/x.py", "config/y.json"]
