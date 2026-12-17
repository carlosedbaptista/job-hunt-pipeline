"""
digest_generator.py  --  Generates a daily digest with the top N evaluated jobs
"""
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from utils import effective_decision


def load_evaluations():
    """The evaluator's output, or None when there is none at all.

    None and [] are different states and must stay different. A missing file
    means the evaluator never ran: that is a real failure. An empty list is
    what the evaluator deliberately writes when there was nothing new to
    score (see _no_jobs in decision_agent / job_evaluator): a quiet day, and
    a perfectly healthy run."""
    eval_file = "digests/job_evaluations_latest.json"
    if not os.path.exists(eval_file):
        return None
    with open(eval_file, "r", encoding="utf-8") as f:
        return json.load(f)


def _get_job_field(eval_item, field, default="N/A"):
    """Extracts a field from the evaluation -- supports nested OR flat format."""
    job = eval_item.get("job")
    if job and isinstance(job, dict):
        val = job.get(field)
        if val:
            return val
        en_map = {"company": "company", "title": "title", "location": "location"}
        if field in en_map:
            val = job.get(en_map[field])
            if val:
                return val
    val = eval_item.get(field)
    if val:
        return val
    en_map = {"company": "company", "title": "title", "location": "location"}
    if field in en_map:
        val = eval_item.get(en_map[field])
        if val:
            return val
    return default


def generate_digest(max_jobs=5):
    evaluations = load_evaluations()
    if evaluations is None:
        print("X No evaluations file. Run first: python agents/decision_agent.py")
        return None
    # An empty list is a quiet day, not an error. This used to exit 1 here,
    # which failed the scheduled run (a red X on 9 of 60 runs up to
    # 2026-12-06), skipped the dashboard and the orchestrator, and left
    # digest_latest.json from the PREVIOUS run in place -- so the e-mail step
    # either re-sent yesterday's top jobs or refused a stale digest, and the
    # quiet-day heartbeat it exists to send was unreachable. Now the digest
    # is written with total_evaluated = 0, which is exactly what
    # email_notifier.notify_digest checks before sending the heartbeat.

    # ERROR entries (API failures, score None) are excluded from the ranking:
    # they carry no signal and once polluted 8 weeks of history as fake 55s.
    # NOT_EVALUATED (no posting text) is NOT an API error and is counted
    # separately -- lumping them pointed you at API credits on a day the API
    # was perfectly fine (2026-08-24).
    scored = [e for e in evaluations if e.get("score") is not None and e.get("decision") != "ERROR"]
    api_errors = sum(1 for e in evaluations if e.get("decision") == "ERROR")
    no_text = sum(1 for e in evaluations if e.get("decision") == "NOT_EVALUATED")

    sorted_evals = sorted(scored, key=lambda x: x.get("score") or 0, reverse=True)
    top_jobs = sorted_evals[:max_jobs]

    timestamp = datetime.now()
    digest = {
        "generated_at": timestamp.isoformat(),
        "total_evaluated": len(scored),
        "evaluation_errors": api_errors,
        "not_evaluated_no_text": no_text,
        # Jobs whose posting text was too thin to judge (an e-mail alert card
        # carries a title and nothing else, or a truncated teaser).
        # Calibration caps them below REVIEW, so tracking this ratio over
        # time is how you see
        # whether agents/description_enricher.py is actually finding matches.
        "scored_title_only": sum(1 for e in scored if e.get("insufficient_info")),
        # Full-text resolution provenance counts: resolved on official
        # routes, unresolved with attempts recorded, or not attempted
        # (budget/identity) with the reason on the record.
        "resolution_resolved": sum(
            1 for e in scored
            if (e.get("posting_resolution") or {}).get("status") == "resolved"),
        "resolution_unresolved": sum(
            1 for e in scored
            if (e.get("posting_resolution") or {}).get("status") == "unresolved"),
        "resolution_not_attempted": sum(
            1 for e in scored
            if (e.get("posting_resolution") or {}).get("status") == "not_attempted"),
        "top_jobs": top_jobs,
    }
    return digest, top_jobs


