"""
decision_agent.py -- the evaluation stage as a tool-using agent.

Drop-in replacement for job_evaluator.py with the SAME I/O contract: reads
digests/new_jobs_latest.json, writes digests/job_evaluations_latest.json,
appends data/history/, records APPLY-tier jobs in the tracker, exits 1 when
every evaluation failed or the profile is the generic fallback.

Mode is chosen at run time (EVALUATION_MODE, read dynamically like
utils.max_evaluations_per_run):

  rules (default) -> delegates to job_evaluator.main(), completely unchanged;
  agent           -> each job is decided by an LLM agent that INVESTIGATES
                     through tools wrapping the existing deterministic code
                     (posting text, language check, profile, outcome
                     calibration, past evaluations) and must finalize by
                     calling record_decision. The evaluation record is then
                     built in CODE from the tool payload, behind the same
                     rails the deterministic evaluator applies: score
                     sanitizing, spurious-blocker filtering, the hard-
                     language defence in depth, and effective_decision()
                     (blocker SKIP lock, low-confidence APPLY->REVIEW cap).
                     The model proposes; the code disposes.
"""
import json
import os
import re
import sys
import time
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import pricing
from agent_runtime import Tool, run_agent
from injection_guard import detect_injection, wrap_untrusted
from evaluation_explanation import ExplanationError, validate_explanation
from kimi_client import KimiClient
from utils import (MIN_DESCRIPTION_CHARS, THRESHOLD_APPLY, THRESHOLD_REVIEW,
                   effective_decision, is_spurious_blocker,
                   is_truncated_description, max_evaluations_per_run)

import job_evaluator as je

# Measured 2026-08-25 on the first agent-mode run: a thorough investigation
# calls all informational tools in a row, so a cap of 5 starves the
# mandatory record_decision (three capped evaluations, identical traces).
# 9 = full investigation (now including fetch_full_posting_text) +
# terminal call + one retry, still bounded.
DEFAULT_AGENT_MAX_ITERATIONS = 9


def evaluation_mode():
    """'rules' (default) or 'agent'. Read dynamically -- never a module-level
    constant -- so tests and CI can switch via env without re-importing. An
    invalid or blank value warns and falls back to 'rules': a typo in a
    workflow input must never silently change how jobs are scored."""
    raw = os.environ.get("EVALUATION_MODE")
    if raw is None:
        return "rules"
    value = raw.strip().lower()
    if value in ("rules", "agent"):
        return value
    print(f"WARNING: EVALUATION_MODE={raw!r} is not 'rules' or 'agent' -- "
          "falling back to 'rules'.")
    return "rules"


def agent_max_iterations():
    """Tool-loop budget per job. Same dynamic pattern (and failure
    philosophy) as max_evaluations_per_run: blank or invalid falls back to
    the default instead of aborting the run."""
    raw = (os.environ.get("AGENT_MAX_ITERATIONS") or "").strip()
    try:
        value = int(raw)
    except ValueError:
        if raw:
            print(f"  AGENT_MAX_ITERATIONS={raw!r} is not a number -- "
                  f"using {DEFAULT_AGENT_MAX_ITERATIONS}.")
        return DEFAULT_AGENT_MAX_ITERATIONS
    return value if value > 0 else DEFAULT_AGENT_MAX_ITERATIONS


