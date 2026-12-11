"""Blocking document gate: no draft advances on an unsupported claim.

Phase 5 turns the claim review from advice attached to a delivered draft
into a gate in code. A CV summary + cover letter pair may be rendered,
uploaded, mailed to the candidate or bound to a human approval only when:

* the claim verifier finished (``checked``) with zero ``to_confirm``
  claims -- an unfinished, skipped or disabled check blocks, it never
  passes as clean;
* deterministic document rules hold (no em/en dash in the candidate's
  texts, no Bachelor/Master degree wording, German never above the
  configured level, availability only in the configured wording, photo
  only on the CV);
* no question for the human is open (unsupported claim, rule violation,
  unanswered application question, missing configured fact).

Nothing here rewrites a draft. A blocked draft is marked, the questions
are listed for the human, and the draft text itself is not delivered.
A verified draft is bound by hash: the verification record carries the
draft hash and the rendered-file hashes, the approval gate binds the
bundle hash, and any later edit changes a hash and invalidates both.

Trace entries are metadata only: status, counts, rule codes, supported
fact ids and hashes. Claim text, questions and draft content never enter
the trace.
"""
import hashlib
import json
import os
import re

RULES_VERSION = "document-gate-1"
CEFR_ORDER = ("A1", "A2", "B1", "B2", "C1", "C2")
_DASH_RE = re.compile(r"[\u2013\u2014]")
_DEGREE_RE = re.compile(r"\b(bachelor|master)(?:'s)?\b", re.IGNORECASE)
_GERMAN_RE = re.compile(r"\b(german|deutsch)\b", re.IGNORECASE)
_CEFR_RE = re.compile(r"\b(A1|A2|B1|B2|C1|C2)\b")
_GERMAN_STRONG_RE = re.compile(
    r"\b(fluent|fluently|native|mother tongue|business fluent|"
    r"verhandlungssicher|muttersprach\w*|fliessend|fließend)\b",
    re.IGNORECASE)
_AVAILABILITY_RE = re.compile(
    r"\b(available (?:from|to start|immediately)|availability|"
    r"start date|starting date|notice period|relocat\w+ (?:from|in|on))\b",
    re.IGNORECASE)


class DocumentGateBlocked(Exception):
    """The draft may not advance; questions for the human are attached."""

    def __init__(self, result):
        self.result = result
        super().__init__(
            f"document gate blocked: {len(result['questions'])} open "
            f"question(s), {len(result['violations'])} rule violation(s)")


def _clean(text):
    return " ".join(str(text or "").split())


def configured_german_level(profile=None, env=None):
    env = os.environ if env is None else env
    raw = (env.get("DOCUMENT_GERMAN_LEVEL") or "").strip().upper()
    if raw in CEFR_ORDER:
        return raw
    levels = (profile or {}).get("language_levels") or {}
    raw = str(levels.get("german") or "").strip().upper()
    return raw if raw in CEFR_ORDER else None


def configured_availability(profile=None, env=None):
    env = os.environ if env is None else env
    raw = _clean(env.get("DOCUMENT_AVAILABILITY_PHRASE"))
    if raw:
        return raw
    profile = profile or {}
    for key in ("availability_phrase", "document_availability",
                "availability"):
        raw = _clean(profile.get(key))
        if raw:
            return raw
    return None


def _violation(code, detail):
    return {"code": code, "detail": detail}


def deterministic_violations(summary, letter, profile=None, env=None,
                             photo_in_letter=False):
    """Rules code can decide without a model. Returns violation dicts."""
    profile = profile or {}
    violations = []
    for label, text in (("CV summary", summary), ("cover letter", letter)):
        if _DASH_RE.search(str(text or "")):
            violations.append(_violation(
                "dash_in_candidate_text",
                f"{label} contains an em or en dash; the candidate's "
                "texts never use them"))
        if _DEGREE_RE.search(str(text or "")):
            violations.append(_violation(
                "degree_wording",
                f"{label} uses Bachelor/Master wording, which is never "
                "used for this candidate's education"))
    for edu in profile.get("education") or []:
        if _DEGREE_RE.search(str(edu.get("degree") or "")):
            violations.append(_violation(
                "degree_wording",
                "the profile education degree would render with "
                "Bachelor/Master wording on the CV"))
            break

    draft = f"{summary or ''}\n{letter or ''}"
    german_level = configured_german_level(profile, env)
    for match in _GERMAN_RE.finditer(draft):
        window = draft[max(0, match.start() - 60):match.end() + 60]
        claimed = [m.group(1) for m in _CEFR_RE.finditer(window)]
        strong = bool(_GERMAN_STRONG_RE.search(window))
        if not claimed and not strong:
            continue
        if german_level is None:
            violations.append(_violation(
                "german_level_unconfigured",
                "the draft states a German level but no real level is "
                "configured (language_levels.german or "
                "DOCUMENT_GERMAN_LEVEL)"))
            break
        too_high = [c for c in claimed
                    if CEFR_ORDER.index(c) > CEFR_ORDER.index(german_level)]
        if too_high or strong:
            violations.append(_violation(
                "german_level_upgraded",
                f"the draft states German above the configured real "
                f"level {german_level}"))
            break
    languages_line = str(profile.get("languages") or "")
    line_match = re.search(r"german[^|]*?\b(A1|A2|B1|B2|C1|C2)\b",
                           languages_line, re.IGNORECASE)
    if (line_match and german_level
            and CEFR_ORDER.index(line_match.group(1).upper())
            > CEFR_ORDER.index(german_level)):
        violations.append(_violation(
            "german_level_upgraded",
            "the profile languages line would render German above the "
            f"configured real level {german_level}"))

    availability = configured_availability(profile, env)
    if _AVAILABILITY_RE.search(draft):
        if not availability:
            violations.append(_violation(
                "availability_unconfigured",
                "the draft states availability but no exact wording is "
                "configured (DOCUMENT_AVAILABILITY_PHRASE or profile "
                "availability_phrase)"))
        elif availability.lower() not in draft.lower():
            violations.append(_violation(
                "availability_wording",
                "the draft states availability without the configured "
                f"exact wording: {availability!r}"))

    if photo_in_letter:
        violations.append(_violation(
            "photo_in_cover_letter",
            "a photo belongs on the CV only, never on the cover letter"))
    return violations


