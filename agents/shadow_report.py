"""Shadow-mode CLI for the private copy. Records and reports; sends nothing.

Usage (private copy, PRIVATE_STORAGE_DIR outside any checkout):
  python agents/shadow_report.py predict JOB_KEY APPLY --score 88
  python agents/shadow_report.py human JOB_KEY REVIEW
  python agents/shadow_report.py feedback JOB_KEY APPLY REVIEW missed_blocker
  python agents/shadow_report.py export-cases
  python agents/shadow_report.py report

JOB_KEY is any stable private identifier (posting URL or id); only its
SHA-256 is stored. Feedback records the human verdict on an evaluation as
anonymized metadata (predicted versus human, closed-list reason category,
verdict counts); export-cases prints those labelled cases for evals, with
no company, title, posting text or free-text note ever stored. Run predictions for 1-2 weeks while deciding normally,
label each posting with your own decision, then read the report: accuracy,
false APPLY and missed APPLY are evidence only once the report says
ready_for_review (30+ labelled postings spanning 14+ days).
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from private_storage import PrivateStorage  # noqa: E402
import shadow_mode  # noqa: E402
from evaluation_explanation import (REASON_CATEGORIES, export_eval_cases,
                                    feedback_summary, record_feedback)  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    predict = sub.add_parser("predict")
    predict.add_argument("job_key")
    predict.add_argument("decision", choices=shadow_mode.DECISIONS)
    predict.add_argument("--score", type=float, default=None)
    human = sub.add_parser("human")
    human.add_argument("job_key")
    human.add_argument("decision", choices=shadow_mode.DECISIONS)
    feedback = sub.add_parser("feedback")
    feedback.add_argument("job_key")
    feedback.add_argument("predicted", choices=shadow_mode.DECISIONS)
    feedback.add_argument("human", choices=shadow_mode.DECISIONS)
    feedback.add_argument("reason_category", choices=REASON_CATEGORIES)
    feedback.add_argument("--score", type=float, default=None)
    sub.add_parser("export-cases")
    sub.add_parser("report")
    args = parser.parse_args(argv)
    storage = PrivateStorage()
    if args.command == "predict":
        record = shadow_mode.record_prediction(
            storage, args.job_key, args.decision, score=args.score)
    elif args.command == "human":
        record = shadow_mode.record_human_decision(
            storage, args.job_key, args.decision)
        # The human label doubles as feedback when it disagrees or agrees;
        # the reason category stays 'agree'/'other' unless the richer
        # feedback command names it.
    elif args.command == "feedback":
        record = record_feedback(storage, args.job_key, args.predicted,
                                 args.human, args.reason_category,
                                 score=args.score)
    elif args.command == "export-cases":
        record = export_eval_cases(storage)
    else:
        record = {**shadow_mode.report(storage),
                  **feedback_summary(storage)}
    print(json.dumps(record, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