# Same scoring philosophy as job_evaluator.SYSTEM_PROMPT -- same thresholds,
# same language tiers derived from the candidate's own level, same auto-SKIP
# rules, same role-shape calibration anchor -- so agent scores stay
# calibrated with the committed history the outcome-calibration loop refers
# to. What changes is the contract: not one JSON answer, but an
# investigation that MUST end in a record_decision tool call.
AGENT_SYSTEM_PROMPT = (
    "You are the decision-maker of this job-hunt pipeline: for each posting you "
    "make the APPLY / REVIEW / SKIP call -- the call the candidate would make "
    "for himself. You do not judge from the title: you INVESTIGATE with the "
    "tools. Call get_posting_text to read the posting (it also reports the true "
    "length and whether the text is a cut-off teaser); if it reports "
    "truncated=true or very few characters, call fetch_full_posting_text, the "
    "closed remedy tool that re-runs the deterministic official-route chain "
    "for THIS posting record only (it takes no URL and no arguments), then "
    "read the posting again. Call check_language_requirement "
    "for the deterministic language verdict over the FULL text, "
    "get_candidate_profile for who the candidate is, get_outcome_calibration "
    "for what happened to past recommendations, and search_past_evaluations "
    "for how similar jobs scored before. Use ONLY facts the tools return -- "
    "never invent posting content, requirements, or outcome history. "
    "You MUST finalize by calling record_decision with your score (0-100), "
    "decision, rationale, concerns, hard_blockers, language_requirement and a "
    "structured explanation: summary, per-requirement verdicts "
    "(met/partial/missing/unknown) each with posting evidence and, for "
    "met/partial, candidate evidence from the profile tools, plus risks and "
    "the application angle (for SKIP, what would have to change). An "
    "explanation that fails validation caps the job at REVIEW: an "
    "unauditable recommendation never reaches APPLY. "
    "Ending the conversation without record_decision is a failed evaluation: "
    "the pipeline records an ERROR, never a guess.\n"
    f"Scoring rules: >={THRESHOLD_APPLY} APPLY, {THRESHOLD_REVIEW}-{THRESHOLD_APPLY - 1} "
    f"REVIEW, <{THRESHOLD_REVIEW} SKIP. Auto-SKIP: not Zurich/Zug (a fully-remote "
    "role based in Switzerland counts as Zurich-area -- do NOT skip it for "
    "location), not English, and pure SWE with NO AI/LLM/ML/data/automation "
    "component. That last one is narrow on purpose: a role that BUILDS, "
    "INTEGRATES or OPERATES AI systems is ON target even when its title reads "
    "Software Engineer, Backend Engineer, Full-Stack Engineer, Product "
    "Engineer, Forward Deployed Engineer or Internal Tools Engineer. Skip only "
    "the role with no AI, ML, LLM, data or automation content at all. "
    "Also always auto-SKIP -- score below the "
    "SKIP threshold AND an entry in hard_blockers, no exception, regardless of "
    "how strong the rest of the match is -- when the role explicitly REQUIRES "
    "fluent/native German (or any language beyond English) for the candidate to "
    f"do the job: his German is {je._LEVEL_LABEL} and improving, so a native/"
    "C1-fluent requirement is a hard eligibility blocker he cannot currently "
    "meet, not a 'domain gap' to wave off. This is deliberate: an otherwise-"
    "perfect job he is disqualified from is worse than useless to surface, it's "
    "noise. Distinguish that HARD requirement ('fluent German required', "
    "'German native speaker', 'verhandlungssicheres Deutsch', 'C1/C2 German') "
    "from a SOFT one ('German is a plus', 'German helpful but not required', a "
    f"level at or below his own {je._LEVEL_LABEL}, or the role states English "
    "as the working language) -- a soft requirement is a minor signal like any "
    "other soft criterion, stays out of hard_blockers, and should NOT trigger "
    "this auto-SKIP. The INTERMEDIATE zone ('working/professional proficiency "
    f"in German', or a required level in the {je._INTERMEDIATE_LABEL} band) is "
    f"also NOT a blocker: it is above his {je._LEVEL_LABEL} but below fluent, "
    "and it is exactly what he is studying towards -- set "
    "language_requirement='intermediate', report it as a prominent concern, "
    "and score normally; the pipeline caps such jobs at REVIEW so he judges "
    "case by case. "
    "Weighting: the candidate is a deliberate career changer, open to "
    "unfamiliar business domains (finance, healthcare, retail, etc.) -- do NOT "
    "penalize lack of domain experience if the technical/functional role "
    "itself matches. Technical fit and logistics (location, permit, "
    "availability) drive the score; culture fit and domain unfamiliarity are "
    "minor, non-decisive signals. Perspective: score as the candidate would "
    "score it for himself -- how excited he'd be, how much he'd grow -- not as "
    "an HR recruiter filtering out risk. Role SHAPE -- ownership, building vs. "
    "maintaining, hands-on AI/automation work -- matters more than a perfect "
    "skills or domain checklist match.\n"
    "Seniority is a hard eligibility signal, not a soft gap: a Staff, "
    "Principal, Lead, Head, Distinguished or Fellow title, or a body "
    "requirement for staff-level/principal-level experience, deep "
    "experience with large-scale ownership, is a central level above the "
    "candidate. It belongs in hard_blockers with a score below the SKIP "
    "threshold and the seniority requirement marked 'missing' with "
    "posting evidence in the structured explanation, no matter how well "
    "the stack matches. A Senior title caps at REVIEW. Never return "
    "REVIEW for a Staff-or-above role because the technology fits: that "
    "exact miss scored a Staff role 72/REVIEW in production. "
    "Known failure modes, each seen in production: never inflate confidence on "
    "thin text -- if get_posting_text reports truncated=true (or very few "
    "characters), the requirements section was never seen, so keep the score "
    "conservative and say in concerns that the requirements were not visible; "
    "the pipeline caps such jobs below REVIEW. A hard language requirement is "
    "disqualifying: it belongs in hard_blockers with a score below the SKIP "
    "threshold, no matter how perfect the rest of the match. And a 'blocker' "
    "that says there is NO blocker ('None -- English is the working language') "
    "is not one: hard_blockers stays empty."
)


