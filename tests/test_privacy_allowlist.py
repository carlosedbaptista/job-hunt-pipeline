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


def _is_private_copy():
    """The private production copy tracks operational data by design.

    Detect it from the origin remote (job-hunt-private) so the public
    allowlist still fails safe everywhere else, including no remote.
    Secret scanning below runs in both copies.
    """
    out = subprocess.run(["git", "remote", "get-url", "origin"], cwd=ROOT,
                         capture_output=True, text=True)
    return "job-hunt-private" in out.stdout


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


def test_no_orphan_package_lock():
    tracked = {p for p in _tracked() if os.path.exists(os.path.join(ROOT, p))}
    if "package-lock.json" in tracked:
        assert "package.json" in tracked


def test_no_secret_shaped_values_in_tracked_text():
    offenders = []
    for rel in _tracked():
        path = os.path.join(ROOT, rel)
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except (OSError, UnicodeDecodeError):
            continue
        if SECRET_RE.search(text):
            offenders.append(rel)
    assert offenders == []
