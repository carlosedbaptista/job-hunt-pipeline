"""Structured explanation validation and anonymized human feedback.

All postings, companies and people here are fictional. The point under
test: an explanation is auditable requirement by requirement or it caps
the job at REVIEW, and human feedback becomes eval data without ever
storing company, title, posting text or a free-text note.
"""
import json

import pytest

import decision_agent as da
from evaluation_explanation import (ExplanationError, export_eval_cases,
                                    feedback_summary, record_feedback,
                                    validate_explanation, verdict_counts)
from private_storage import PrivateStorage

VALID = {
    "summary": "Agent role matching the candidate shape",
    "requirements": [
        {"requirement": "Python LLM agents", "verdict": "met",
         "posting_evidence": "Build LLM agent workflows in Python",
         "candidate_evidence": "Python tool-calling agents in profile"},
        {"requirement": "Fluent German", "verdict": "missing",
         "posting_evidence": "Fluent German required",
         "candidate_evidence": ""},
        {"requirement": "Salary band", "verdict": "unknown",
         "posting_evidence": "No salary disclosed",
         "candidate_evidence": ""},
    ],
    "risks": ["German requirement may harden in interview"],
    "angle": "Lead with the public agent pipeline and its guardrails",
}


def test_valid_explanation_normalizes_and_counts_verdicts():
    explanation = validate_explanation(VALID)
    assert explanation["requirements"][0]["verdict"] == "met"
    assert verdict_counts(explanation) == {
        "met": 1, "partial": 0, "missing": 1, "unknown": 1}


@pytest.mark.parametrize("mutate", [
    lambda p: p.pop("angle"),
    lambda p: p.update(extra="nope"),
    lambda p: p.update(requirements=[]),
    lambda p: p["requirements"][0].update(verdict="probably"),
    lambda p: p["requirements"][0].update(candidate_evidence=""),
    lambda p: p["requirements"][0].update(posting_evidence=""),
    lambda p: p.update(risks="one big risk"),
    lambda p: p.update(summary="x" * 601),
])
def test_invalid_explanations_are_rejected_with_errors(mutate):
    import copy
    payload = copy.deepcopy(VALID)
    mutate(payload)
    with pytest.raises(ExplanationError) as caught:
        validate_explanation(payload)
    assert caught.value.errors


def test_missing_explanation_is_an_error_not_a_default():
    with pytest.raises(ExplanationError):
        validate_explanation(None)


# -- decision-agent wiring ----------------------------------------------------

class _FakeClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = 0

    def chat_completion(self, messages, max_tokens=1000, tools=None, tool_choice=None):
        self.calls += 1
        if self.calls == 1:
            return {"content": None, "tool_calls": [{
                "id": "c1", "type": "function",
                "function": {"name": "record_decision",
                             "arguments": json.dumps(self.payload)}}],
                "usage": {}, "model": "fake"}
        return {"content": "done", "tool_calls": [], "usage": {},
                "model": "fake"}


JOB = {"title": "AI Engineer", "company": "Fictional Robotics",
       "location": "Zurich", "url": "https://example.invalid/job",
       "description": ("Build LLM agent workflows and data pipelines in "
                       "Python and SQL. English is our working language. "
                       ) * 6}


def _evaluate(monkeypatch, explanation):
    payload = {"score": 88, "decision": "APPLY", "rationale": "Strong fit",
               "concerns": [], "hard_blockers": [],
               "language_requirement": "none", "explanation": explanation}
    monkeypatch.setattr(da, "KimiClient",
                        lambda *a, **k: _FakeClient(payload))
    return da.evaluate_job(dict(JOB))


def test_agent_record_carries_validated_explanation(monkeypatch):
    record = _evaluate(monkeypatch, VALID)
    assert record["decision"] == "APPLY"
    assert record["explanation"]["angle"].startswith("Lead with")
    assert record["explanation_errors"] == []


def test_invalid_explanation_caps_apply_at_review(monkeypatch):
    broken = dict(VALID, requirements=[{
        "requirement": "Python", "verdict": "met",
        "posting_evidence": "Python required", "candidate_evidence": ""}])
    record = _evaluate(monkeypatch, broken)
    assert record["score"] == 79
    assert record["decision"] == "REVIEW"
    assert record["explanation"] is None
    assert any("candidate_evidence" in e
               for e in record["explanation_errors"])
    assert any("capped at REVIEW" in flag for flag in record["red_flags"])


def test_missing_explanation_caps_apply_at_review(monkeypatch):
    record = _evaluate(monkeypatch, None)
    assert record["decision"] == "REVIEW"
    assert record["explanation_errors"]


def test_digest_renders_explanation_risk_and_angle():
    from digest_generator import format_digest_text
    digest = {"generated_at": "2026-01-05T10:00:00", "total_evaluated": 1,
              "evaluation_errors": 0, "not_evaluated_no_text": 0,
              "scored_title_only": 0}
    job_eval = {"score": 88, "decision": "APPLY", "explanation": VALID,
                "job": {"company": "Fictional Robotics",
                        "title": "AI Engineer", "location": "Zurich",
                        "url": "https://example.invalid/job"}}
    text = format_digest_text(digest, [job_eval])
    assert "Why: Agent role matching" in text
    assert "[missing] Fluent German" in text
    assert "Risk: German requirement" in text
    assert "Angle: Lead with" in text


# -- anonymized feedback --------------------------------------------------------

def test_feedback_stores_metadata_only_and_exports_eval_cases(tmp_path):
    storage = PrivateStorage(root=str(tmp_path / "storage"))
    record = record_feedback(
        storage, "https://example.invalid/secret-job", "APPLY", "SKIP",
        "missed_blocker", score=88, explanation=validate_explanation(VALID),
        caps=["hard language requirement caps score below REVIEW (SKIP)"])
    assert record["agree"] is False
    assert record["verdict_counts"]["missing"] == 1
    blob = json.dumps(record)
    assert "secret-job" not in blob
    assert "Fictional" not in blob and "German" not in blob
    cases = export_eval_cases(storage)
    assert cases == [{
        "predicted": "APPLY", "human": "SKIP", "agree": False,
        "reason_category": "missed_blocker", "score": 88,
        "verdict_counts": {"met": 1, "partial": 0, "missing": 1,
                           "unknown": 1},
        "caps": ["hard language requirement caps score below REVIEW "
                 "(SKIP)"]}]
    summary = feedback_summary(storage)
    assert summary["feedback_disagree"] == 1
    assert summary["disagreement_reasons"] == {"missed_blocker": 1}


def test_feedback_rejects_free_text_reason_and_bad_decisions(tmp_path):
    storage = PrivateStorage(root=str(tmp_path / "storage"))
    with pytest.raises(ValueError):
        record_feedback(storage, "job-1", "APPLY", "SKIP",
                        "recruiter was rude to me personally")
    with pytest.raises(ValueError):
        record_feedback(storage, "job-1", "MAYBE", "SKIP", "other")
    with pytest.raises(ValueError):
        record_feedback(storage, "", "APPLY", "SKIP", "other")


def test_feedback_latest_wins_per_job(tmp_path):
    storage = PrivateStorage(root=str(tmp_path / "storage"))
    record_feedback(storage, "job-1", "APPLY", "SKIP", "missed_blocker")
    record_feedback(storage, "job-1", "APPLY", "APPLY", "agree")
    cases = export_eval_cases(storage)
    assert len(cases) == 1 and cases[0]["agree"] is True