def _agent_system() -> str:
    """Profile + decision rules + live outcome evidence. Built per job (not at
    import) so a run always scores against the freshest calibration, and so
    tests can point the tracker DB elsewhere."""
    return je.PROFILE + "\n" + AGENT_SYSTEM_PROMPT + "\n" + je.load_outcome_calibration()


def _build_tools(job, holder):
    """The agent's toolbox for ONE posting. Every tool wraps existing
    deterministic code -- the model investigates, it never computes. The
    record_decision payload lands in `holder`, per job, so the record is
    built in code afterwards (never from the model's freeform JSON)."""
    state = {"desc": job.get("description") or ""}

    def get_posting_text():
        desc_full = state["desc"]
        return {
            # Same head+tail window the deterministic scorer reads.
            "text": wrap_untrusted(je._excerpt(desc_full)),
            "chars": len(desc_full),
            "truncated": is_truncated_description(desc_full),
            "resolution": job.get("posting_resolution") or {},
        }

    def fetch_full_posting_text():
        """Closed remedy tool: no arguments, no model-supplied URL, ever.

        Re-runs the deterministic chain (official URL, ATS boards, Adzuna,
        official careers) for this posting record's own identity only.
        LinkedIn links are identity and are never fetched. The result
        updates the job record, so later tools and the code-side caps read
        the recovered text, and the attempt joins the provenance."""
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from description_enricher import ensure_resolution
        provenance = ensure_resolution(job, force=True)
        state["desc"] = job.get("description") or ""
        holder["resolution"] = provenance
        return {"status": provenance.get("status"),
                "provider": provenance.get("provider", ""),
                "source_host": provenance.get("source_host", ""),
                "chars": len(state["desc"]),
                "truncated": is_truncated_description(state["desc"]),
                "failure_reason": provenance.get("failure_reason", ""),
                "attempts": provenance.get("attempts", [])}

    def check_language_requirement():
        desc_full = state["desc"]
        evidence = []
        for line in desc_full.splitlines():
            if je._HARD_LANGUAGE_RE.search(line) or je._INTERMEDIATE_LANGUAGE_RE.search(line):
                evidence.append(re.sub(r"\s+", " ", line).strip())
            if len(evidence) >= 5:
                break
        tier = je.detect_language_requirement_tier(desc_full)
        if tier is None:
            # The deterministic detector deliberately ignores soft mentions
            # ('German is a plus'); report them as 'soft' so the agent knows
            # languages came up at all.
            tier = "soft" if re.search(je._LANG_NAME_RE, desc_full, re.IGNORECASE) else "none"
        return {"tier": tier,
                "evidence": evidence,
                "candidate_level": je.GERMAN_LEVEL or "unknown"}

    def get_candidate_profile():
        p = je.PROFILE_DATA
        return {"role": p.get("role", ""),
                "target_role": p.get("target_role", ""),
                "summary": p.get("summary", ""),
                "skills": p.get("skills", {}),
                "language_levels": p.get("language_levels", {}),
                "languages": p.get("languages", "")}

    def get_outcome_calibration():
        import tracker_updater
        return tracker_updater.get_outcome_summary()

    def search_past_evaluations(query):
        """BM25 RAG over past evaluations, with weak-evidence refusal.

        This is the same retriever as agents/history_rag.py, exposed as a
        decision-agent tool. Below the evidence floor it returns a refusal
        instead of weak matches the model could over-read. Pure lookup, no
        LLM call and no network.
        """
        q = str(query or "").strip()
        if not q:
            return {"refused": True, "reason": "empty query", "results": []}
        try:
            import history_rag
            hits = history_rag.retrieve(q, k=5, history_dir=je.HISTORY_DIR)
        except Exception as exc:
            return {"refused": True,
                    "reason": f"history unavailable: {type(exc).__name__}",
                    "results": []}
        if not hits or hits[0][0] < history_rag.MIN_RETRIEVAL_SCORE:
            return {"refused": True,
                    "reason": "insufficient evidence in past evaluations",
                    "results": []}
        return {"refused": False, "results": [
            {"company": doc["meta"].get("company", ""),
             "title": doc["meta"].get("title", ""),
             "score": doc["meta"].get("score"),
             "decision": doc["meta"].get("decision"),
             "retrieval_score": round(score, 2)}
            for score, doc in hits]}

    def record_decision(score, decision, rationale, concerns=None,
                        hard_blockers=None, language_requirement="none",
                        explanation=None):
        holder["payload"] = {"score": score, "decision": decision,
                             "rationale": rationale,
                             "concerns": concerns or [],
                             "hard_blockers": hard_blockers or [],
                             "language_requirement": language_requirement,
                             "explanation": explanation}
        return {"ok": True}

    no_args = {"type": "object", "properties": {}}
    return [
        Tool("get_posting_text",
             "The posting text (the same head+tail excerpt window the pipeline "
             "scores from), its TRUE character count, and whether the source "
             "truncated it mid-sentence. Call this first.",
             no_args, get_posting_text),
        Tool("fetch_full_posting_text",
             "Remedy for truncated or missing posting text: re-runs the "
             "deterministic official-route resolution chain for THIS posting "
             "record only. Takes no arguments and no URL; the model can "
             "never point it at a page. Call it when get_posting_text "
             "reports truncated=true, then read the posting again.",
             no_args, fetch_full_posting_text),
        Tool("check_language_requirement",
             "Deterministic scan of the FULL posting text for language "
             "requirements beyond English: tier none|soft|intermediate|hard "
             "with the matched lines as evidence, plus the candidate's own "
             "level. A 'hard' tier is disqualifying -- it belongs in "
             "hard_blockers.",
             no_args, check_language_requirement),
        Tool("get_candidate_profile",
             "Who the candidate is: current role, target role, summary, "
             "skills, and language levels.",
             no_args, get_candidate_profile),
        Tool("get_outcome_calibration",
             "Real outcomes of past recommendations (applications sent, "
             "responses, interviews by score band). Calibrate: if high scores "
             "keep earning silence, be stricter.",
             no_args, get_outcome_calibration),
        Tool("search_past_evaluations",
             "How similar jobs scored before: BM25 RAG over past "
             "evaluations. Returns a refusal when evidence is weak instead "
             "of weak matches.",
             {"type": "object",
              "properties": {"query": {"type": "string"}},
              "required": ["query"]},
             search_past_evaluations),
        Tool("record_decision",
             "TERMINAL: records your final decision. You MUST call this "
             "exactly once, when the investigation is done -- a run without "
             "it is an evaluation ERROR. score is 0-100; decision is "
             "APPLY|REVIEW|SKIP; hard_blockers lists ONLY true hard "
             "eligibility blockers (empty when none).",
             {"type": "object",
              "properties": {
                  "score": {"type": "integer", "minimum": 0, "maximum": 100},
                  "decision": {"type": "string", "enum": ["APPLY", "REVIEW", "SKIP"]},
                  "rationale": {"type": "string"},
                  "concerns": {"type": "array", "items": {"type": "string"}},
                  "hard_blockers": {"type": "array", "items": {"type": "string"}},
                  "language_requirement": {"type": "string",
                                           "enum": ["none", "soft", "intermediate", "hard"]},
                  "explanation": {
                      "type": "object",
                      "properties": {
                          "summary": {"type": "string"},
                          "requirements": {
                              "type": "array", "minItems": 1, "maxItems": 12,
                              "items": {
                                  "type": "object",
                                  "properties": {
                                      "requirement": {"type": "string"},
                                      "verdict": {"type": "string",
                                                  "enum": ["met", "partial",
                                                           "missing",
                                                           "unknown"]},
                                      "posting_evidence": {"type": "string"},
                                      "candidate_evidence": {"type": "string"}},
                                  "required": ["requirement", "verdict",
                                               "posting_evidence"]}},
                          "risks": {"type": "array",
                                    "items": {"type": "string"},
                                    "maxItems": 5},
                          "angle": {"type": "string"}},
                      "required": ["summary", "requirements", "risks",
                                   "angle"]}},
              "required": ["score", "decision", "rationale", "explanation"]},
             record_decision),
    ]


