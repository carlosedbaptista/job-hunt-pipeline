"""Shadow mode: prediction versus human decision, private and send-free."""
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from private_storage import PrivateStorage  # noqa: E402
import shadow_mode  # noqa: E402

NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)


@pytest.fixture()
def storage(tmp_path):
    return PrivateStorage(root=str(tmp_path / "private"))


def test_prediction_stores_hash_not_job_key(storage):
    record = shadow_mode.record_prediction(
        storage, "https://example.invalid/jobs/secret-title", "APPLY",
        score=88, caps=["central_stack"], now=NOW)
    assert "secret-title" not in str(record)
    assert len(record["job_hash"]) == 64
    saved = storage.read_jsonl("shadow", "predictions.jsonl")
    assert saved == [record]


def test_invalid_decision_and_empty_key_refused(storage):
    with pytest.raises(ValueError):
        shadow_mode.record_prediction(storage, "job-1", "MAYBE", now=NOW)
    with pytest.raises(ValueError):
        shadow_mode.record_human_decision(storage, "", "APPLY", now=NOW)


def test_report_counts_accuracy_false_and_missed_apply(storage):
    cases = [("a", "APPLY", "APPLY"), ("b", "APPLY", "SKIP"),
             ("c", "REVIEW", "APPLY"), ("d", "SKIP", "SKIP"),
             ("e", "REVIEW", "REVIEW")]
    for key, predicted, human in cases:
        shadow_mode.record_prediction(storage, key, predicted, now=NOW)
        shadow_mode.record_human_decision(storage, key, human, now=NOW)
    result = shadow_mode.report(storage)
    assert result["labelled"] == 5
    assert result["exact"] == 3
    assert result["accuracy"] == 0.6
    assert result["false_apply"] == 1
    assert result["missed_apply"] == 1
    assert result["coverage"] == 1.0
    assert result["per_class"]["APPLY"]["precision"] == 0.5
    assert result["per_class"]["APPLY"]["recall"] == 0.5
    assert result["ready_for_review"] is False


def test_unlabelled_predictions_lower_coverage_not_accuracy(storage):
    shadow_mode.record_prediction(storage, "a", "APPLY", now=NOW)
    shadow_mode.record_prediction(storage, "b", "SKIP", now=NOW)
    shadow_mode.record_human_decision(storage, "a", "APPLY", now=NOW)
    result = shadow_mode.report(storage)
    assert result["predictions"] == 2
    assert result["labelled"] == 1
    assert result["coverage"] == 0.5
    assert result["accuracy"] == 1.0


def test_latest_record_per_job_wins(storage):
    shadow_mode.record_prediction(storage, "a", "APPLY", now=NOW)
    shadow_mode.record_prediction(
        storage, "a", "SKIP", now=NOW + timedelta(days=1))
    shadow_mode.record_human_decision(storage, "a", "SKIP", now=NOW)
    result = shadow_mode.report(storage)
    assert result["predictions"] == 1
    assert result["exact"] == 1
    assert result["false_apply"] == 0


def test_empty_report_is_honest(storage):
    result = shadow_mode.report(storage)
    assert result["labelled"] == 0
    assert result["accuracy"] is None
    assert result["coverage"] is None
    assert result["ready_for_review"] is False


def test_ready_only_after_volume_and_span(storage):
    for i in range(shadow_mode.MIN_LABELLED):
        when = NOW + timedelta(days=shadow_mode.MIN_SPAN_DAYS if i else 0)
        shadow_mode.record_prediction(storage, f"job-{i}", "REVIEW", now=when)
        shadow_mode.record_human_decision(storage, f"job-{i}", "REVIEW",
                                          now=when)
    result = shadow_mode.report(storage)
    assert result["labelled"] == shadow_mode.MIN_LABELLED
    assert result["span_days"] >= shadow_mode.MIN_SPAN_DAYS
    assert result["ready_for_review"] is True


def test_shadow_namespace_is_private_storage_only(storage):
    shadow_mode.record_prediction(storage, "a", "REVIEW", now=NOW)
    assert storage.list_names("shadow") == ["predictions.jsonl"]
    assert os.path.commonpath([storage.root,
                               os.path.join(storage.root, "shadow")]) \
        == storage.root