def format_digest_text(digest, top_jobs):
    lines = []
    lines.append("=" * 70)
    lines.append("JOB HUNT -- DAILY DIGEST")
    lines.append(f"Generated: {digest['generated_at'][:10]} {digest['generated_at'][11:16]}")
    lines.append("=" * 70)
    lines.append("")
    lines.append(f"Total jobs evaluated: {digest['total_evaluated']}")
    if digest.get("evaluation_errors"):
        lines.append(f"!! NOT evaluated (API errors): {digest['evaluation_errors']} "
                     f"-- check digests/evaluation_errors.txt and API credits")
    if digest.get("not_evaluated_no_text"):
        lines.append(f"   Skipped (no posting text): {digest['not_evaluated_no_text']} "
                     f"-- not scored, no API call spent")
    if digest.get("scored_title_only"):
        lines.append(f"   Of these, {digest['scored_title_only']} had no posting text "
                     f"(insufficient posting text, capped below REVIEW)")
    if any(digest.get(k) for k in ("resolution_resolved",
                                   "resolution_unresolved",
                                   "resolution_not_attempted")):
        lines.append(
            f"   Full-text resolution: {digest.get('resolution_resolved', 0)} "
            f"resolved on official routes, "
            f"{digest.get('resolution_unresolved', 0)} unresolved, "
            f"{digest.get('resolution_not_attempted', 0)} not attempted "
            f"(attempts and reasons on each record)")
    lines.append("")
    lines.append("TOP JOBS (sorted by fit score):")
    lines.append("-" * 70)
    if not top_jobs:
        lines.append("")
        lines.append("Quiet day: no new postings to evaluate in this run.")

    for i, job_eval in enumerate(top_jobs, 1):
        score = job_eval.get("score", 0)
        # Always derived, never trusted from the stored recommendation/
        # decision field: the model's freeform decision text can drift from
        # what its own score implies. effective_decision = thresholds +
        # hard-blocker lock + low-confidence cap (see src/utils.py).
        recommendation = effective_decision(job_eval)

        company = _get_job_field(job_eval, "company")
        title = _get_job_field(job_eval, "title")
        location = _get_job_field(job_eval, "location")
        url = _get_job_field(job_eval, "url")
        portal = _get_job_field(job_eval, "portal")

        icon = ">>>" if recommendation == "APPLY" else "!!" if recommendation == "REVIEW" else "XXX"

        lines.append("")
        lines.append(f"{i}. {icon} [{score}/100] {company}")
        lines.append(f"   Title: {title}")
        lines.append(f"   Location: {location} | Source: {portal}")
        lines.append(f"   Status: {recommendation}")
        prov = job_eval.get("posting_resolution") or {}
        if prov.get("status") == "resolved":
            lines.append(f"   Full text: {prov.get('provider')} "
                         f"({prov.get('source_host')}, {prov.get('chars')} chars, "
                         f"sha256 {str(prov.get('sha256') or '')[:12]})")
        elif prov.get("status") in ("unresolved", "not_attempted"):
            attempts = prov.get("attempts") or []
            routes = ", ".join(f"{a.get('route')}:{a.get('outcome')}"
                               for a in attempts) or "none"
            lines.append(f"   Full text {prov.get('status')}: "
                         f"{prov.get('failure_reason') or 'no reason recorded'} "
                         f"(attempts: {routes})")

        key_points = job_eval.get("key_match_points", [])
        if key_points:
            lines.append(f"   Highlights: {'; '.join(key_points[:2])}")

        # Blockers (hard eligibility issues, e.g. an unmet language
        # requirement) and notes (minor, soft considerations) get different
        # visual weight -- lumping "Docker listed as basics" under the same
        # alarming "!! Issues" label as "you don't speak the required
        # language" made every concern read equally serious.
        concerns = job_eval.get("red_flags") or []
        blockers = [c for c in concerns if str(c).startswith("Blocker:")]
        notes = [c for c in concerns if not str(c).startswith("Blocker:")]
        if blockers:
            lines.append(f"   ⛔ Blocker: {'; '.join(b[len('Blocker:'):].strip() for b in blockers)}")
        if notes:
            lines.append(f"   Note: {'; '.join(notes[:2])}")

        # Structured explanation from the decision agent: why this is (or
        # is not) interesting, requirement by requirement, with the risk
        # and the angle. Absent in rules mode and older records.
        explanation = job_eval.get("explanation")
        if isinstance(explanation, dict):
            if explanation.get("summary"):
                lines.append(f"   Why: {explanation['summary']}")
            for item in (explanation.get("requirements") or [])[:6]:
                if isinstance(item, dict):
                    lines.append(
                        f"   [{item.get('verdict', '?')}] "
                        f"{item.get('requirement', '')} -- "
                        f"{item.get('posting_evidence', '')}")
            for risk in (explanation.get("risks") or [])[:3]:
                lines.append(f"   Risk: {risk}")
            if explanation.get("angle"):
                lines.append(f"   Angle: {explanation['angle']}")
        elif job_eval.get("explanation_errors"):
            lines.append("   Why: explanation invalid, capped at REVIEW ("
                         + "; ".join(job_eval["explanation_errors"][:2])
                         + ")")

        if url and url != "N/A":
            lines.append(f"   Link: {url[:80]}...")

    lines.append("")
    lines.append("=" * 70)
    lines.append("NEXT STEPS:")
    lines.append("  1. Pick the jobs you want and apply manually -- the pipeline never")
    lines.append("     submits anything without your explicit approval.")
    lines.append("  2. Record each application: GitHub Actions -> 'Track Application' workflow.")
    lines.append("  3. Want a second opinion on a posting? Re-run the 'Add Job' workflow;")
    lines.append("     re-evaluating replaces the old record automatically.")
    lines.append("=" * 70)
    lines.append("")
    return "\n".join(lines)


def save_digest(digest, text):
    os.makedirs("digests", exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M")

    json_file = f"digests/digest_{timestamp}.json"
    with open(json_file, "w", encoding="utf-8") as f:
        json.dump(digest, f, ensure_ascii=False, indent=2)

    txt_file = f"digests/digest_{timestamp}.txt"
    with open(txt_file, "w", encoding="utf-8") as f:
        f.write(text)

    with open("digests/digest_latest.json", "w", encoding="utf-8") as f:
        json.dump(digest, f, ensure_ascii=False, indent=2)

    with open("digests/digest_latest.txt", "w", encoding="utf-8") as f:
        f.write(text)

    return json_file, txt_file


if __name__ == "__main__":
    result = generate_digest(max_jobs=5)
    if not result:
        exit(1)
    digest, top_jobs = result
    text = format_digest_text(digest, top_jobs)
    # Save before printing: job text can contain arbitrary Unicode (e.g. a
    # model response with "*"), and a narrow console encoding (Windows
    # cp1252) can raise UnicodeEncodeError on print -- that must never cost
    # the saved digest.
    json_file, txt_file = save_digest(digest, text)
    try:
        print(text)
    except UnicodeEncodeError:
        print(text.encode(sys.stdout.encoding or "utf-8", errors="replace").decode(sys.stdout.encoding or "utf-8"))
    print(f"\nOK Digest saved:")
    print(f"   * {json_file}")
    print(f"   * {txt_file}")
    print(f"   * digests/digest_latest.json (latest)")
    print(f"   * digests/digest_latest.txt (latest)")
