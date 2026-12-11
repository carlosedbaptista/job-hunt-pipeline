"""The README is the public face of this repo, so its checkable claims are
checked. Both of these had drifted by 2026-12-08: it said 460 tests when
there were 498, and it pointed at two scripts that are gitignored and so
never existed for anyone reading it on GitHub."""
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
README = os.path.join(ROOT, "README.md")


def _readme():
    with open(README, encoding="utf-8") as f:
        return f.read()


def test_readme_test_count_matches_the_suite():
    """Collected in a subprocess so the number is the whole suite's, even
    when this file is run alone or with -k. Collection only: nothing runs."""
    claimed = re.search(r"^\| Tests \| (\d+)\b", _readme(), re.MULTILINE)
    assert claimed, "README lost its '| Tests | N' row"
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "tests"],
        cwd=ROOT, capture_output=True, text=True, timeout=120,
    ).stdout
    collected = re.search(r"^(\d+) tests? collected", out, re.MULTILINE)
    assert collected, out[-2000:]
    assert int(claimed.group(1)) == int(collected.group(1)), (
        f"README says {claimed.group(1)} tests, the suite has {collected.group(1)}: "
        "update the '| Tests |' row in README.md"
    )


def test_every_relative_link_in_the_readme_exists():
    targets = re.findall(r"\]\((?!https?://|#|mailto:)([^)\s#]+)", _readme())
    assert targets, "no relative links found -- the pattern is broken"
    missing = [t for t in targets if not os.path.exists(os.path.join(ROOT, t))]
    assert missing == []


def test_every_file_path_the_readme_names_exists():
    """Backticked paths too: the two missing scripts were written as code
    spans, not links. Globs are not claims."""
    named = re.findall(r"`([\w./-]+/[\w.-]+\.(?:py|md|yml|yaml|json|txt))`", _readme())
    missing = [p for p in named if "*" not in p and not os.path.exists(os.path.join(ROOT, p))]
    assert missing == []


def test_claims_matrix_has_final_audit_and_recommended_wording():
    with open(os.path.join(ROOT, "docs", "CLAIMS.md"), encoding="utf-8") as f:
        claims = f.read()
    assert "## Final audit" in claims
    assert "Recommended CV wording" in claims
    assert "Recommended cover-letter sentence" in claims
    assert "Do not say:" in claims


def test_public_docs_do_not_claim_unwired_operation_as_live():
    for rel in ("README.md", os.path.join("docs", "CLAIMS.md")):
        with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
            text = f.read()
        assert "DeepSeek" not in text
        assert "runs no data workflow" in text or "private-copy setup" in text