def _agent_error_record(job, err_msg, trace=None, retry_next_run=False):
    """An agent failure is an ERROR like any other: no invented score, the
    reason in the record, the trace kept for diagnosis."""
    rec = je._error_record(job, err_msg, retry_next_run=retry_next_run)
    rec["agent_rationale"] = None
    rec["agent_decision"] = None
    rec["agent_trace"] = trace or []
    return rec


def _finalize_nudge(client, result, tools, holder, trace):
    """One reserved call when the investigation starved the terminal call.

    The informational tools can fill the whole iteration cap before
    record_decision gets a turn -- measured 2026-08-25 on the first agent
    run: three capped evaluations, every trace the same five calls in the
    same order. Rather than erroring a job the agent already understood,
    append an explicit order to finalize and give it exactly one more call.
    Any other tool call in the answer is logged in the trace and ignored:
    the budget is spent either way."""
    schemas = [{"type": "function",
                "function": {"name": t.name, "description": t.description,
                             "parameters": t.parameters}}
               for t in tools]
    nudge = {"role": "user", "content": (
        "Investigation budget exhausted. Call record_decision NOW with your "
        "best judgement from the evidence already gathered. Do NOT call any "
        "other tool.")}
    try:
        resp = client.chat_completion((result.get("messages") or []) + [nudge],
                                      max_tokens=1000, tools=schemas or None,
                                      tool_choice="auto" if schemas else None)
    except Exception:
        return None
    for call in resp.get("tool_calls") or []:
        function = call.get("function") or {}
        name = function.get("name", "")
        raw = function.get("arguments") or ""
        try:
            arguments = json.loads(raw) if raw.strip() else {}
        except ValueError:
            arguments = {}
        trace.append({"name": name, "arguments": arguments})
        if name == "record_decision":
            try:
                tools_by_name = {t.name: t for t in tools}
                tools_by_name[name].function(**arguments)
            except Exception:
                return None
            return holder.get("payload")
    return None


