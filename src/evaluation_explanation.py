"""Structured evaluation explanation and anonymized human feedback.

The decision agent already investigates each posting and proposes a score;
what was missing is an explanation a human can audit requirement by
requirement, and a feedback loop that turns the human's disagreement into
eval data. This module is that contract, in code:

* ``validate_explanation`` -- strict structured-output validation of the
  agent's explanation: a summary, per-requirement verdicts
  (met/partial/missing/unknown) each carrying posting evidence and, for
  met/partial, candidate evidence, plus risks and the application angle.
  Invalid output is never coerced into shape: the caller caps the job at
  REVIEW and records the errors, so an unauditable explanation can never
  reach APPLY.
* ``record_feedback`` / ``export_eval_cases`` -- the human's verdict on an
  evaluation, stored in private storage as anonymized metadata only:
  SHA-256 of the job key, predicted versus human decision, a reason
  category from a closed list, score and requirement-verdict counts. No
  company, title, posting text, explanation text or free-text note is
  accepted by this API, so none can leak into an exported eval case.
  Exported cases join the shadow-mode report as regression material:
  every disagreement is a labelled case the next calibration change must
  not silently reintroduce.

Nothing here calls a model, sends anything or approves anything. The
agent proposes the explanation; this code decides whether it is valid
enough to trust, and the human's feedback is recorded, never acted on
automatically.
"""
import hashlib
from datetime import datetime, timezone

VERDICTS = ("met", "partial", "missing", "unknown")
DECISIONS = ("APPLY", "REVIEW", "SKIP")
REASON_CATEGORIES = (
    "agree", "score_too_high", "score_too_low", "missed_blocker",
    "false_blocker", "requirement_misread", "angle_wrong", "risk_missed",
    "salary", "location", "seniority", "other",
)
NAMESPACE = "shadow"
FEEDBACK_FILE = "feedback.jsonl"
MAX_REQUIREMENTS = 12
MAX_RISKS = 5


class ExplanationError(ValueError):
    """Structured explanation failed validation; ``errors`` lists why."""

    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


def _text(value, field, errors, *, max_len, required=True):
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            errors.append(f"{field} is required")
        return ""
    if not isinstance(value, str):
        errors.append(f"{field} must be a string")
        return ""
    if len(value) > max_len:
        errors.append(f"{field} exceeds {max_len} characters")
        return ""
    return value.strip()


def validate_explanation(payload):
    """Return the normalized explanation or raise ExplanationError.

    Strict by design: unknown keys, wrong types, verdicts outside the
    enum, evidence-free met/partial claims and oversized lists all fail.
    A requirement the posting does not let the agent judge is ``unknown``
    with posting evidence saying so, never a guessed ``met``.
    """
    errors = []
    if not isinstance(payload, dict):
        raise ExplanationError(["explanation must be an object"])
    unknown = sorted(set(payload) - {"summary", "requirements", "risks",
                                     "angle"})
    if unknown:
        errors.append(f"unknown explanation field(s): {', '.join(unknown)}")
    summary = _text(payload.get("summary"), "summary", errors, max_len=600)
    angle = _text(payload.get("angle"), "angle", errors, max_len=400)

    raw_requirements = payload.get("requirements")
    requirements = []
    if not isinstance(raw_requirements, list) or not raw_requirements:
        errors.append("requirements must be a non-empty list")
        raw_requirements = []
    if len(raw_requirements) > MAX_REQUIREMENTS:
        errors.append(f"requirements exceeds {MAX_REQUIREMENTS} entries")
    for i, item in enumerate(raw_requirements[:MAX_REQUIREMENTS]):
        field = f"requirements[{i}]"
        if not isinstance(item, dict):
            errors.append(f"{field} must be an object")
            continue
        extra = sorted(set(item) - {"requirement", "verdict",
                                    "posting_evidence",
                                    "candidate_evidence"})
        if extra:
            errors.append(f"{field} unknown field(s): {', '.join(extra)}")
        verdict = item.get("verdict")
        if verdict not in VERDICTS:
            errors.append(f"{field}.verdict must be one of {VERDICTS}")
            verdict = "unknown"
        requirements.append({
            "requirement": _text(item.get("requirement"),
                                 f"{field}.requirement", errors, max_len=200),
            "verdict": verdict,
            "posting_evidence": _text(item.get("posting_evidence"),
                                      f"{field}.posting_evidence", errors,
                                      max_len=400),
            # Candidate evidence is what makes met/partial auditable; for
            # missing/unknown there is honestly none to cite.
            "candidate_evidence": _text(
                item.get("candidate_evidence"),
                f"{field}.candidate_evidence", errors, max_len=400,
                required=verdict in ("met", "partial")),
        })

    raw_risks = payload.get("risks")
    risks = []
    if not isinstance(raw_risks, list):
        errors.append("risks must be a list")
        raw_risks = []
    if len(raw_risks) > MAX_RISKS:
        errors.append(f"risks exceeds {MAX_RISKS} entries")
    for i, risk in enumerate(raw_risks[:MAX_RISKS]):
        risks.append(_text(risk, f"risks[{i}]", errors, max_len=300))

    if errors:
        raise ExplanationError(errors)
    return {"summary": summary, "requirements": requirements,
            "risks": [r for r in risks if r], "angle": angle}


