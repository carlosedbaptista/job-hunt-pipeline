"""
claim_eval.py -- measures the claim verifier on labelled sentences.

evals/claims/ holds a FICTIONAL candidate (profile.json) and sentences about
him (cases.json), each labelled true (a fact states it) or invented. Every
sentence is checked on its own and counts as FLAGGED when at least one of
its claims comes back to_confirm, or when the check could not finish (an
unverified sentence is never passed as true).

  caught       = invented sentences flagged / invented sentences
  false alarms = true sentences flagged / true sentences

Two verifiers:
  --mode lexical  the deterministic baseline, no model, no key (CI runs it)
  --mode agent    the tool-calling agent on Kimi -- real API calls, about
                  3-5 per sentence; the run prints the calls and tokens used

Usage:
  python agents/claim_eval.py --mode lexical
  python agents/claim_eval.py --mode agent --out evals/claims/last_run.json
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import claim_verifier as cv  # noqa: E402
import fact_base  # noqa: E402

EVAL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "evals", "claims")


def load_eval(eval_dir=EVAL_DIR):
    with open(os.path.join(eval_dir, "profile.json"), encoding="utf-8") as f:
        profile = json.load(f)
    with open(os.path.join(eval_dir, "cases.json"), encoding="utf-8") as f:
        cases = json.load(f)["cases"]
    fb = fact_base.FactBase(fact_base.facts_from_profile(profile))
    return fb, cases


def score(results):
    """results: [{'label': 'true'|'invented', 'flagged': bool, ...}]"""
    invented = [r for r in results if r["label"] == "invented"]
    true = [r for r in results if r["label"] == "true"]
    caught = sum(r["flagged"] for r in invented)
    alarms = sum(r["flagged"] for r in true)
    return {
        "cases": len(results),
        "invented": len(invented), "caught": caught,
        "caught_rate": round(caught / len(invented), 3) if invented else None,
        "true": len(true), "false_alarms": alarms,
        "false_alarm_rate": round(alarms / len(true), 3) if true else None,
        "missed": [r["text"] for r in invented if not r["flagged"]],
        "false_alarm_cases": [r["text"] for r in true if r["flagged"]],
    }


def run_lexical(fb, cases):
    out = []
    for case in cases:
        verdict, fact_id = cv.lexical_verify(case["text"], fb)
        out.append({**case, "flagged": verdict == cv.TO_CONFIRM, "fact_id": fact_id})
    return out


def run_agent_eval(client, fb, cases, pause=0.0):
    out = []
    totals = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "incomplete": 0,
              "models": []}
    for case in cases:
        review = cv.verify_draft(client, case["text"], fb)
        totals["calls"] += review["iterations"]
        totals["prompt_tokens"] += review["usage"].get("prompt_tokens", 0)
        totals["completion_tokens"] += review["usage"].get("completion_tokens", 0)
        model = review["usage"].get("model")
        if model and model not in totals["models"]:
            totals["models"].append(model)  # the client may fail over to another id
        incomplete = review["status"] != "checked"
        totals["incomplete"] += incomplete
        out.append({**case,
                    "flagged": incomplete or bool(review["to_confirm"]),
                    "status": review["status"],
                    "error": review["error"],
                    "claims": review["claims"],
                    "log": review["log"]})
        if pause:
            time.sleep(pause)
    return out, totals


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--mode", choices=["lexical", "agent"], default="lexical")
    ap.add_argument("--out", help="write per-case results and metrics as JSON")
    ap.add_argument("--pause", type=float, default=0.0,
                    help="seconds between cases (agent mode, rate limits)")
    args = ap.parse_args(argv)

    fb, cases = load_eval()
    totals = None
    if args.mode == "lexical":
        results = run_lexical(fb, cases)
    else:
        from kimi_client import KimiClient
        results, totals = run_agent_eval(KimiClient(), fb, cases, pause=args.pause)

    metrics = score(results)
    print(f"mode={args.mode} facts={len(fb)} cases={metrics['cases']}")
    print(f"caught invented: {metrics['caught']}/{metrics['invented']} "
          f"({metrics['caught_rate']:.0%})")
    print(f"false alarms:    {metrics['false_alarms']}/{metrics['true']} "
          f"({metrics['false_alarm_rate']:.0%})")
    if totals:
        print(f"api: {totals['calls']} calls, {totals['prompt_tokens']} prompt + "
              f"{totals['completion_tokens']} completion tokens, "
              f"{totals['incomplete']} incomplete, model(s): {', '.join(totals['models']) or '?'}")
    for text in metrics["missed"]:
        print(f"  MISSED      {text}")
    for text in metrics["false_alarm_cases"]:
        print(f"  FALSE ALARM {text}")
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump({"mode": args.mode, "metrics": metrics, "api": totals,
                       "results": results}, f, indent=2, ensure_ascii=False)
    return metrics


if __name__ == "__main__":
    main()