def open_questions(review, violations, ev=None, profile=None):
    """Everything the human must decide before this draft can advance."""
    questions = []
    review = review or {}
    if review.get("status") != "checked":
        questions.append({
            "code": "claim_check_not_finished",
            "question": "The claim check did not finish "
                        f"({review.get('status') or 'no review'}). The draft "
                        "is unverified and cannot advance; rerun with the "
                        "verifier enabled and a non-empty fact base."})
    for claim in review.get("to_confirm") or []:
        questions.append({
            "code": "unsupported_claim",
            "question": "Confirm or remove this unsupported claim: "
                        f"{claim.get('claim')}",
            "reason": claim.get("rail") or claim.get("reason") or ""})
    for violation in violations:
        questions.append({"code": violation["code"],
                          "question": violation["detail"]})
    job = (ev or {}).get("job", ev) or {}
    for item in (job.get("application_questions")
                 or job.get("questions") or []):
        if isinstance(item, dict):
            text = _clean(item.get("question") or item.get("text"))
            answer = _clean(item.get("answer"))
        else:
            text, answer = _clean(item), ""
        if text and not answer:
            questions.append({
                "code": "unanswered_application_question",
                "question": f"Answer before finalizing: {text}"})
    profile = profile or {}
    for field in ("name", "role"):
        if not _clean(profile.get(field)):
            questions.append({
                "code": "missing_profile_fact",
                "question": f"The profile has no {field}; confirm it "
                            "before any document is finalized."})
    return questions


def draft_hash(summary, letter):
    """Hash of the exact draft pair the verifier checked."""
    payload = json.dumps({"summary": summary or "", "letter": letter or ""},
                         sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def bundle_hash(draft_sha256, file_hashes):
    """Hash binding the verified draft to the exact rendered files.

    This is the hash the approval gate binds: editing the draft text or
    any rendered file afterwards changes it and invalidates approval.
    """
    payload = json.dumps(
        {"draft_sha256": draft_sha256,
         "files": dict(sorted((file_hashes or {}).items()))},
        sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def evaluate(review, summary, letter, profile=None, ev=None, env=None,
             photo_in_letter=False):
    """Gate decision for one draft pair. Pure: no I/O, no rewriting."""
    violations = deterministic_violations(
        summary, letter, profile=profile, env=env,
        photo_in_letter=photo_in_letter)
    questions = open_questions(review, violations, ev=ev, profile=profile)
    review = review or {}
    fact_ids = sorted({fid for claim in review.get("claims_detail") or []
                       if claim.get("verdict") == "supported"
                       for fid in claim.get("fact_ids") or []}
                      | set(review.get("fact_ids") or []))
    verified = (review.get("status") == "checked"
                and not review.get("to_confirm")
                and not violations and not questions)
    return {
        "status": "verified" if verified else "blocked",
        "rules_version": RULES_VERSION,
        "draft_sha256": draft_hash(summary, letter),
        "claims": review.get("claims", 0),
        "to_confirm": len(review.get("to_confirm") or []),
        "fact_ids": fact_ids,
        "violations": violations,
        "questions": questions,
    }


def trace_entry(result, job_id=None, approval_id=None, bundle_sha256=None):
    """Metadata-only trace: counts, codes, fact ids, hashes. Never text."""
    return {
        "event": "document_gate",
        "status": result["status"],
        "rules_version": result["rules_version"],
        "job_id": str(job_id) if job_id else None,
        "claims": result["claims"],
        "to_confirm": result["to_confirm"],
        "fact_ids": result["fact_ids"],
        "violation_codes": [v["code"] for v in result["violations"]],
        "question_codes": [q["code"] for q in result["questions"]],
        "draft_sha256": result["draft_sha256"],
        "bundle_sha256": bundle_sha256,
        "approval_id": approval_id,
    }


def verification_record(result, file_hashes, approval_id=None):
    """The record stored beside a verified bundle (metadata only)."""
    if result["status"] != "verified":
        raise DocumentGateBlocked(result)
    return {
        "status": "verified",
        "rules_version": result["rules_version"],
        "draft_sha256": result["draft_sha256"],
        "bundle_sha256": bundle_hash(result["draft_sha256"], file_hashes),
        "file_hashes": dict(sorted((file_hashes or {}).items())),
        "claims": result["claims"],
        "fact_ids": result["fact_ids"],
        "approval_id": approval_id,
    }


def check_verification(record, summary, letter, file_hashes):
    """True only when draft and files are byte-identical to the verified
    bundle. Any edit after verification invalidates it."""
    if not record or record.get("status") != "verified":
        return False
    if record.get("draft_sha256") != draft_hash(summary, letter):
        return False
    return record.get("bundle_sha256") == bundle_hash(
        record["draft_sha256"], file_hashes)