def verdict_counts(explanation):
    counts = {verdict: 0 for verdict in VERDICTS}
    if isinstance(explanation, dict):
        for item in explanation.get("requirements") or []:
            if isinstance(item, dict) and item.get("verdict") in counts:
                counts[item["verdict"]] += 1
    return counts


def _check_decision(decision, field):
    label = str(decision or "").strip().upper()
    if label not in DECISIONS:
        raise ValueError(f"{field} must be one of {DECISIONS}, "
                         f"got {decision!r}")
    return label


def record_feedback(storage, job_key, predicted, human, reason_category,
                    score=None, explanation=None, caps=None, now=None):
    """Append one anonymized human verdict. Metadata only, by construction.

    ``explanation`` is reduced to verdict counts before storage; its text
    never enters the record. ``reason_category`` is a closed list, so a
    free-text note (which could carry personal detail) cannot be stored.
    """
    key = str(job_key or "").strip()
    if not key:
        raise ValueError("job_key is required")
    if reason_category not in REASON_CATEGORIES:
        raise ValueError(f"reason_category must be one of "
                         f"{REASON_CATEGORIES}, got {reason_category!r}")
    predicted = _check_decision(predicted, "predicted")
    human = _check_decision(human, "human")
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    record = {
        "job_hash": hashlib.sha256(key.encode("utf-8")).hexdigest(),
        "predicted": predicted,
        "human": human,
        "agree": predicted == human,
        "reason_category": reason_category,
        "score": score if isinstance(score, (int, float))
        and not isinstance(score, bool) else None,
        "verdict_counts": verdict_counts(explanation),
        "caps": [str(c)[:80] for c in (caps or [])][:10],
        "recorded_at": moment.astimezone(timezone.utc).isoformat(),
    }
    storage.append_jsonl(NAMESPACE, FEEDBACK_FILE, record)
    return record


def export_eval_cases(storage):
    """Anonymized labelled cases for evals: latest feedback per job hash,
    identifiers and text already absent from the stored records."""
    latest = {}
    for record in storage.read_jsonl(NAMESPACE, FEEDBACK_FILE):
        if record.get("job_hash"):
            latest[record["job_hash"]] = record
    cases = [{
        "predicted": r.get("predicted"),
        "human": r.get("human"),
        "agree": r.get("agree"),
        "reason_category": r.get("reason_category"),
        "score": r.get("score"),
        "verdict_counts": r.get("verdict_counts"),
        "caps": r.get("caps") or [],
    } for r in latest.values()]
    cases.sort(key=lambda c: (c["agree"], c["reason_category"] or ""))
    return cases


def feedback_summary(storage):
    """Counts for the shadow report: agreement and disagreement reasons."""
    cases = export_eval_cases(storage)
    reasons = {}
    for case in cases:
        if not case["agree"]:
            reason = case["reason_category"] or "other"
            reasons[reason] = reasons.get(reason, 0) + 1
    return {
        "feedback_labelled": len(cases),
        "feedback_agree": sum(1 for c in cases if c["agree"]),
        "feedback_disagree": sum(1 for c in cases if not c["agree"]),
        "disagreement_reasons": reasons,
    }