def evaluate_job(job):
    """Agent-mode twin of job_evaluator.evaluate_job: same record shape (plus
    agent_rationale / agent_decision / agent_trace), the decision reached by
    a tool-using agent instead of a single JSON call."""
    je.ensure_full_text_before_scoring(job)
    title = job.get("title", "Unknown")
    company = job.get("company", "Unknown")
    location = job.get("location", "Unknown")
    desc_full = job.get("description", "") or ""

    # Same honesty rule as the deterministic evaluator: below
    # MIN_DESCRIPTION_CHARS there is no number at all -- and no API call.
    if len(desc_full.strip()) < MIN_DESCRIPTION_CHARS:
        print(f"NOT EVALUATED -> no posting text ({len(desc_full.strip())} chars); "
              f"no score invented, no API call spent")
        return je._no_text_record(job, len(desc_full.strip()))

    holder = {}
    tools = _build_tools(job, holder)
    # Today's date grounds timeline reasoning (notice period vs start date),
    # same as the deterministic prompt.
    user = (f"Today's date: {datetime.now(timezone.utc).date().isoformat()}\n"
            f"Job: {title} at {company}\nLocation: {location}\n"
            f"URL: {job.get('url', '')}\n"
            "Investigate this posting with your tools, then finalize by "
            "calling record_decision.")

    try:
        client = KimiClient()
        result = run_agent(client, _agent_system(), user, tools,
                           max_iterations=agent_max_iterations(), max_tokens=2000)
    except Exception as e:
        err_msg = f"{type(e).__name__}: {e}"
        print(f"AGENT ERROR -> decision ERROR (no fake score) | {err_msg[:200]}")
        je.log_error(f"{title} @ {company}: {err_msg}")
        return _agent_error_record(job, f"API error: {err_msg}",
                                   retry_next_run=je.is_retryable_api_failure(err_msg))

    trace = result.get("tool_calls_made", [])
    payload = holder.get("payload")
    if payload is None and result.get("stopped_reason") == "iteration_cap":
        payload = _finalize_nudge(client, result, tools, holder, trace)
    if payload is None:
        reason = result.get("stopped_reason")
        api_failure = reason == "error"
        if api_failure:
            # Keep the provider's reason: "failed at the API level" alone is
            # all ten weeks of 429s ever said about themselves.
            detail = result.get("error") or "unknown error"
            msg = f"Agent run failed at the API level: {detail}"
        elif reason == "iteration_cap":
            msg = (f"Agent never called record_decision "
                   f"({agent_max_iterations()}-iteration cap and finalization "
                   "nudge both spent)")
        else:
            msg = "Agent ended without calling record_decision"
        print(f"AGENT ERROR -> {msg}")
        je.log_error(f"{title} @ {company}: {msg}")
        return _agent_error_record(
            job, f"Evaluation error: {msg}", trace=trace,
            retry_next_run=api_failure and je.is_retryable_api_failure(msg))

    # fetch_full_posting_text may have recovered the full text mid-run;
    # every code-side rail below reads the current record text.
    desc_full = job.get("description", "") or ""
    score = je._sanitize_score(payload.get("score"))
    if score is None:
        # A missing/unparseable score is an evaluation failure, NOT a silent
        # 50/SKIP -- the same no-fake-scores rule as the deterministic path.
        msg = f"Agent returned no usable score: {payload.get('score')!r}"
        print(f"EVALUATION ERROR -> {msg}")
        je.log_error(f"{title} @ {company}: {msg}")
        return _agent_error_record(job, f"Evaluation error: {msg}", trace=trace)

    injection_signals = detect_injection(desc_full)
    if injection_signals and score >= THRESHOLD_APPLY:
        score = THRESHOLD_APPLY - 1
    # Too short to judge, OR long enough to look complete while actually
    # being a cut-off teaser -- identical definition to the evaluator.
    # Computed before the caps: insufficient evidence caps below REVIEW.
    insufficient_info = (len(desc_full.strip()) < MIN_DESCRIPTION_CHARS
                         or is_truncated_description(desc_full))
    # Title first: seniority and central-stack detectors read the title
    # line, and a description that does not repeat it must not hide the
    # role level from the caps.
    score, calibration_caps = je.apply_calibration_caps(
        score, f"{title}\n{desc_full}", insufficient_info=insufficient_info)
    # Structured explanation, validated in code: invalid or missing output
    # is recorded with its errors and caps the job at REVIEW, the same
    # fail-closed shape as the injection cap above.
    explanation = None
    explanation_errors = []
    try:
        explanation = validate_explanation(payload.get("explanation"))
    except ExplanationError as e:
        explanation_errors = e.errors
        if score >= THRESHOLD_APPLY:
            score = THRESHOLD_APPLY - 1
    agent_decision = str(payload.get("decision") or "").strip().upper()
    agent_rationale = str(payload.get("rationale") or "")

    raw_concerns = payload.get("concerns") or []
    if not isinstance(raw_concerns, list):
        raw_concerns = [raw_concerns]
    concerns = [str(c) for c in raw_concerns]
    soft_concerns = [c for c in concerns if not c.startswith("Blocker:")]

    model_blockers = payload.get("hard_blockers")
    if model_blockers is None:
        model_blockers = [c[len("Blocker:"):].strip() for c in concerns
                          if c.startswith("Blocker:")]
    if not isinstance(model_blockers, list):
        model_blockers = [model_blockers]
    real_blockers = [b for b in (str(x).strip() for x in model_blockers)
                     if b and not is_spurious_blocker(b)]

    # Defence in depth, deterministic over the FULL text: a hard language
    # requirement the agent missed (or chose to ignore) still locks the job.
    tier = je.detect_language_requirement_tier(desc_full)
    lang_evidence = je.detect_hard_language_requirement(desc_full)

    lang_req = str(payload.get("language_requirement", "") or "").strip().lower()
    if lang_req in ("none", "soft", "intermediate", "hard"):
        language_gap_intermediate = lang_req == "intermediate"
    else:
        # Field absent/invalid: deterministic fallback, same as the evaluator.
        language_gap_intermediate = tier == "intermediate"
        if language_gap_intermediate:
            soft_concerns.append(
                f"Intermediate language requirement detected (working proficiency/"
                f"{je._INTERMEDIATE_LABEL}): above his {je._LEVEL_LABEL}, below fluent")
    if lang_req == "hard" or tier == "hard":
        if not any("german" in b.lower() or "deutsch" in b.lower()
                   or "language" in b.lower() for b in real_blockers):
            real_blockers.append(
                lang_evidence or "Hard language requirement flagged by the agent")
    degree_gap = je.detect_mandatory_degree_gap(desc_full)
    if degree_gap and not any("degree" in b.lower() or "master" in b.lower()
                              or "bachelor" in b.lower()
                              for b in real_blockers):
        real_blockers.append(
            f"Mandatory degree without equivalent route: {degree_gap}")
    seniority_gap = je.detect_seniority_gap(f"{title}\n{desc_full}")
    if seniority_gap and je._SENIORITY_RANK[
            seniority_gap.replace(" of", "")] >= 4 and not any(
            "seniority" in b.lower() or seniority_gap in b.lower()
            for b in real_blockers):
        real_blockers.append(
            f"{seniority_gap} seniority above candidate level")

    soft_concerns.extend(f"Calibration cap: {c}" for c in calibration_caps)
    if explanation_errors:
        soft_concerns.append(
            "Structured explanation invalid (capped at REVIEW): "
            + "; ".join(explanation_errors[:3]))
    if injection_signals:
        soft_concerns.append(
            "Prompt injection suspected in posting text ("
            + ", ".join(injection_signals) + "): capped at REVIEW")
    red_flags = [f"Blocker: {b}" for b in real_blockers] + soft_concerns
    if insufficient_info:
        if is_truncated_description(desc_full):
            red_flags.append(
                "Low confidence: the posting text is CUT OFF (the source returns only "
                "the opening pitch). The requirements section was never seen, so any "
                "disqualifier in it is invisible -- open the original before trusting "
                "this score")
        else:
            red_flags.append("Low confidence: posting text under "
                             f"{MIN_DESCRIPTION_CHARS} chars -- score is title-based")
        summary = je.resolution_summary(job)
        if summary:
            red_flags.append(summary)
    if not red_flags and score < THRESHOLD_REVIEW:
        red_flags = ["Score below threshold"]

    key_match_points = [agent_rationale] if agent_rationale and score >= THRESHOLD_REVIEW else []

    _usage = dict(result.get("usage") or {})
    _model = _usage.get("model") or ""
    record = {
        "score": score,
        "hard_blockers": real_blockers,
        "insufficient_info": insufficient_info,
        "language_gap_intermediate": language_gap_intermediate,
        "prompt_injection_suspected": bool(injection_signals),
        "injection_signals": injection_signals,
        "calibration_caps": calibration_caps,
        "key_match_points": key_match_points,
        "red_flags": red_flags,
        "job": je._job_block(job),
        "technical_fit": agent_rationale,
        "contextual_fit": "",
        "salary_estimate": "Not disclosed",
        "culture_fit": "",
        # The agent spends one call per tool-loop iteration, which is why a
        # long posting costs several times what a short one does. Recording
        # iterations alongside the tokens is what makes that visible.
        "usage": {
            "model": _model,
            "calls": int(result.get("iterations") or 0),
            "prompt_tokens": int(_usage.get("prompt_tokens") or 0),
            "completion_tokens": int(_usage.get("completion_tokens") or 0),
            "cost_usd": pricing.cost_usd(_model,
                                         _usage.get("prompt_tokens") or 0,
                                         _usage.get("completion_tokens") or 0),
        } if _usage.get("prompt_tokens") or _usage.get("completion_tokens") else None,
        "concerns": concerns,
        "agent_rationale": agent_rationale,
        "agent_decision": agent_decision,
        "agent_trace": trace,
        "explanation": explanation,
        "explanation_errors": explanation_errors,
        "posting_resolution": job.get("posting_resolution") or {},
    }

    # Decision is ALWAYS derived locally, never trusted verbatim from the
    # agent: thresholds on the score + the hard-blocker lock (business rule,
    # no exception) + the low-confidence cap. See utils.effective_decision.
    decision = effective_decision(record)
    if agent_decision and agent_decision != decision:
        print(f"  Note: agent proposed decision={agent_decision} but local rules map to "
              f"{decision} (score={score}, blockers={len(real_blockers)}, "
              f"insufficient={insufficient_info}); using {decision}.")

    record["recommendation"] = decision
    record["decision"] = decision
    record["materials_needed"] = ["cv"] if decision == "APPLY" else []
    return record


