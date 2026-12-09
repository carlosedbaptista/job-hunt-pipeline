"""The workflows that commit job data refuse to run on a public repository.

A repository made from this code and left public would publish every posting,
score and draft it produces. The guard is in the workflow itself, before the
checkout, so no step can run first; it fails closed (an API error stops the
job, it never lets it through). The source repository's public copy skips
these jobs altogether.
"""
import os
import re

WORKFLOWS = os.path.join(os.path.dirname(__file__), "..", ".github", "workflows")
DATA_WORKFLOWS = ["add-job.yml", "job-hunt-scheduler.yml", "track-application.yml"]


def _read(name):
    with open(os.path.join(WORKFLOWS, name), encoding="utf-8") as f:
        return f.read()


def test_every_data_workflow_checks_visibility_first():
    for name in DATA_WORKFLOWS:
        text = _read(name)
        steps = text.split("    steps:\n", 1)[1]
        first = steps.lstrip().split("\n      - ", 1)[0]
        assert first.startswith("- name: Refuse to run on a public repository"), name
        assert "'private' if json.load(sys.stdin).get('private') else 'public'" in text, name
        assert '[ "$visibility" != "private" ]' in text, name
        assert "exit 1" in first, name


def test_guard_fails_closed_on_api_errors():
    # curl -f: an HTTP error is a failure, and the shell runs with -e.
    for name in DATA_WORKFLOWS:
        assert "curl -fsS" in _read(name), name


def test_the_public_source_copy_skips_these_jobs():
    for name in DATA_WORKFLOWS:
        assert re.search(r"if: \$\{\{ github\.repository != '[\w.-]+/job-hunt-pipeline' \}\}",
                         _read(name)), name


def test_the_test_workflow_is_not_guarded():
    # CI for the code itself must run everywhere, public included.
    assert "Refuse to run" not in _read("tests.yml")
