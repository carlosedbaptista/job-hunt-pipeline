"""
claim_verifier.py -- an agent that checks a draft against the fact base.

The CV summary and cover letter are written by a model, and a model told
"invent nothing" still invents: a level upgraded from B1 to C1, a rounded
number, a mechanism that never existed. The candidate has to defend every
sentence in an interview, so every draft is checked before it reaches him.

How it works (a tool-calling loop on src/agent_runtime.run_agent):
  1. the model splits the draft into atomic claims about the candidate;
  2. for each claim it calls search_facts (BM25 over agents/fact_base.py);
  3. it calls mark_claim(claim, supported, fact_ids) once per claim;
  4. it calls finish.

The model judges; deterministic rails keep it honest:
  * "supported" must cite a fact id that EXISTS and that search_facts
    actually returned in this run -- no citing from thin air;
  * every number in a supported claim must appear in the cited facts
    ("about 3 hours" -> "2 hours" is caught even if the model waves it by);
  * after the run, any number in the draft that no supported claim covers
    is flagged too, so a claim the model skipped cannot slip through.

What it never does: rewrite, correct or delete. An unsupported claim is
marked "to_confirm" with the reason, and the candidate decides. Nothing here
sends anything; the result is a review attached to a draft.

The decision log (every search and every verdict, with the rail that fired)
is returned with the result so a review can be audited afterwards.
"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from agent_runtime import Tool, run_agent  # noqa: E402
from fact_base import numbers_in  # noqa: E402
from history_rag import tokenize  # noqa: E402

SUPPORTED = "supported"
TO_CONFIRM = "to_confirm"

# Iterations, not tool calls: one iteration may carry many parallel calls.
# Typical run: search all -> mark all -> finish -> final answer = 4.
MAX_ITERATIONS = 10
SEARCH_K = 5

SYSTEM = (
    "You check a draft written about a job candidate against his VERIFIED "
    "FACT BASE. You never rewrite, correct or improve anything.\n\n"
    "1. Split the draft into atomic factual claims ABOUT THE CANDIDATE: "
    "employers, job titles, seniority, dates and durations, numbers and "
    "metrics, technologies he used, degrees and institutions, certifications, "
    "languages and their levels, projects and what they did. Skip opinions, "
    "motivation, wishes, requests, and anything about the employer or the "
    "role being applied to.\n"
    "2. For each claim call search_facts with keywords from it. Search again "
    "with other words if the first search misses.\n"
    "3. Call mark_claim once per claim. supported=true ONLY when retrieved "
    "facts state the same thing: names, numbers, levels and titles identical. "
    "A claim STRONGER than its fact is NOT supported: a higher language level, "
    "a more senior title, 'led' for 'worked on', a dropped hedge ('about', "
    "'~'), a rounded or changed number, a technology the fact does not name, "
    "a higher degree. When unsure, supported=false.\n"
    "4. Call finish once every claim is marked, then reply with the word done.\n"
    "Call tools in parallel when you can.")


def _clean(text):
    return " ".join(str(text or "").split())


def _sentences(text):
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", str(text or "")) if s.strip()]


def verify_draft(client, draft, fact_base, job_text="", max_iterations=MAX_ITERATIONS):
    """Checks a draft. Returns
    {'status': 'checked'|'incomplete',
     'claims': [{'claim','verdict','fact_ids','reason','rail'}],
     'to_confirm': [...the claims with verdict to_confirm],
     'log': [decision log entries], 'iterations', 'stopped_reason',
     'error', 'usage'}

    'incomplete' means the agent did not finish (API error, step cap): the
    draft is then UNVERIFIED, never "all fine". job_text is the posting; its
    numbers ("a 200-person team") are not claims about the candidate."""
    claims = []
    log = []
    retrieved = set()
    state = {"finished": False}

    def search_facts(query):
        hits = fact_base.search(_clean(query), k=SEARCH_K)
        out = [{"id": f["id"], "text": f["text"], "score": round(s, 2)} for s, f in hits]
        retrieved.update(h["id"] for h in out)
        log.append({"step": "search", "query": _clean(query),
                    "hits": [h["id"] for h in out]})
        return {"facts": out} if out else {"facts": [], "note": "no fact matches these words"}

    def mark_claim(claim, supported, fact_ids=None, reason=""):
        claim = _clean(claim)
        if not claim:
            return {"error": "claim is empty"}
        ids = [str(i) for i in (fact_ids or [])]
        verdict, rail = (SUPPORTED if supported else TO_CONFIRM), None
        if supported:
            cited = [i for i in ids if fact_base.get(i) and i in retrieved]
            if not cited:
                verdict, rail = TO_CONFIRM, "cites no fact that search_facts returned"
            else:
                missing = numbers_in(claim) - numbers_in(
                    " ".join(fact_base.get(i)["text"] for i in cited))
                if missing:
                    verdict, rail = TO_CONFIRM, (
                        f"number(s) {', '.join(sorted(missing))} not in the cited facts")
            ids = cited or ids
        entry = {"claim": claim, "verdict": verdict, "fact_ids": ids,
                 "reason": _clean(reason), "rail": rail}
        claims.append(entry)
        log.append({"step": "mark", **entry})
        return {"recorded": True, "verdict": verdict, "rail": rail}

    def finish():
        state["finished"] = True
        log.append({"step": "finish", "claims": len(claims)})
        return {"ok": True, "claims_marked": len(claims)}

    tools = [
        Tool("search_facts",
             "BM25 keyword search over the candidate's verified facts. Returns "
             "up to 5 facts with their ids. Use the distinctive words of a claim.",
             {"type": "object", "properties": {"query": {"type": "string"}},
              "required": ["query"]},
             search_facts),
        Tool("mark_claim",
             "Records the verdict for ONE claim. supported=true needs fact_ids "
             "of retrieved facts that state it; otherwise supported=false and "
             "say in reason what is missing. Never propose a correction.",
             {"type": "object",
              "properties": {
                  "claim": {"type": "string"},
                  "supported": {"type": "boolean"},
                  "fact_ids": {"type": "array", "items": {"type": "string"}},
                  "reason": {"type": "string"}},
              "required": ["claim", "supported"]},
             mark_claim),
        Tool("finish",
             "TERMINAL: call once, after every claim in the draft is marked.",
             {"type": "object", "properties": {}},
             finish),
    ]

    run = run_agent(client, SYSTEM, f"DRAFT:\n{draft}", tools,
                    max_iterations=max_iterations, max_tokens=1500)

    # Coverage rail: a number in no marked claim was skipped by the agent and
    # gets flagged. Numbers of supported claims were checked against their
    # facts above; numbers of to_confirm claims are already flagged once.
    covered = set(numbers_in(job_text))
    for c in claims:
        covered |= numbers_in(c["claim"])
    for sentence in _sentences(draft):
        missing = numbers_in(sentence) - covered
        if missing:
            entry = {"claim": sentence, "verdict": TO_CONFIRM, "fact_ids": [],
                     "reason": "", "rail": f"number(s) {', '.join(sorted(missing))} "
                                            "not covered by any supported claim"}
            claims.append(entry)
            log.append({"step": "coverage", **entry})
            covered |= missing

    complete = run["stopped_reason"] == "final" and state["finished"]
    return {"status": "checked" if complete else "incomplete",
            "claims": claims,
            "to_confirm": [c for c in claims if c["verdict"] == TO_CONFIRM],
            "log": log,
            "iterations": run["iterations"],
            "stopped_reason": run["stopped_reason"],
            "error": run.get("error"),
            "usage": run["usage"]}


# --- Lexical baseline ------------------------------------------------------
# No model at all: a claim is supported when one fact covers most of its
# content words and all of its numbers. It exists to MEASURE the agent
# against something (claim_eval.py), and to run in CI without a key.

_FILLER = {"i", "my", "me", "am", "have", "has", "had", "be", "been", "being",
           "it", "this", "that", "there", "which", "who", "also", "will",
           "would", "can", "could", "today", "now", "daily"}
LEXICAL_COVERAGE = 0.75


def lexical_verify(claim, fact_base, coverage=LEXICAL_COVERAGE):
    """(verdict, fact_id|None) for one claim, deterministically."""
    words = {w for w in tokenize(claim) if w not in _FILLER and not w.isdigit()}
    best = (0.0, None)
    for _, fact in fact_base.search(claim, k=SEARCH_K):
        if numbers_in(claim) - numbers_in(fact["text"]):
            continue
        fact_words = set(tokenize(fact["text"]))
        share = len(words & fact_words) / len(words) if words else 1.0
        if share > best[0]:
            best = (share, fact["id"])
    if best[1] and best[0] >= coverage:
        return SUPPORTED, best[1]
    return TO_CONFIRM, best[1]
