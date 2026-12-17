"""
description_enricher.py -- Mandatory full-text resolution before scoring.

Why this exists
---------------
Jobs arrive with absent, short or truncated descriptions: e-mail alert
cards carry a title and nothing else, and Adzuna ships exactly 500
characters cut mid-sentence, so the requirements section is missing.
Insufficient text caps below REVIEW (69/SKIP) because the disqualifiers
were never seen. Resolution is how a posting earns a real evaluation.

For every insufficient posting this stage runs the deterministic chain in
agents/posting_resolver.py: official non-LinkedIn URL, employer ATS
boards, the Adzuna API (teaser only, never full text), official careers
pages when a domain is known. LinkedIn and other aggregator links are
identity only and are never fetched. The evaluators run the same gate
before scoring, and the decision agent has a closed remedy tool, so no
path scores insufficient text without an attempt on record.

Safety properties (this step must never damage a run):
  * a wrong description is far worse than no description, so identity
    matching (company, title, location) is deliberately conservative;
  * budgets are explicit: RESOLVE_MAX_JOBS postings per run and
    ENRICH_MAX_LOOKUPS Adzuna calls; jobs past a budget record the reason
    instead of being silently skipped;
  * every outcome leaves provenance (attempts, reason, source host,
    character count, SHA-256) on the job for the record and digest;
  * no credentials, no network, no match, any exception: the job keeps
    its text, stays capped below REVIEW, and the pipeline continues.

Usage: python agents/description_enricher.py
       (reads and rewrites digests/new_jobs_latest.json)
"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from adzuna_ingestor import fetch_adzuna, normalize_job
from deduplicator import normalize, normalize_company
from utils import (MIN_DESCRIPTION_CHARS, is_truncated_description,
                   load_json, save_json)
from injection_guard import detect_injection
from posting_resolver import location_match, provenance_of, resolve_job

JOBS_FILE = os.path.join("digests", "new_jobs_latest.json")

# Cost guard, mirroring MAX_EVALUATIONS_PER_RUN. The daily ingestor already
# spends up to ADZUNA_MAX_HITS (35) calls per run, twice a day; Adzuna's free
# tier allows 100/day, so the enricher gets a small, explicit slice.
ENRICH_MAX_LOOKUPS = int(os.environ.get("ENRICH_MAX_LOOKUPS", "12"))

# How far back Adzuna may look for the same posting. Alert e-mails lag the
# original posting by a few days, so this is wider than the ingestor's 7.
ENRICH_MAX_DAYS_OLD = int(os.environ.get("ENRICH_MAX_DAYS_OLD", "30"))
# How many truncated postings to chase on the employers' ATS boards per run.
# Costs no Adzuna quota (different hosts entirely), only runner time, and the
# per-company cache means repeated employers are nearly free.
RESOLVE_MAX_JOBS = int(os.environ.get("RESOLVE_MAX_JOBS", "30"))

# Match thresholds. Title similarity is Jaccard over normalized word sets.
# With a confirmed company match a partial title match is enough ("Working
# Student Data Analyst 60-80%" vs "Working Student Data Analyst"); without
# one, only an exact normalized title is accepted.
TITLE_SIMILARITY_WITH_COMPANY = 0.6

# Noise that job boards put in titles and Adzuna's free-text search does not
# handle well ("(f/m/d)", "60-80%", "100%", "m/w/d").
_TITLE_NOISE_RE = re.compile(
    r"\(\s*[fmwdhx](?:\s*[/|]\s*[fmwdhx])+\s*\)|\b\d{1,3}\s*[-–]\s*\d{1,3}\s*%|\b\d{1,3}\s*%",
    re.IGNORECASE,
)


def search_terms(title: str) -> str:
    """The title reduced to plain words Adzuna can search on."""
    cleaned = _TITLE_NOISE_RE.sub(" ", title or "")
    cleaned = re.sub(r"[^\w\s&+-]", " ", cleaned, flags=re.UNICODE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    # Very long titles ("... - Paid Media, Content & KI") return nothing;
    # the first words carry the role.
    return " ".join(cleaned.split()[:8])


def _title_similarity(a: str, b: str) -> float:
    """Jaccard over normalized word sets. 1.0 means the same title."""
    wa, wb = set(normalize(a).split()), set(normalize(b).split())
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def _match_score(job, candidate):
    """How confident we are that `candidate` (an Adzuna posting) is the same
    job as `job` (an e-mail card). Returns None when it is not a match.

    Conservative by design: attaching the description of a *different* job
    would silently corrupt a score, which is worse than the blind score this
    step is trying to fix."""
    job_company = normalize_company(job.get("company", ""))
    cand_company = normalize_company(candidate.get("company", ""))
    similarity = _title_similarity(job.get("title", ""), candidate.get("title", ""))
    if location_match(job.get("location", ""), candidate.get("location", "")) is False:
        return None

    company_known = job_company not in ("", "unknown") and \
        str(job.get("company", "")).strip().lower() not in _NOT_EMPLOYERS
    if company_known:
        # One may carry a suffix the other drops ("Meridian" / "Meridian
        # Digital"), so accept a containment match on the token sequence.
        same_company = (
            job_company == cand_company
            or job_company in cand_company
            or cand_company in job_company
        )
        if not same_company:
            return None
        return similarity if similarity >= TITLE_SIMILARITY_WITH_COMPANY else None

    # No company to corroborate with: only an exact title match is trusted.
    return similarity if similarity >= 1.0 else None


def find_description(job, fetch=fetch_adzuna):
    """Looks the job up on Adzuna and returns the best-matching normalized
    posting, or None. `fetch` is injectable for tests."""
    terms = search_terms(job.get("title", ""))
    if len(terms) < 5:
        return None

    where = job.get("location") or "Zurich"
    if str(where).strip().lower() in ("unknown", ""):
        where = "Zurich"
    # Adzuna's `where` wants a locality, not "Zurich, Switzerland (Hybrid)".
    where = re.split(r"[,(]", str(where))[0].strip() or "Zurich"

    try:
        results = fetch(terms, where=where, max_days_old=ENRICH_MAX_DAYS_OLD)
    except Exception as e:  # network/HTTP problems must never break the run
        print(f"  [enrich] lookup failed for {job.get('title', '')[:40]}: "
              f"{type(e).__name__}: {str(e)[:90]}")
        return None

    best, best_score = None, 0.0
    for raw in results or []:
        candidate = normalize_job(raw)
        if len((candidate.get("description") or "").strip()) < MIN_DESCRIPTION_CHARS:
            continue
        score = _match_score(job, candidate)
        if score is not None and score > best_score:
            candidate = dict(candidate, match_ratio=round(score, 2))
            best, best_score = candidate, score
    return best


def needs_description(job) -> bool:
    return len((job.get("description") or "").strip()) < MIN_DESCRIPTION_CHARS


def needs_full_text(job) -> bool:
    """A description that exists but stops mid-sentence.

    Distinct from needs_description on purpose: these two failures have
    different cures. A missing description is fixed by an Adzuna lookup; a
    TRUNCATED one cannot be, because Adzuna is what truncated it -- every one
    of its descriptions is exactly 500 characters. Only the employer's own
    board has the rest."""
    return is_truncated_description(job.get("description"))


def insufficient_text(job) -> bool:
    """Absent, short or truncated: the states that cap below REVIEW and
    therefore trigger mandatory resolution before scoring."""
    return needs_description(job) or needs_full_text(job)


def _provenance(status, reason="", attempts=None):
    return {"status": status, "provider": "", "source_host": "",
            "source_url": "", "matched_title": "", "ratio": None,
            "company_match": None, "location_match": None, "chars": 0,
            "sha256": "", "attempts": attempts or [],
            "failure_reason": reason}


def ensure_resolution(job, force=False, adzuna_fetch=None, adzuna_state=None,
                      chain=None, allow_env_disable=True):
    """Mandatory deterministic resolution for insufficient text.

    Runs the official-URL / ATS / Adzuna / official-careers chain
    (posting_resolver.resolve_job) and records provenance on the job either
    way. A resolved full text replaces the teaser; an Adzuna teaser may
    repair an absent description but stays unresolved and capped; a failure
    keeps the original text and records every attempt and reason, so the
    69/SKIP cap is always explainable from the record and the digest.

    Idempotent: a job that already carries a resolution outcome is not
    re-chased unless force=True (the decision agent's closed
    fetch_full_posting_text tool is the one retry path)."""
    if not insufficient_text(job):
        if not job.get("posting_resolution"):
            job["posting_resolution"] = _provenance("not_needed")
        return job["posting_resolution"]
    existing = job.get("posting_resolution") or {}
    if existing.get("status") in ("resolved", "unresolved", "not_attempted") \
            and not force:
        return existing
    if allow_env_disable and \
            os.environ.get("RESOLVE_BEFORE_SCORING", "1").strip() == "0":
        job["posting_resolution"] = _provenance(
            "not_attempted", "resolution_disabled_by_env")
        return job["posting_resolution"]

    def adzuna_lookup(candidate_job):
        if adzuna_fetch is None:
            return None
        if adzuna_state is not None:
            if adzuna_state.get("remaining", 0) <= 0:
                return {"budget_exhausted": True}
            adzuna_state["remaining"] -= 1
        return find_description(candidate_job, fetch=adzuna_fetch)

    lookup = adzuna_lookup if adzuna_fetch is not None else None
    run_chain = chain or resolve_job
    try:
        result = run_chain(job, adzuna_lookup=lookup)
    except Exception as exc:  # resolution must never break scoring
        job["posting_resolution"] = _provenance(
            "unresolved", f"resolver_error:{type(exc).__name__}")
        return job["posting_resolution"]

    provenance = provenance_of(result)
    if result.get("status") == "resolved" and result.get("text"):
        job["description"] = result["text"]
        job["description_source"] = result["provider"]
        if result.get("source_url"):
            job["description_url"] = result["source_url"]
        # Fetched text is untrusted data. Signals are recorded here and the
        # evaluators fence the text and cap a flagged posting at REVIEW.
        provenance["injection_signals"] = detect_injection(result["text"])
    else:
        teaser = result.get("teaser_candidate") or {}
        teaser_text = str(teaser.get("description") or "").strip()
        if teaser_text and len(teaser_text) > len(str(job.get("description") or "").strip()):
            job["description"] = teaser_text
            job["description_source"] = "adzuna_enrichment"
            job["enriched_from_url"] = teaser.get("url", "")
            provenance["teaser_attached"] = True
            provenance["teaser_chars"] = len(teaser_text)
            for field in ("company", "location"):
                if str(job.get(field, "Unknown")).strip() in ("Unknown", "", "None") \
                        and teaser.get(field):
                    job[field] = teaser[field]
    job["posting_resolution"] = provenance
    return provenance


def resolve_full_texts(jobs, budget=None, resolver=None, adzuna_fetch=None):
    """Mandatory resolution stage for every insufficient posting.

    Returns (replaced, attempted). Jobs past the budget are not silently
    skipped: each records status not_attempted with reason
    resolve_budget_exhausted, so its 69/SKIP cap names the budget as the
    cause. `resolver` is the legacy injected (company, title) callable kept
    for tests; production runs the full chain."""
    budget = RESOLVE_MAX_JOBS if budget is None else budget
    attempted = replaced = 0
    adzuna_state = {"remaining": ENRICH_MAX_LOOKUPS}
    for job in jobs:
        if not insufficient_text(job):
            continue
        company, title = job.get("company", ""), job.get("title", "")
        if resolver is not None and (not company or not title
                                     or company.strip().lower() in _NOT_EMPLOYERS):
            job["posting_resolution"] = _provenance(
                "not_attempted", "aggregator_company_name_no_official_route")
            continue
        if attempted >= budget:
            job["posting_resolution"] = _provenance(
                "not_attempted", "resolve_budget_exhausted")
            continue
        attempted += 1
        if resolver is not None:
            try:
                hit = resolver(company, title)
            except Exception as e:
                print(f"  [resolver] {company}: {type(e).__name__}: {str(e)[:80]}")
                job["posting_resolution"] = _provenance(
                    "unresolved", f"resolver_error:{type(e).__name__}")
                continue
            if not hit:
                job["posting_resolution"] = _provenance(
                    "unresolved", "no_matching_board")
                continue
            job["description"] = hit["text"]
            job["description_source"] = hit["provider"]
            job["posting_resolution"] = {
                **_provenance("resolved"),
                "provider": hit["provider"],
                "matched_title": hit.get("matched_title", ""),
                "ratio": hit.get("ratio"), "chars": len(hit["text"])}
            replaced += 1
            continue
        provenance = ensure_resolution(
            job, force=True, adzuna_fetch=adzuna_fetch,
            adzuna_state=adzuna_state, allow_env_disable=False)
        if provenance.get("status") == "resolved":
            replaced += 1
            print(f"  [resolver] {title[:40]} @ {company[:24]} -> "
                  f"{provenance['provider']}, {provenance['chars']} chars "
                  f"from {provenance['source_host']}")
        else:
            print(f"  [resolver] {title[:40]} @ {company[:24]} -> unresolved "
                  f"({provenance.get('failure_reason', '')[:90]}); capped "
                  f"below REVIEW")
    return replaced, attempted


# Adzuna puts the SOURCE BOARD in the company field for aggregated listings,
# so "Job-Room" is not an employer and no ATS board will ever match it.
# Skipping them keeps the budget for postings that can actually resolve.
_NOT_EMPLOYERS = {"job-room", "jobroom", "indeed", "linkedin", "glassdoor",
                  "jobs.ch", "jobscout24", "adzuna"}


def enrich_jobs(jobs, fetch=fetch_adzuna, budget=None):
    """Attaches real descriptions in place. Returns (enriched, attempted)."""
    budget = ENRICH_MAX_LOOKUPS if budget is None else budget
    enriched = attempted = 0

    for job in jobs:
        if attempted >= budget or not needs_description(job):
            continue
        attempted += 1
        match = find_description(job, fetch=fetch)
        if not match:
            continue

        job["description"] = match["description"]
        # Provenance: the score for this job was based on a posting matched
        # from another source, not on the text of the original alert.
        job["description_source"] = "adzuna_enrichment"
        job["enriched_from_url"] = match.get("url", "")
        for field in ("company", "location", "url"):
            if str(job.get(field, "Unknown")).strip() in ("Unknown", "", "None"):
                if match.get(field):
                    job[field] = match[field]
        enriched += 1
        print(f"  [enrich] {job['title'][:45]:45} <- {match['company'][:28]} "
              f"({len(match['description'])} chars)")

    return enriched, attempted


def main():
    jobs = load_json(JOBS_FILE, default=None)
    if not isinstance(jobs, list) or not jobs:
        print("Description enricher: no jobs to enrich.")
        return

    insufficient = [j for j in jobs if insufficient_text(j)]
    print(f"Description enricher: {len(insufficient)}/{len(jobs)} postings have "
          f"insufficient text (absent, short or truncated; requirements not "
          f"visible). Resolution is mandatory before scoring: official URL, "
          f"employer ATS boards, Adzuna, official careers pages. LinkedIn "
          f"links are identity only and are never fetched.")
    if not insufficient:
        return
    adzuna_fetch = fetch_adzuna if (os.environ.get("ADZUNA_APP_ID")
                                    and os.environ.get("ADZUNA_APP_KEY")) else None
    if adzuna_fetch is None:
        print("  Adzuna credentials not configured -- that route records "
              "adzuna_not_configured; official routes still run.")
    try:
        replaced, attempted = resolve_full_texts(jobs, adzuna_fetch=adzuna_fetch)
    except Exception as e:
        # Resolution is mandatory, but a crash here must leave the run
        # exactly as safe as the cap: jobs keep their text, stay capped
        # below REVIEW, and the failure is printed, never hidden.
        print(f"  Resolution aborted ({type(e).__name__}: {str(e)[:120]}) -- "
              f"jobs left unchanged and capped below REVIEW.")
        return
    not_attempted = sum(
        1 for j in insufficient
        if (j.get("posting_resolution") or {}).get("status") == "not_attempted")
    print(f"  Recovered the full posting for {replaced}/{attempted} attempted; "
          f"{attempted - replaced} unresolved with attempts recorded; "
          f"{not_attempted} not attempted (budget or identity), reason "
          f"recorded on each job. Unresolved jobs stay capped at 69/SKIP.")
    # Always save: provenance is part of the record the evaluator and the
    # digest read, even when no text was recovered.
    save_json(JOBS_FILE, jobs)


if __name__ == "__main__":
    main()
