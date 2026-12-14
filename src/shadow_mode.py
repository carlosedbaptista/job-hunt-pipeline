"""Shadow-mode precision harness: predictions versus human decisions.

Shadow mode measures whether the pipeline's APPLY/REVIEW/SKIP predictions
match what the human actually decides, without sending anything. The
private copy records one prediction per evaluated posting and, later, the
human's own decision for the same posting; ``report`` joins them and
computes exact-match accuracy, false APPLY (predicted APPLY, human said
otherwise: the dangerous error), missed APPLY, per-class precision/recall
and labelling coverage.

Privacy by construction: records live in the ``shadow`` namespace of
private storage (outside git, git-worktree roots refused by
``PrivateStorage``) and store only a SHA-256 of the job key, the decision
labels, the score and cap codes. Posting text, titles, companies and
profile content are never accepted by this API, so they cannot leak into
the public repository or a report. Nothing here sends, approves or
submits; it only records and counts.

A report is evidence only after enough labelled decisions over enough
days. ``ready_for_review`` flips at ``MIN_LABELLED`` labelled postings
spanning ``MIN_SPAN_DAYS`` days; before that the numbers are a progress
meter, not a precision claim.
"""
import hashlib
from datetime import datetime, timezone

DECISIONS = ("APPLY", "REVIEW", "SKIP")
NAMESPACE = "shadow"
PREDICTIONS_FILE = "predictions.jsonl"
HUMAN_FILE = "human_decisions.jsonl"
MIN_LABELLED = 30
MIN_SPAN_DAYS = 14


def _job_hash(job_key):
    key = str(job_key or "").strip()
    if not key:
        raise ValueError("job_key is required")
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _check_decision(decision):
    label = str(decision or "").strip().upper()
    if label not in DECISIONS:
        raise ValueError(f"decision must be one of {DECISIONS}, got {decision!r}")
    return label


def _now_iso(now=None):
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()


def record_prediction(storage, job_key, predicted, score=None, caps=None,
                      now=None):
    """Append one pipeline prediction. Metadata only; returns the record."""
    record = {
        "job_hash": _job_hash(job_key),
        "predicted": _check_decision(predicted),
        "score": score if isinstance(score, (int, float)) else None,
        "caps": [str(c) for c in (caps or [])],
        "recorded_at": _now_iso(now),
    }
    storage.append_jsonl(NAMESPACE, PREDICTIONS_FILE, record)
    return record


def record_human_decision(storage, job_key, human, now=None):
    """Append the human's own decision for a posting. Returns the record."""
    record = {
        "job_hash": _job_hash(job_key),
        "human": _check_decision(human),
        "recorded_at": _now_iso(now),
    }
    storage.append_jsonl(NAMESPACE, HUMAN_FILE, record)
    return record


def _latest_by_job(records, field):
    latest = {}
    for record in records:
        if record.get("job_hash") and record.get(field) in DECISIONS:
            latest[record["job_hash"]] = record
    return latest


def report(storage):
    """Join latest prediction and latest human decision per posting."""
    predictions = _latest_by_job(
        storage.read_jsonl(NAMESPACE, PREDICTIONS_FILE), "predicted")
    human = _latest_by_job(
        storage.read_jsonl(NAMESPACE, HUMAN_FILE), "human")
    labelled_hashes = [h for h in predictions if h in human]
    pairs = [(predictions[h]["predicted"], human[h]["human"])
             for h in labelled_hashes]
    labelled = len(pairs)
    exact = sum(1 for predicted, actual in pairs if predicted == actual)
    false_apply = sum(1 for p, a in pairs if p == "APPLY" and a != "APPLY")
    missed_apply = sum(1 for p, a in pairs if p != "APPLY" and a == "APPLY")
    per_class = {}
    for label in DECISIONS:
        predicted_as = sum(1 for p, _ in pairs if p == label)
        actual_as = sum(1 for _, a in pairs if a == label)
        correct = sum(1 for p, a in pairs if p == label and a == label)
        per_class[label] = {
            "predicted": predicted_as,
            "actual": actual_as,
            "correct": correct,
            "precision": round(correct / predicted_as, 3)
            if predicted_as else None,
            "recall": round(correct / actual_as, 3) if actual_as else None,
        }
    stamps = []
    for h in labelled_hashes:
        for record in (predictions[h], human[h]):
            try:
                stamps.append(datetime.fromisoformat(record["recorded_at"]))
            except (KeyError, TypeError, ValueError):
                pass
    span_days = 0
    if len(stamps) >= 2:
        span_days = (max(stamps) - min(stamps)).days
    return {
        "predictions": len(predictions),
        "labelled": labelled,
        "coverage": round(labelled / len(predictions), 3)
        if predictions else None,
        "exact": exact,
        "accuracy": round(exact / labelled, 3) if labelled else None,
        "false_apply": false_apply,
        "missed_apply": missed_apply,
        "per_class": per_class,
        "span_days": span_days,
        "ready_for_review": labelled >= MIN_LABELLED
        and span_days >= MIN_SPAN_DAYS,
        "min_labelled": MIN_LABELLED,
        "min_span_days": MIN_SPAN_DAYS,
    }
