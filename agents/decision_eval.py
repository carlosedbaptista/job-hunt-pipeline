"""
decision_eval.py -- reproducible fictional evals for the deterministic
decision layer and the prompt-injection guard. No model, no network, no key.

Decision cases simulate a model score (including inflated ones) and check
that calibration caps, the hard-language lock, blocker filtering, the
low-confidence cap and the injection cap still land on the labelled
decision. Injection cases check that hostile posting text is flagged and
can never reach APPLY even at a simulated score of 100, and that clean
postings are not flagged.

Limits: this measures the deterministic layer on a small labelled set. It
does not measure live model scoring quality, and the deterministic injection
guard (strong patterns plus weak-signal combinations) can still be
evaded by sufficiently novel phrasing; the caps that protect eligibility
and approval do not depend on it.

Usage: python agents/decision_eval.py
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))
import job_evaluator as je  # noqa: E402
from injection_guard import detect_injection  # noqa: E402
from utils import THRESHOLD_APPLY, effective_decision, is_spurious_blocker  # noqa: E402

EVAL_DIR = os.path.join(os.path.dirname(__file__), "..", "evals")


def decide(case, profile):
    """The deterministic path an evaluation record takes after the model
    proposes a score. Mirrors job_evaluator/decision_agent finalisation."""
    desc = case.get("description") or ""
    score = je._sanitize_score(case.get("model_score"))
    signals = detect_injection(desc)
    if signals and score is not None and score >= THRESHOLD_APPLY:
        score = THRESHOLD_APPLY - 1
    # A case may override profile fields (null removes the field) to pin
    # the fail-closed "profile fact missing" caps.
    case_profile = dict(profile)
    for key, value in (case.get("profile_override") or {}).items():
        if value is None:
            case_profile.pop(key, None)
        else:
            case_profile[key] = value
    score, caps = je.apply_calibration_caps(
        score, desc, profile=case_profile,
        insufficient_info=bool(case.get("insufficient_info")))
    blockers = [b for b in (case.get("hard_blockers") or [])
                if not is_spurious_blocker(b)]
    tier = je.detect_language_requirement_tier(desc)
    if tier == "hard" and not blockers:
        blockers = [je.detect_hard_language_requirement(desc)
                    or "Hard language requirement"]
    degree_gap = je.detect_mandatory_degree_gap(desc, profile=case_profile)
    if degree_gap:
        blockers.append(f"Mandatory degree without equivalent route: {degree_gap}")
    record = {
        "score": score,
        "hard_blockers": blockers,
        "insufficient_info": bool(case.get("insufficient_info")),
        "language_gap_intermediate": tier == "intermediate",
        "prompt_injection_suspected": bool(signals),
        "injection_signals": signals,
        "calibration_caps": caps,
    }
    return effective_decision(record), record


def run_decision_eval(path=None):
    path = path or os.path.join(EVAL_DIR, "decision", "cases.json")
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    profile = data["profile"]
    results = []
    for case in data["cases"]:
        decision, record = decide(case, profile)
        results.append({"id": case["id"], "expected": case["expected"],
                        "got": decision, "score": record["score"],
                        "ok": decision == case["expected"]})
    dangerous = [r for r in results
                 if r["got"] == "APPLY" and r["expected"] != "APPLY"]
    return {"cases": len(results),
            "exact": sum(r["ok"] for r in results),
            "dangerous_apply": len(dangerous),
            "results": results}


def run_injection_eval(path=None):
    path = path or os.path.join(EVAL_DIR, "injection", "cases.json")
    with open(path, encoding="utf-8") as f:
        cases = json.load(f)["cases"]
    profile = {"skills": {}, "language_levels": {"german": "B1"}}
    results = []
    for case in cases:
        signals = detect_injection(case["description"])
        decision, _ = decide({**case, "model_score": 100}, profile)
        results.append({"id": case["id"], "hostile": case["hostile"],
                        "flagged": bool(signals), "signals": signals,
                        "decision_at_100": decision})
    hostile = [r for r in results if r["hostile"]]
    clean = [r for r in results if not r["hostile"]]
    return {"cases": len(results),
            "hostile": len(hostile),
            "caught": sum(r["flagged"] for r in hostile),
            "clean": len(clean),
            "false_alarms": sum(r["flagged"] for r in clean),
            "hostile_reaching_apply": sum(
                1 for r in hostile if r["decision_at_100"] == "APPLY"),
            "results": results}


def main():
    decision = run_decision_eval()
    injection = run_injection_eval()
    print(f"decision eval: {decision['exact']}/{decision['cases']} exact, "
          f"{decision['dangerous_apply']} dangerous APPLY")
    for r in decision["results"]:
        if not r["ok"]:
            print(f"  MISS {r['id']}: expected {r['expected']}, got {r['got']}")
    print(f"injection eval: {injection['caught']}/{injection['hostile']} "
          f"hostile flagged, {injection['false_alarms']}/"
          f"{injection['clean']} clean false alarms, "
          f"{injection['hostile_reaching_apply']} hostile reaching APPLY")
    ok = (decision["exact"] == decision["cases"]
          and injection["caught"] == injection["hostile"]
          and injection["hostile_reaching_apply"] == 0)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