def main():
    if evaluation_mode() == "rules":
        # The deterministic evaluator, completely unchanged.
        return je.main()
    return _agent_main()


def _agent_main():
    """Same flow as job_evaluator.main() in agent mode."""
    if je.PROFILE_IS_FALLBACK:
        # Scoring the whole run against a generic profile would silently
        # distort every score -- fail loud instead.
        print("FATAL: config/candidate_profile.json missing/invalid. "
              "Refusing to evaluate with the generic fallback profile.")
        sys.exit(1)

    os.makedirs("digests", exist_ok=True)

    def _no_jobs():
        # Same quiet-day contract as the deterministic main: "latest" must
        # mean THIS run, or the heartbeat and the doc generator disagree.
        print("No jobs to evaluate.")
        with open("digests/job_evaluations_latest.json", "w", encoding="utf-8") as fh:
            json.dump([], fh)

    try:
        with open("digests/new_jobs_latest.json", "r", encoding="utf-8") as f:
            jobs = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        _no_jobs(); return
    if not jobs:
        _no_jobs(); return

    cap = max_evaluations_per_run()
    if len(jobs) > cap:
        print(f"Cost guard: {len(jobs)} jobs found, capping at {cap} "
              f"(set MAX_EVALUATIONS_PER_RUN to change).")
        jobs = jobs[:cap]

    print(f"Loaded {len(jobs)} jobs. Agent mode, 1 by 1 with 2s delay...\n")
    evaluations = []
    for i, job in enumerate(jobs, 1):
        title = job.get("title", "Unknown")[:50]
        print(f"[{i}/{len(jobs)}] {title}...", end=" ", flush=True)
        ev = evaluate_job(job)
        evaluations.append(ev)
        mismatch = ""
        proposed = ev.get("agent_decision")
        if proposed and proposed != ev.get("decision"):
            mismatch = f" [agent proposed {proposed} -> effective {ev.get('decision')}]"
        print(f"score={ev.get('score', '?')} ({ev.get('decision', '?')}) "
              f"mode=agent{mismatch}")
        if i < len(jobs):
            time.sleep(2)

    scored = [e for e in evaluations if e.get("score") is not None]
    errors = [e for e in evaluations if e.get("decision") == "ERROR"]
    apply_ = [e for e in scored if e["score"] >= THRESHOLD_APPLY]
    review = [e for e in scored if THRESHOLD_REVIEW <= e["score"] < THRESHOLD_APPLY]
    skip = [e for e in scored if e["score"] < THRESHOLD_REVIEW]

    blind = [e for e in evaluations if e.get("insufficient_info")]

    print(f"\n{'=' * 50}")
    print(f"DONE: {len(evaluations)} jobs | APPLY: {len(apply_)} | REVIEW: {len(review)} | "
          f"SKIP: {len(skip)} | ERROR: {len(errors)}")
    if blind:
        print(f"Scored on partial text (short or truncated): {len(blind)}/{len(evaluations)} "
              f"-- these are capped below REVIEW by design.")
    print(f"{'=' * 50}")
    with open("digests/job_evaluations_latest.json", "w", encoding="utf-8") as f:
        json.dump(evaluations, f, ensure_ascii=False, indent=2)

    je.append_history(evaluations)

    # Close the score -> outcome loop, exactly like the deterministic main.
    recommended = [e for e in evaluations if e.get("decision") == "APPLY"]
    if recommended:
        try:
            import tracker_updater
            recorded = 0
            for e in recommended:
                j = e.get("job", {})
                if tracker_updater.record_recommendation(
                        j.get("company", "Unknown"), j.get("title", "Unknown"),
                        j.get("url", ""), e.get("score")):
                    recorded += 1
            print(f"Tracker: {recorded}/{len(recommended)} APPLY job(s) recorded as 'recommended'.")
        except Exception as exc:
            # Tracker bookkeeping must never fail a scoring run.
            print(f"WARNING: could not record recommendations: {exc}")

    if errors:
        print(f"WARNING: {len(errors)}/{len(evaluations)} evaluations failed "
              f"(see digests/evaluation_errors.txt). These jobs were NOT scored.")

    je.release_failed_jobs(jobs, evaluations)

    # Fail loud: if EVERY evaluation that called the API failed, the LLM
    # provider is down or the account has no credits -- a green "0 APPLY"
    # run hides outages. NOT_EVALUATED records made no call and do not count.
    if je.all_attempted_failed(evaluations):
        print(f"FATAL: all {len(errors)} attempted evaluations failed. "
              f"Check KIMI_API_KEY / KIMI_BASE_URL and account balance.")
        sys.exit(1)


if __name__ == "__main__":
    main()
