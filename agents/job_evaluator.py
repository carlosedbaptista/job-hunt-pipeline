"""
job_evaluator.py -- 1 job per API call, small prompt, 2s delay
Output structure compatible with digest_generator and email_notifier.

API failures produce decision "ERROR" with score None: they are excluded from
ranking/metrics downstream instead of polluting history with fake scores.
"""
import json
import os
import re
import sys
import time
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import kimi_client
from injection_guard import detect_injection, wrap_untrusted
from kimi_client import call_kimi_json
from utils import (MIN_DESCRIPTION_CHARS, THRESHOLD_APPLY, THRESHOLD_REVIEW,
                   candidate_language_level, effective_decision,
                   is_spurious_blocker, is_truncated_description, levels_above,
                   max_evaluations_per_run)

# Cost guard: cap LLM calls per run (business rule: control daily spend).
MAX_EVALUATIONS_PER_RUN = max_evaluations_per_run()

# The model sees an excerpt of the description (see _excerpt). Window sized
# to Adzuna's storage (4000); the old 1500-char window cut off exactly the
# final "Requirements/Anforderungen" block where Swiss postings put their
# hard language requirements -- a C1-German clause past char 1500 invisibly
# flipped an auto-SKIP job to a 96/APPLY (2026-08-17 audit, scenario 4).
DESCRIPTION_WINDOW = 4000

# Below this much real posting text there is not enough signal for a
# confident evaluation -- evaluate_job caps such jobs below REVIEW (SKIP,
# reason recorded) so a bare title or teaser never earns a REVIEW band
# score, automatic APPLY or CV-CL generation (the model otherwise
# fabricates confidence: a title-only "AI Engineer" posting scored 78 with
# "Technical fit: Strong" in the 2026-08-17 audit). Defined in src/utils.py
# and re-exported here: agents/description_enricher.py shares it.

PROFILE_IS_FALLBACK = False


def load_profile() -> dict:
    """Reads config/candidate_profile.json. Returns {} (and sets the loud
    fallback flag) when it is missing or unreadable."""
    global PROFILE_IS_FALLBACK
    try:
        with open("config/candidate_profile.json", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError) as e:
        # Loud, because scoring a whole run against a generic profile
        # silently distorts every score (main() refuses to run in this
        # state; single-job callers like add_job.py only get this warning).
        PROFILE_IS_FALLBACK = True
        print(f"WARNING: config/candidate_profile.json unavailable ({type(e).__name__}) -- "
              "using the generic fallback profile; scores will NOT reflect the real candidate.",
              file=sys.stderr)
        return {}


def load_profile_summary(p: dict = None) -> str:
    """Builds the candidate summary from the profile, so the match criteria
    reflect the real CV (not a fixed summary)."""
    p = load_profile() if p is None else p
    if not p:
        # Minimal summary without PII.
        return ("Candidate: AI Software Engineer Intern, Zurich Area CH (Permit B), "
                "2 weeks notice. Looking for: AI software / LLM / agentic engineering, "
                "junior to associate level. "
                "Skills: Python, SQL, LLM APIs, GitHub Actions. Languages: PT, EN(C1), ES(B2), DE(A2).")

    skills = p.get("skills", {})
    tech = skills.get("technical_default", [])
    certs = skills.get("certifications", [])
    exp = p.get("experience", [])
    exp_summary = "; ".join(f"{e.get('title', '')} @ {e.get('company', '').split('--')[0].strip()}" for e in exp[:3])
    edu = p.get("education", [])
    edu_summary = edu[0].get("degree", "") if edu else ""
    motivation = p.get("summary", "")
    projects = p.get("projects", [])
    project_summary = "; ".join(pr.get("title", "") for pr in projects[:2])

    # What he is today vs. what he is looking for next are different things,
    # and only the first used to reach the model. A posting is scored on fit
    # to the TARGET. Until 2026-09-14 the CV said "seeking an internship to
    # deepen my expertise in agentic systems and data platform engineering";
    # it now asks for AI software engineering roles at junior/associate level,
    # and target_role in candidate_profile.json is what carries that. Without
    # that line the scorer just matches against his current job title.
    target = p.get("target_role", "")
    target_line = f"Looking for (score fit to THIS, not to his current job): {target}. " if target else ""

    return (
        f"Candidate, currently: {p.get('role', 'AI Software Engineer Intern')}, "
        f"Zurich Area CH ({p.get('permit', 'Permit B')}), "
        f"notice {p.get('notice_period', '2 weeks')}. "
        f"{target_line}"
        f"Motivation (in his own words, weigh this for role-shape/excitement fit): {motivation} "
        f"Skills: {', '.join(tech)}. "
        f"Experience: {exp_summary}. "
        f"Projects: {project_summary}. "
        f"Education: {edu_summary}. "
        f"Certifications: {', '.join(certs)}. "
        f"Languages: {p.get('languages', 'PT native, EN C1, ES B2, DE A2')}."
    )


PROFILE_DATA = load_profile()
PROFILE = load_profile_summary(PROFILE_DATA)


def load_outcome_calibration() -> str:
    """Real score -> outcome evidence, appended to the system prompt so the
    scorer calibrates against what actually happened (feedback loop,
    2026-08-24). Empty string when there is nothing to learn from yet or the
    tracker is unavailable -- calibration must never break a scoring run.

    When the candidate's private outcome notes (gitignored
    tracker/outcome_notes.json, restored in CI from OUTCOME_NOTES_B64) hold
    dismissal signals, their aggregate is appended as a final paragraph of
    the calibration text. The import is lazy and the call guarded: ANY notes
    problem -- missing module, no file, corrupt JSON -- returns the text
    unchanged, because a private-notes problem must never break scoring
    either."""
    try:
        import tracker_updater
        s = tracker_updater.get_outcome_summary()
    except Exception:
        return ""
    if not s.get("total_applied"):
        return ""

    at = s["apply_tier"]
    lines = [
        f"Real outcomes so far: {s['total_applied']} application(s) sent from your "
        f"recommendations, {s['responded']} response(s).",
    ]
    if at["applied"]:
        lines.append(f"Jobs scored in the APPLY band: {at['applied']} applied, "
                     f"{at['responded']} responses, {at['interviews']} interviews.")
    recent = []
    for r in s["recent"][:6]:
        outcome = r.get("response_type") or "no response yet"
        score_txt = f"scored {r['score']}" if r.get("score") is not None else "unscored"
        recent.append(f"{r['company']} ({str(r['title'])[:40]}): {score_txt}, {outcome}")
    if recent:
        lines.append("Recent: " + " | ".join(recent))
    lines.append("Use this as calibration evidence: if high scores keep earning silence, "
                 "be stricter; if they earn interviews, the calibration is right.")
    text = "\nOutcome calibration (real application history):\n" + "\n".join(lines) + "\n"

    # Private dismissal signals (jobs the candidate rejected, and why) ride
    # along as a new paragraph after the outcome summary. They live in a
    # gitignored file and reach the model only as this prompt text.
    try:
        import outcome_notes
        dismissal = outcome_notes.dismissal_summary()
    except Exception:
        dismissal = ""
    if dismissal:
        text += "\n" + dismissal + "\n"
    return text


OUTCOME_CALIBRATION = load_outcome_calibration()

# The candidate's own German level, read from the profile -- never hardcoded.
# Everything about the language rules is derived from it: what counts as an
# unreachable hard requirement, and what counts as the intermediate zone
# (levels above his but below fluent). An empty value means "unknown", and
# the derivation then assumes the weakest level, which is the safe direction.
GERMAN_LEVEL = candidate_language_level(PROFILE_DATA, "german")
INTERMEDIATE_LEVELS = levels_above(GERMAN_LEVEL)
_LEVEL_LABEL = GERMAN_LEVEL.upper() if GERMAN_LEVEL else "beginner"
_INTERMEDIATE_LABEL = "/".join(l.upper() for l in INTERMEDIATE_LEVELS) or "above his level"

SYSTEM_PROMPT = (
    'Evaluate job vs candidate. Return JSON: {"score":0-100,"technical_fit":"brief",'
    '"contextual_fit":"brief","salary_estimate":"range or Not disclosed","culture_fit":"brief",'
    '"language_requirement":"none|soft|intermediate|hard -- hard ONLY for a mandatory '
    'fluent/native/C1-C2 language beyond English (also list it in hard_blockers); '
    'intermediate for working/professional proficiency or a required level in the '
    f'{_INTERMEDIATE_LABEL} band in a language beyond English (above his {_LEVEL_LABEL}, '
    'below fluent); soft for plus/acceptable mentions, for a required level at or below '
    f'his own {_LEVEL_LABEL}, or when English is the working language; none if languages '
    'are never mentioned",'
    '"hard_blockers":["ONLY true hard eligibility blockers: an unmet HARD language requirement, '
    'wrong permit/location. EMPTY LIST when none -- never write None/no-blocker text here"],'
    '"concerns":["soft signals only: skill-depth notes, minor gaps, things merely worth '
    'knowing -- hard blockers belong in hard_blockers, not here"],'
    '"decision":"APPLY|REVIEW|SKIP",'
    '"detected_company":"company name from the job text, or empty if not clearly stated",'
    '"detected_title":"job title from the job text, or empty if not clearly stated",'
    '"detected_location":"city/canton the role is based in, inferred from the job text '
    '(office address, \'based in\', regulatory/site mentions), or empty if not clearly stated"}. '
    f"Rules: >={THRESHOLD_APPLY} APPLY, {THRESHOLD_REVIEW}-{THRESHOLD_APPLY - 1} REVIEW, "
    f"<{THRESHOLD_REVIEW} SKIP. Auto-SKIP: not Zurich/Zug (a fully-remote role based in "
    "Switzerland counts as Zurich-area -- do NOT skip it for location), not English, "
    "and pure SWE with NO AI/LLM/ML/data/automation component. That last one is "
    "narrow on purpose: a role that BUILDS, INTEGRATES or OPERATES AI systems is ON "
    "target even when its title reads Software Engineer, Backend Engineer, Full-Stack "
    "Engineer, Product Engineer, Forward Deployed Engineer or Internal Tools Engineer. "
    "Skip only the role with no AI, ML, LLM, data or automation content at all. "
    "Also always auto-SKIP -- score below the SKIP threshold AND an entry in hard_blockers, "
    "no exception, regardless of how strong the rest of the match is -- when the role "
    "explicitly REQUIRES fluent/native German (or any language beyond English) for the "
    f"candidate to do the job: his German is {_LEVEL_LABEL} and improving, so a native/"
    "C1-fluent requirement is a hard eligibility blocker he cannot currently meet, not a "
    "'domain gap' to wave off. This is deliberate: an otherwise-perfect job he is "
    "disqualified from is worse than useless to surface, it's noise. Distinguish that HARD "
    "requirement ('fluent German required', 'German native speaker', 'verhandlungssicheres "
    "Deutsch', 'C1/C2 German') from a SOFT one ('German is a plus', 'German helpful but not "
    f"required', a level at or below his own {_LEVEL_LABEL}, or the role states English as "
    "the working language) -- a soft requirement is a minor signal like any other soft "
    "criterion, stays out of hard_blockers, and should NOT trigger this auto-SKIP. "
    "The INTERMEDIATE zone ('working/professional proficiency in German', or a required "
    f"level in the {_INTERMEDIATE_LABEL} band) is also NOT a blocker: it is above his "
    f"{_LEVEL_LABEL} but below fluent, and it is exactly what he is studying towards -- set "
    "language_requirement='intermediate', report it as a prominent concern, and score "
    "normally; the pipeline caps such jobs at REVIEW so he judges case by case. "
    "Weighting: candidate is a deliberate career changer, open to unfamiliar business "
    "domains (finance, healthcare, retail, etc.) -- do NOT penalize lack of domain "
    "experience if the technical/functional role itself matches. Technical fit and "
    "logistics (location, permit, availability) should drive the score; culture_fit and "
    "domain unfamiliarity are minor, non-decisive signals and should rarely by "
    "themselves keep a technically strong match out of APPLY. "
    "Perspective: score as the candidate would score it for himself -- how excited he'd "
    "be, how much he'd grow -- not as an HR recruiter filtering out risk. "
    "Calibration example (candidate-rated 100/APPLY): 'AI Platform Engineer Intern' at a "
    "small regulated investment firm, no finance background required of him and some "
    "tools in the stack (Microsoft no-code) he'd never used. Rated 100 because: hands-on "
    "ownership from day one ('junior builder, not support hand'), greenfield AI/"
    "automation building on a real platform, direct work with LLMs and agentic "
    "workflows in production. Role SHAPE -- ownership, building vs. maintaining, "
    "hands-on AI/automation work -- matters more than a perfect skills or domain "
    "checklist match. Weigh it accordingly."
)

# What the model actually sees: profile + scoring rules + real outcome history.
SYSTEM_WITH_OUTCOMES = PROFILE + "\n" + SYSTEM_PROMPT + "\n" + OUTCOME_CALIBRATION

ERROR_LOG = os.path.join("digests", "evaluation_errors.txt")  # .txt: *.log is in .gitignore and would not be committed
HISTORY_DIR = os.path.join("data", "history")


def log_error(msg):
    """Logs real API errors for diagnosis (committed by the workflow)."""
    try:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except OSError:
        pass


# Hard or significant language requirements in Swiss postings live in the
# final 'Requirements/Anforderungen' block -- past the excerpt window on long
# descriptions. This deterministic pre-check scans the FULL text so such a
# clause is never invisible to the scorer. English is deliberately absent
# (the candidate is C1); German/French/Italian are the local risks. Two
# tiers: HARD (fluent/native/C1-C2/verhandlungssicher) and INTERMEDIATE
# (working/professional proficiency, plus every CEFR level above the
# candidate's own and below C1 -- see utils.levels_above; a 'working
# proficiency in German' clause sat past the excerpt of a 92/APPLY posting
# on 2026-08-17 and reached the scorer invisibly).
_HARD_LEVEL_RE = (r"fluen\w*|fliessend\w*|fließend\w*|fluessig\w*|flüssig\w*"
                  r"|native|mother[\s-]?tongue|muttersprach\w*"
                  r"|verhandlungssicher\w*|\bc1\b|\bc2\b"
                  r"|very good|excellent|strong|sehr gut\w*|ausgezeichnet\w*"
                  r"|stilsicher\w*|business[\s-]?fluent")
# The intermediate band is DERIVED from the candidate's own level, not fixed:
# for A2 it is B1 and B2, for B1 only B2. Hardcoding "B2" here meant that a
# "German B1 required" posting read as a soft mention while his German was
# actually A2 -- a real gap rendered as no gap.
_LANG_NAME_RE = r"german|deutsch|french|fran[cç]ais|franz[oö]sisch|italian\w*|italienisch"


def intermediate_level_pattern(levels=None) -> str:
    """Level alternation for the intermediate band. DERIVED from the
    candidate's own level, never fixed: for A2 it is B1 and B2, for B1 only
    B2. Hardcoding 'B2' here meant a 'German B1 required' posting read as a
    soft mention while his German was actually A2 -- a real gap rendered as
    no gap."""
    levels = INTERMEDIATE_LEVELS if levels is None else levels
    return "|".join([r"(?:professional|working)[\s-]proficienc\w*"] +
                    [rf"\b{level}\b" for level in levels])


def _lang_re(level: str):
    return re.compile(
        rf"(?:{level})[^.\n]{{0,80}}(?:{_LANG_NAME_RE})"
        rf"|(?:{_LANG_NAME_RE})[^.\n]{{0,80}}(?:{level})",
        re.IGNORECASE,
    )


_HARD_LANGUAGE_RE = _lang_re(_HARD_LEVEL_RE)
_INTERMEDIATE_LANGUAGE_RE = _lang_re(intermediate_level_pattern())


_OPTIONAL_LANGUAGE_RE = re.compile(
    r"\b(?:a plus|an advantage|advantageous|nice to have|desirable|preferred|"
    r"helpful|beneficial|not required|not mandatory|von vorteil|"
    r"wünschenswert|wuenschenswert|hilfreich|kein muss)\b", re.IGNORECASE)
_MANDATORY_LANGUAGE_RE = re.compile(
    r"\b(?:required|requirement|must|mandatory|essential|erforderlich|"
    r"voraussetzung|vorausgesetzt|zwingend|erwartet|kenntnisse)\b",
    re.IGNORECASE)


def _sentence_bounds(text, match):
    """(start, end) of the sentence containing `match`.

    A dot only ends a sentence when followed by whitespace or the end of
    the text: the dot in ".NET" (or "5.0", "e.g.") once split
    "Erfahrung mit .NET, Azure und Kubernetes" in half, so the mandatory
    context sat in the previous fragment and Kubernetes never capped.
    """
    start = 0
    for m in re.finditer(r"[.!?](?=\s|$)|[\n;]", text[:match.start()]):
        start = m.end()
    end = len(text)
    m = re.search(r"[.!?](?=\s|$)|[\n;]", text[match.end():])
    if m:
        end = match.end() + m.start()
    return start, end


def _clause_around(text, match):
    start, end = _sentence_bounds(text, match)
    return text[start:end]


def _language_match_is_optional(text, match):
    """Optional marker in the same clause wins, unless the clause also
    states a hard requirement ('fluent German required, English a plus'
    is split by the comma; 'very good German is an advantage' is not)."""
    clause = _clause_around(text, match)
    # Clause-level check with comma sub-clauses: only the sub-clause that
    # contains the language match decides.
    start, _end = _sentence_bounds(text, match)
    rel = match.start() - start
    sub_start = max(clause.rfind(",", 0, rel), clause.rfind(";", 0, rel)) + 1
    sub_ends = [i for i in (clause.find(",", rel), clause.find(";", rel))
                if i != -1]
    sub = clause[sub_start:min(sub_ends) if sub_ends else len(clause)]
    if _MANDATORY_LANGUAGE_RE.search(sub):
        return False
    return bool(_OPTIONAL_LANGUAGE_RE.search(sub))


def _first_non_optional(pattern, text):
    for m in pattern.finditer(text):
        if not _language_match_is_optional(text, m):
            return m
    return None


def detect_language_requirement_tier(full_description: str, levels=None):
    """'hard' | 'intermediate' | None -- deterministic, scans the FULL text.
    `levels` overrides the intermediate band (tests; callers scoring for a
    different candidate level)."""
    text = full_description or ""
    if _first_non_optional(_HARD_LANGUAGE_RE, text):
        return "hard"
    pattern = (_INTERMEDIATE_LANGUAGE_RE if levels is None
               else _lang_re(intermediate_level_pattern(levels)))
    if _first_non_optional(pattern, text):
        return "intermediate"
    return None


def detect_hard_language_requirement(full_description: str):
    """Scans the FULL description for what looks like a hard (or significant
    intermediate) language requirement beyond English and beyond the
    candidate's own German level, returning a
    short evidence snippet (or None). Soft mentions without a level marker
    ('German is a plus') deliberately do not match. The snippet is injected
    into the prompt as pipeline evidence -- the model still judges severity,
    but can no longer be blind to a requirement past the excerpt window."""
    text = full_description or ""
    m = (_first_non_optional(_HARD_LANGUAGE_RE, text)
         or _first_non_optional(_INTERMEDIATE_LANGUAGE_RE, text))
    if not m:
        return None
    start = max(0, m.start() - 80)
    end = min(len(text), m.end() + 80)
    return re.sub(r"\s+", " ", text[start:end]).strip()


# Mandatory degree calibration. A required Master/Bachelor with no
# equivalent-experience route is a hard eligibility screen for a candidate
# whose profile does not claim that degree. "Degree or equivalent
# experience" / "oder gleichwertige Erfahrung" explicitly opens the route
# and never caps; preferred/desirable/von Vorteil never caps either.
_DEGREE_RE = re.compile(
    r"\b(?:master(?:'s|s)?|bachelor(?:'s|s)?)\b[^.\n]{0,60}"
    r"\b(?:degree|abschluss|studium|diploma)\b"
    r"|\b(?:degree|abschluss|studium)\b[^.\n]{0,40}"
    r"\b(?:master|bachelor)\b"
    r"|\b(?:masterabschluss|bachelorabschluss|masterstudium|"
    r"bachelorstudium|hochschulabschluss|universit[aä]tsabschluss|"
    r"hochschulstudium|universit[aä]tsstudium|doktorat|ph\.?d\.?)\b"
    r"|\babgeschlossen\w*\s+(?:hochschul|universit[aä]ts)?studium\b"
    r"|\b(?:master|bachelor)(?:'s|s)?\s+(?:in|of)\b[^.\n]{0,60}"
    r"\b(?:required|mandatory|essential|erforderlich|voraussetzung)\b"
    r"|\b(?:university|college) degree\b"
    r"|\bdegree in [a-z][a-z ]{2,40}?\b(?=[^.\\n]{0,40}\b(?:required|"
    r"mandatory|essential)\b)"
    r"|\b(?:m\.?sc\.?|b\.?sc\.?|mba)\b[^.\n]{0,40}"
    r"\b(?:required|erforderlich|vorausgesetzt)\b",
    re.IGNORECASE)
_DEGREE_EQUIVALENT_RE = re.compile(
    r"\b(?:or|oder)\b[^.\n]{0,50}\b(?:equivalent|gleichwertig\w*|"
    r"vergleichbar\w*|entsprechend\w*)\b|\b(?:equivalent|gleichwertig\w*|vergleichbar\w*)"
    r"\b[^.\n]{0,50}\b(?:experience|erfahrung|qualification|qualifikation)\b",
    re.IGNORECASE)
_DEGREE_MANDATORY_RE = re.compile(
    r"\b(?:required|requirement|must|mandatory|essential|erforderlich|"
    r"voraussetzung|vorausgesetzt|zwingend|abgeschlossen\w*|"
    r"you (?:have|hold|bring)|sie haben|ihr profil)\b", re.IGNORECASE)


def _profile_degree_text(profile=None) -> str:
    profile = PROFILE_DATA if profile is None else profile
    if not isinstance(profile, dict):
        return ""
    parts = []
    for key in ("education", "degree", "degrees", "qualifications"):
        value = profile.get(key)
        if isinstance(value, list):
            parts.extend(str(v) for v in value)
        elif value:
            parts.append(str(value))
    return " ".join(parts).lower()


def detect_mandatory_degree_gap(full_description: str, profile=None):
    """Evidence snippet when a Master/Bachelor is mandatory with no
    equivalent-experience route and the profile does not claim it."""
    text = full_description or ""
    owned = _profile_degree_text(profile)
    for m in _DEGREE_RE.finditer(text):
        clause = _clause_around(text, m)
        if _DEGREE_EQUIVALENT_RE.search(clause):
            continue
        # "preferred but not required" contains the word required; strip
        # negated mandatory phrases before deciding, so an explicitly
        # optional degree never caps (found by the expanded decision eval).
        clause_hard = re.sub(
            r"\bnot\s+(?:required|mandatory|essential)\b", "", clause,
            flags=re.IGNORECASE)
        if _OPTIONAL_LANGUAGE_RE.search(clause) and not \
                _DEGREE_MANDATORY_RE.search(clause_hard):
            continue
        level = "master" if "master" in m.group(0).lower() or \
            re.search(r"m\.?sc|mba", m.group(0), re.IGNORECASE) else "bachelor"
        if level in owned:
            continue
        heading_zone = text[max(0, m.start() - 400):m.start()]
        if (_DEGREE_MANDATORY_RE.search(clause_hard)
                or _REQUIREMENTS_HEADING_RE.search(heading_zone)):
            start = max(0, m.start() - 60)
            end = min(len(text), m.end() + 60)
            return re.sub(r"\s+", " ", text[start:end]).strip()
    return None


# Central-stack calibration. A posting can sound like "AI automation" while
# its day-to-day stack is a specialist platform or language the candidate
# does not have. The model may still score the role shape highly (a
# fictionalised MTF-like case reached 72), so code caps the score when named
# stacks are required and absent from the candidate profile. One missing
# central stack caps at REVIEW; two or more cap below REVIEW.
#
# The default catalogue covers specialist platforms and programming
# languages/frameworks whose mandatory presence defines the job. A profile
# can extend or replace it with "central_stacks": a list of labels, or of
# {"label": ..., "aliases": [...]} objects, plus "central_stacks_mode":
# "extend" (default) or "replace". Optional mentions (nice to have, a plus,
# desirable) never cap; mandatory context or a stack-named title does.
_SPECIALIST_STACKS = {
    "Power Platform": r"power\s+platform",
    "Power Automate": r"power\s+automate",
    "Power Apps": r"power\s+apps",
    "n8n": r"\bn8n\b",
    "data engineering": r"data\s+engineering|data\s+engineer",
    "Kubernetes platform": r"kubernetes|k8s",
    "Terraform": r"terraform",
    "SAP": r"\bsap\b",
    "Salesforce": r"salesforce",
    "ServiceNow": r"servicenow",
    "Rust": r"\brust\b",
    "Go": r"\bgolang\b|\bgo\s+(?:developer|engineer|programming|language|services?|backend)\b|(?:experience|proficien\w*|expertise|skills?|knowledge)\s+(?:in|with)\s+go\b",
    "C++": r"c\+\+",
    "C#": r"c#|\bcsharp\b",
    ".NET": r"\.net\b|asp\.net|dotnet",
    "Java": r"\bjava\b(?!\s*script)",
    "Kotlin": r"\bkotlin\b",
    "Swift": r"\bswift\b(?!\s*(?:code|response|action))",
    "Scala": r"\bscala\b",
    "Elixir": r"\belixir\b",
    "Erlang": r"\berlang\b",
    "Haskell": r"\bhaskell\b",
    "PHP": r"\bphp\b|laravel",
    "Ruby": r"\bruby\b|rails",
    "Angular": r"\bangular\b",
    "Vue": r"\bvue(?:\.js)?\b",
    "React": r"\breact(?:\.js)?\b",
    "embedded C": r"embedded\s+c\b|firmware",
    "Microsoft Azure": r"\bazure\b",
    "AWS": r"\baws\b|amazon\s+web\s+services",
    "Google Cloud": r"\bgcp\b|google\s+cloud",
    "Databricks": r"databricks",
    "Snowflake": r"snowflake",
    "Dynamics 365": r"dynamics\s*365|dynamics\s+(?:crm|erp|fo|bc)\b",
    "ABAP": r"\babap\b",
    "Workday": r"\bworkday\b",
}
_MANDATORY_CONTEXT_RE = re.compile(
    r"require|required|requirements|must|essential|mandatory|"
    r"proficien|expertise|deep|strong|hands-on|several years|years of|"
    r"\d+\+?\s*years|core (?:stack|language|technology)|"
    r"main (?:language|stack|technology)|day.to.day|"
    r"kenntnisse|erfahrung|voraussetzung|anforderung|"
    r"you (?:have|bring)|experience (?:in|with|of)|"
    r"(?:in|with)\s+\w+\s+experience", re.IGNORECASE)
_OPTIONAL_CONTEXT_RE = re.compile(
    r"nice to have|a plus|bonus|optional|desirable|preferred|"
    r"familiarity (?:is )?(?:welcome|a plus)|exposure to|"
    r"willing(?:ness)? to learn|interest in learning|"
    r"von vorteil|wünschenswert|optional\b", re.IGNORECASE)
_REQUIREMENTS_HEADING_RE = re.compile(
    r"(requirements|qualifications|what you bring|your profile|"
    r"anforderungen|ihr profil|must.haves?)\s*:?", re.IGNORECASE)


def _profile_skill_text(profile=None) -> str:
    profile = PROFILE_DATA if profile is None else profile
    skills = profile.get("skills", {}) if isinstance(profile, dict) else {}
    parts = []
    if isinstance(skills, dict):
        for value in skills.values():
            if isinstance(value, list):
                parts.extend(str(v) for v in value)
            elif value:
                parts.append(str(value))
    return " ".join(parts).lower()


def _stack_catalogue(profile=None) -> dict:
    """Default catalogue merged with profile-configured central stacks."""
    profile = PROFILE_DATA if profile is None else profile
    catalogue = dict(_SPECIALIST_STACKS)
    if not isinstance(profile, dict):
        return catalogue
    configured = profile.get("central_stacks") or []
    if profile.get("central_stacks_mode") == "replace" and configured:
        catalogue = {}
    for entry in configured:
        if isinstance(entry, str) and entry.strip():
            label = entry.strip()
            catalogue[label] = r"\b" + re.escape(label.lower()) + r"\b"
        elif isinstance(entry, dict) and entry.get("label"):
            label = str(entry["label"])
            aliases = [label] + [str(a) for a in entry.get("aliases") or []]
            catalogue[label] = "|".join(
                r"\b" + re.escape(a.lower()) + r"\b" for a in aliases)
    return catalogue


def _mention_is_mandatory(text, match) -> bool:
    """Mandatory context in the mention's sentence, a requirements
    heading just above it, or a stack-named job title. An optional
    marker in the same sentence wins over generic requirement words."""
    start, end = _sentence_bounds(text, match)
    sentence = text[start:end]
    # Optional marker counts only in the mention's own clause, so
    # "Kubernetes required, Python a plus" still caps on Kubernetes.
    rel = match.start() - start
    clause_start = max(sentence.rfind(",", 0, rel),
                       sentence.rfind(";", 0, rel)) + 1
    clause_ends = [i for i in (sentence.find(",", rel),
                               sentence.find(";", rel)) if i != -1]
    clause = sentence[clause_start:min(clause_ends) if clause_ends
                      else len(sentence)]
    if _OPTIONAL_CONTEXT_RE.search(clause):
        return False
    if _MANDATORY_CONTEXT_RE.search(sentence):
        return True
    heading_zone = text[max(0, match.start() - 400):match.start()]
    if _REQUIREMENTS_HEADING_RE.search(heading_zone):
        return True
    # Title centrality: stack named in the first line with a role noun.
    first_line = text.strip().split("\n", 1)[0]
    return bool(match.start() < len(first_line) + 5
                and re.search(r"engineer|developer|architect|specialist",
                              first_line, re.IGNORECASE))


def detect_central_stack_gap(full_description: str, profile=None) -> list:
    """Named central stacks required by the posting but absent from the
    candidate profile. Optional or passing mentions do not cap."""
    text = full_description or ""
    owned = _profile_skill_text(profile)
    missing = []
    for label, pattern in _stack_catalogue(profile).items():
        if re.search(pattern, owned, re.IGNORECASE):
            continue
        if any(_mention_is_mandatory(text, m)
               for m in re.finditer(pattern, text, re.IGNORECASE)):
            missing.append(label)
    return missing

# --- Eligibility hardening (fictionalised real misses) --------------------
# A fluent-German clause at the very end of a long posting ("Du bist
# fliessend in Deutsch") once scored in the REVIEW band because the hard
# level list lacked fliessend/fließend/muttersprachlich. The same class of
# miss exists for explicit years, seniority titles, mandatory
# certifications, citizenship/residence requirements and disclosed salary
# below a floor. Every detector below is deterministic, scans the FULL
# text. A detector compares against the profile fact it needs; when that
# fact is not declared, apply_calibration_caps fails closed at REVIEW with
# a "profile fact missing" reason instead of passing silently. No candidate
# data is ever invented either way.
_CLIENT_LANGUAGE_RE = re.compile(
    r"(?:client|customer|kunden\w*|beratung|workshops?|meetings?|"
    r"stakeholder\w*)[^.\n]{0,60}\b(?:in|auf)\s+(?:german|deutsch)\b"
    r"|\b(?:german|deutsch)[\s-]?(?:speaking|sprachig\w*)\s+"
    r"(?:client|customer|kunden\w*)", re.IGNORECASE)

_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
                 "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
                 "ein": 1, "eine": 1, "zwei": 2, "drei": 3, "vier": 4,
                 "fünf": 5, "fuenf": 5, "sechs": 6, "sieben": 7,
                 "acht": 8, "neun": 9, "zehn": 10}
_NUM = r"(\d{1,2}|" + "|".join(_NUMBER_WORDS) + r")"
# Requirement-shaped years mentions only. An explicit minimum ("minimum
# 5 years", "mindestens 5 Jahre", "at least five years") counts even when
# the word experience never appears nearby; "5+ years" counts; a plain
# number counts only next to experience/erfahrung. A range ("3-5 years of
# experience") requires its LOWER bound, never the upper one.
_YEARS_RANGE_RE = re.compile(
    _NUM + r"\s*(?:[-–]|to|bis)\s*(?:\d{1,2}|" + "|".join(_NUMBER_WORDS) +
    r")\s*(?:years?|jahre?n?)\b[^.\n]{0,40}?"
    r"\b(?:experience|erfahrung|berufserfahrung|praxiserfahrung)\b",
    re.IGNORECASE)
_YEARS_RE = re.compile(
    r"(?:at least|minimum(?: of)?|mindestens|mind\.?|min\.?)\s*" + _NUM +
    r"\s*(?:years?|jahre?n?|jährig\w*)\b"
    r"|" + _NUM + r"\s*\+\s*(?:years?|jahre?n?)\b"
    r"|" + _NUM + r"\s*(?:years?|jahre?n?)\b[^.\n]{0,40}?"
    r"\b(?:experience|erfahrung|berufserfahrung|praxiserfahrung)\b"
    r"|(?:experience|erfahrung)[^.\n]{0,30}?" + _NUM +
    r"\s*(?:years?|jahre?n?)\b"
    r"|" + _NUM + r"\s*[- ]?jährig\w*\s+"
    r"(?:berufs|praxis)?erfahrung\b"
    r"|" + _NUM + r"\s*years?['’]\s+experience\b",
    re.IGNORECASE)


def _profile_number(profile, key):
    profile = PROFILE_DATA if profile is None else profile
    value = profile.get(key) if isinstance(profile, dict) else None
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _years_value(raw):
    raw = (raw or "").lower()
    return int(raw) if raw.isdigit() else _NUMBER_WORDS.get(raw, 0)


def detect_required_years(full_description: str) -> int:
    """The explicit years requirement stated in the posting, 0 when none
    is stated. Vague 'several years' is not evidence and returns 0."""
    text = full_description or ""
    required = 0
    range_spans = []
    for m in _YEARS_RANGE_RE.finditer(text):
        range_spans.append(m.span())
        required = max(required, _years_value(m.group(1)))
    for m in _YEARS_RE.finditer(text):
        if any(start <= m.start() < end for start, end in range_spans):
            continue
        raw = next((g for g in m.groups() if g), "")
        required = max(required, _years_value(raw))
    return required


def detect_required_years_gap(full_description: str, profile=None):
    """(required_years, owned_years) when an explicit years requirement
    exceeds the profile's declared experience; None otherwise."""
    owned = _profile_number(profile, "years_experience")
    if owned is None:
        return None
    required = detect_required_years(full_description)
    return (required, owned) if required > owned else None


_SENIORITY_RANK = {"intern": 0, "junior": 1, "mid": 2, "associate": 2,
                   "senior": 3, "lead": 4, "staff": 4, "architect": 4,
                   "principal": 5, "head": 5, "distinguished": 5,
                   "fellow": 5, "chief": 5, "director": 6,
                   "vice president": 6, "vp": 6}
# Architect counts as a level only when paired with a seniority word or
# chief: a bare "AI Architect" title is a role shape, not proof of level.
_SENIORITY_TITLE_RE = re.compile(
    r"\b(distinguished|principal|staff|lead|senior|fellow|chief|"
    r"head of|director|vice president|vp)\b"
    r"|\b(?:senior|staff|principal|lead|chief)\s+architect\b",
    re.IGNORECASE)
# Central seniority demanded in the BODY, not the title: "staff-level
# experience", "operating at principal level". A colleague mention ("pair
# with a senior engineer") never matches: a level/experience noun must
# follow the seniority word.
_SENIORITY_BODY_RE = re.compile(
    r"\b(staff|principal|lead|senior|distinguished)[- ]level\b"
    r"|\b(?:operating|working|performing) at (?:a )?"
    r"(staff|principal|lead|senior) level\b"
    r"|\b(staff|principal)-level (?:experience|expertise|ownership)\b",
    re.IGNORECASE)
# Deep-experience wording: a central requirement signal only in
# combination with a senior-or-above title or body level. Alone in a
# mid-level posting it never caps.
_DEEP_EXPERIENCE_RE = re.compile(
    r"\b(?:deep|extensive|profound) (?:experience|expertise)\b"
    r"|\bproven track record\b[^.\n]{0,60}\b(?:scale|large-scale)\b"
    r"|\bownership\b[^.\n]{0,60}\blarge-scale\b", re.IGNORECASE)
# Undeclared max_seniority defaults to a mid-level ceiling for title and
# body seniority ONLY. A Staff/Principal/Lead title is a central level
# signal that must never depend on a private profile field being filled:
# a real Staff posting scored 72/REVIEW because the missing field capped
# at REVIEW (79), a no-op at 72. The default is named in every cap reason
# it produces, and declaring max_seniority lifts or lowers it. No other
# detector defaults a candidate fact this way.
_DEFAULT_MAX_SENIORITY = "mid"


def detect_title_seniority(full_description: str):
    """Seniority word in the title line, or None. Only the title line
    counts: a body mention of a senior colleague is not the role's level.
    Callers prepend the job title, so the first line is the title."""
    lines = [l for l in (full_description or "").strip().split("\n") if l.strip()]
    head = lines[0] if lines else ""
    m = _SENIORITY_TITLE_RE.search(head)
    return m.group(1).lower() if m else None


def _seniority_ceiling(profile):
    """(ceiling_rank, declared). Undeclared max_seniority falls back to
    the documented mid-level default; declared=False so cap reasons can
    name the default instead of pretending a fact was read."""
    profile = PROFILE_DATA if profile is None else profile
    if isinstance(profile, dict):
        rank = _SENIORITY_RANK.get(
            str(profile.get("max_seniority", "")).lower())
        if rank is not None:
            return rank, True
    return _SENIORITY_RANK[_DEFAULT_MAX_SENIORITY], False


def detect_body_seniority(full_description: str):
    """Central seniority level demanded in the body, or None. Title line
    excluded: detect_title_seniority owns it."""
    lines = (full_description or "").strip().split("\n")
    body = "\n".join(lines[1:]) if len(lines) > 1 else (full_description or "")
    m = _SENIORITY_BODY_RE.search(body)
    if not m:
        return None
    return next(g for g in m.groups() if g).lower()


def detect_seniority_gap(full_description: str, profile=None):
    """Title or central body seniority above the candidate ceiling
    (declared max_seniority, else the documented mid default)."""
    ceiling, _declared = _seniority_ceiling(profile)
    seniority = detect_title_seniority(full_description) \
        or detect_body_seniority(full_description)
    if seniority and _SENIORITY_RANK[seniority.replace(" of", "")] > ceiling:
        return seniority
    return None


_CERTIFICATIONS = {
    "Azure certification": r"azure\s+(?:certified|certification|administrator|architect|developer|ai engineer)",
    "AWS certification": r"aws\s+certified|amazon\s+web\s+services\s+certification",
    "GCP certification": r"google\s+cloud\s+certified|gcp\s+certification",
    "PMP": r"\bpmp\b|project management professional",
    "CISSP": r"\bcissp\b",
    "Kubernetes certification": r"\b(?:cka|ckad|cks)\b|certified kubernetes",
    "Salesforce certification": r"salesforce\s+certified",
    "SAP certification": r"sap\s+certified",
}


def detect_mandatory_certification_gap(full_description: str, profile=None) -> list:
    """Named certifications required by the posting and absent from the
    profile. Optional mentions never cap."""
    profile = PROFILE_DATA if profile is None else profile
    owned = ""
    if isinstance(profile, dict):
        skills = profile.get("skills") or {}
        certs = list(profile.get("certifications") or [])
        if isinstance(skills, dict):
            certs += list(skills.get("certifications") or [])
        owned = " ".join(str(c) for c in certs).lower()
    text = full_description or ""
    missing = []
    for label, pattern in _CERTIFICATIONS.items():
        if label.split()[0].lower() in owned:
            continue
        for m in re.finditer(pattern, text, re.IGNORECASE):
            clause = _clause_around(text, m)
            if _OPTIONAL_CONTEXT_RE.search(clause):
                continue
            if (_MANDATORY_CONTEXT_RE.search(clause)
                    or re.search(r"certif\w*\s+(?:is\s+)?(?:required|mandatory)"
                                 r"|zertifizierung\s+(?:erforderlich|voraussetzung)",
                                 clause, re.IGNORECASE)):
                missing.append(label)
                break
    return missing


_CITIZENSHIP_RE = re.compile(
    r"\b(swiss|schweizer\w*|eu|eea|german|deutsche\w*|austrian|"
    r"österreichische\w*|uae|emirati)\b[^.\n]{0,40}"
    r"\b(?:citizenship|staatsbürgerschaft|staatsbuergerschaft|passport|"
    r"nationality)\b[^.\n]{0,30}\b(?:required|mandatory|erforderlich|"
    r"voraussetzung|only)\b"
    r"|\b(?:citizenship|staatsbürgerschaft)\b[^.\n]{0,30}"
    r"\b(swiss|schweizer\w*|eu|eea|german|deutsche\w*)\b", re.IGNORECASE)
_RESIDENCE_RE = re.compile(
    r"\b(?:must (?:be )?(?:based|reside|live)|wohnsitz|residence)\b"
    r"[^.\n]{0,30}\b(?:in|im)\s+([A-ZÄÖÜ][a-zäöüß]+(?:\s[A-Z][a-z]+)?)",
    re.IGNORECASE)


def detect_citizenship_residence_gap(full_description: str, profile=None):
    """Citizenship or residence-country requirement the profile does not
    declare. Only caps when the profile declares citizenships and/or
    residence_country; permit status alone never guesses citizenship."""
    profile = PROFILE_DATA if profile is None else profile
    if not isinstance(profile, dict):
        return None
    text = full_description or ""
    citizenships = [str(c).lower() for c in profile.get("citizenships") or []]
    if citizenships:
        m = _CITIZENSHIP_RE.search(text)
        if m:
            wanted = (m.group(1) or m.group(2) or "").lower()
            aliases = {"schweizer": "swiss", "deutsche": "german",
                       "österreichische": "austrian"}
            wanted = aliases.get(wanted.rstrip("nrs"), wanted)
            if not any(wanted in c or c in wanted for c in citizenships):
                return f"{wanted} citizenship required"
    residence = str(profile.get("residence_country", "")).lower()
    if residence:
        m = _RESIDENCE_RE.search(text)
        if m and m.group(1).lower() not in residence \
                and residence not in m.group(1).lower():
            return f"residence in {m.group(1)} required"
    return None


_SALARY_RE = re.compile(
    r"\b(CHF|AED|EUR|USD|€|\$)\s*([\d][\d'’.,\s]*\d|\d+)"
    r"(?:\s*(?:-|–|to|bis)\s*(?:CHF|AED|EUR|USD|€|\$)?\s*"
    r"([\d][\d'’.,\s]*\d|\d+))?"
    r"\s*(k\b|per month|/month|monthly|pro monat|per year|/year|"
    r"annually|pro jahr|p\.a\.)?", re.IGNORECASE)


def _salary_amount(raw):
    digits = re.sub(r"[^\d]", "", raw or "")
    return int(digits) if digits else 0


def detect_salary_below_floor(full_description: str, profile=None):
    """Disclosed salary ceiling below the profile's salary_floor in the
    same currency and period. Undisclosed salary never caps."""
    profile = PROFILE_DATA if profile is None else profile
    floor = profile.get("salary_floor") if isinstance(profile, dict) else None
    if not isinstance(floor, dict) or not floor.get("amount"):
        return None
    currency = str(floor.get("currency", "")).upper()
    period = str(floor.get("period", "year")).lower()
    for m in _SALARY_RE.finditer(full_description or ""):
        cur = {"€": "EUR", "$": "USD"}.get(m.group(1), m.group(1).upper())
        if cur != currency:
            continue
        ceiling = max(_salary_amount(m.group(2)), _salary_amount(m.group(3)))
        suffix = (m.group(4) or "").lower()
        if suffix == "k":
            ceiling *= 1000
        monthly = any(w in suffix for w in ("month", "monat"))
        if period.startswith("month") and not monthly and ceiling > 20000:
            ceiling = ceiling // 12
        elif period.startswith("year") and monthly:
            ceiling *= 12
        if 0 < ceiling < floor["amount"]:
            return (ceiling, floor["amount"], currency)
    return None


def apply_calibration_caps(score, full_description: str, profile=None,
                           insufficient_info=False):
    """Deterministic score ceilings the model cannot talk past.

    Returns (capped_score, caps) where caps are human-readable reasons.
    Hard language and a mandatory degree without an equivalent route cap
    below REVIEW here as well as locking the decision, so the displayed
    score can never sit in the REVIEW band for a disqualified posting.
    Intermediate language and central-stack gaps cap softer.

    Two fail-closed rules close the teaser hole (a 72/REVIEW on a
    500-character opening pitch whose full text demanded five years and
    fluent German): insufficient evidence caps below REVIEW, because the
    requirements were never seen; and a hard requirement the profile
    cannot be compared against (the compared fact is not declared) caps
    at REVIEW with a "profile fact missing" reason instead of passing
    silently. No candidate fact is ever invented either way.
    """
    if score is None:
        return score, []
    caps = []
    capped = score
    if insufficient_info or is_truncated_description(full_description):
        capped = min(capped, THRESHOLD_REVIEW - 1)
        caps.append("insufficient posting text (requirements not visible) "
                    "caps score below REVIEW (SKIP)")
    if detect_language_requirement_tier(full_description) == "hard":
        ceiling = THRESHOLD_REVIEW - 1
        if capped > ceiling:
            capped = ceiling
        caps.append("hard language requirement caps score below REVIEW (SKIP)")
    degree_gap = detect_mandatory_degree_gap(full_description, profile=profile)
    if degree_gap:
        ceiling = THRESHOLD_REVIEW - 1
        if capped > ceiling:
            capped = ceiling
        caps.append("mandatory Master/Bachelor without equivalent-experience "
                    "route caps score below REVIEW (SKIP)")
    if detect_language_requirement_tier(full_description) == "intermediate":
        ceiling = THRESHOLD_APPLY - 1
        if capped > ceiling:
            capped = ceiling
        caps.append("intermediate language requirement caps score at REVIEW")
    missing = detect_central_stack_gap(full_description, profile=profile)
    if len(missing) >= 2:
        ceiling = THRESHOLD_REVIEW - 1
        if capped > ceiling:
            capped = ceiling
        caps.append(
            "central specialist stack absent from profile ("
            + ", ".join(missing) + ") caps score below REVIEW")
    elif len(missing) == 1:
        ceiling = THRESHOLD_APPLY - 1
        if capped > ceiling:
            capped = ceiling
        caps.append(
            f"specialist stack absent from profile ({missing[0]}) caps score at REVIEW")
    # Eligibility hardening: explicit, profile-compared facts only.
    if detect_language_requirement_tier(full_description) != "hard" and \
            _CLIENT_LANGUAGE_RE.search(full_description or ""):
        capped = min(capped, THRESHOLD_APPLY - 1)
        caps.append("client-facing German without a stated level caps score at REVIEW")
    years_gap = detect_required_years_gap(full_description, profile=profile)
    if years_gap:
        required, owned = years_gap
        if required >= owned + 3:
            capped = min(capped, THRESHOLD_REVIEW - 1)
            caps.append(f"requires {required} years of experience, profile "
                        f"declares {owned}, caps score below REVIEW (SKIP)")
        else:
            capped = min(capped, THRESHOLD_APPLY - 1)
            caps.append(f"requires {required} years of experience, profile "
                        f"declares {owned}, caps score at REVIEW")
    elif _profile_number(profile, "years_experience") is None:
        required = detect_required_years(full_description)
        if required:
            capped = min(capped, THRESHOLD_APPLY - 1)
            caps.append(f"profile fact missing: years_experience not "
                        f"declared, cannot verify the {required}-year "
                        f"requirement, caps score at REVIEW")
    seniority = detect_seniority_gap(full_description, profile=profile)
    if seniority:
        _ceiling, declared = _seniority_ceiling(profile)
        basis = ("declared seniority" if declared else
                 f"default {_DEFAULT_MAX_SENIORITY}-level ceiling "
                 "(max_seniority not declared)")
        deep = (" with deep-experience/large-scale ownership wording"
                if _DEEP_EXPERIENCE_RE.search(full_description or "")
                else "")
        if _SENIORITY_RANK[seniority.replace(" of", "")] >= 4:
            capped = min(capped, THRESHOLD_REVIEW - 1)
            caps.append(f"{seniority} seniority{deep} above {basis} caps "
                        "score below REVIEW (SKIP)")
        else:
            capped = min(capped, THRESHOLD_APPLY - 1)
            caps.append(f"{seniority} seniority{deep} above {basis} caps "
                        "score at REVIEW")
    certs = detect_mandatory_certification_gap(full_description, profile=profile)
    if len(certs) >= 2:
        capped = min(capped, THRESHOLD_REVIEW - 1)
        caps.append("mandatory certifications absent from profile ("
                    + ", ".join(certs) + ") cap score below REVIEW")
    elif certs:
        capped = min(capped, THRESHOLD_APPLY - 1)
        caps.append(f"mandatory certification absent from profile ({certs[0]}) "
                    "caps score at REVIEW")
    citizenship = detect_citizenship_residence_gap(full_description, profile=profile)
    if citizenship:
        capped = min(capped, THRESHOLD_REVIEW - 1)
        caps.append(f"{citizenship}, not declared in profile, caps score "
                    "below REVIEW (SKIP)")
    else:
        declared = PROFILE_DATA if profile is None else profile
        declared = declared if isinstance(declared, dict) else {}
        text = full_description or ""
        if _CITIZENSHIP_RE.search(text) and not declared.get("citizenships"):
            capped = min(capped, THRESHOLD_APPLY - 1)
            caps.append("profile fact missing: citizenships not declared, "
                        "cannot verify the citizenship requirement, caps "
                        "score at REVIEW")
        elif _RESIDENCE_RE.search(text) \
                and not str(declared.get("residence_country", "")).strip():
            capped = min(capped, THRESHOLD_APPLY - 1)
            caps.append("profile fact missing: residence_country not "
                        "declared, cannot verify the residence "
                        "requirement, caps score at REVIEW")
    salary = detect_salary_below_floor(full_description, profile=profile)
    if salary:
        ceiling_amount, floor_amount, currency = salary
        if ceiling_amount < floor_amount * 0.8:
            capped = min(capped, THRESHOLD_REVIEW - 1)
            caps.append(f"disclosed salary ceiling {currency} {ceiling_amount} "
                        f"far below floor {floor_amount} caps score below REVIEW")
        else:
            capped = min(capped, THRESHOLD_APPLY - 1)
            caps.append(f"disclosed salary ceiling {currency} {ceiling_amount} "
                        f"below floor {floor_amount} caps score at REVIEW")
    return capped, caps

def _excerpt(text: str) -> str:
    """Head+tail window: Swiss postings put the Requirements/Anforderungen
    block at the END, so a single head window hides exactly the block that
    decides eligibility. For postings longer than the window, keep the
    first 2/3 and the last 1/3."""
    if len(text) <= DESCRIPTION_WINDOW:
        return text
    head = DESCRIPTION_WINDOW * 2 // 3
    tail = DESCRIPTION_WINDOW - head
    return text[:head] + "\n[... middle of the posting omitted ...]\n" + text[-tail:]


def ensure_full_text_before_scoring(job):
    """Mandatory deterministic resolution before any score is produced.

    The enricher stage normally runs the chain first and records the
    outcome; this is the same gate inside the evaluator so no caller
    (manual add, re-score, orchestrator) can score insufficient text
    without an attempt on record. Idempotent per job: an existing outcome
    is respected, never re-chased here."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from description_enricher import ensure_resolution
        return ensure_resolution(job)
    except Exception as exc:  # resolution failure caps, never crashes scoring
        provenance = {"status": "unresolved", "provider": "",
                      "source_host": "", "source_url": "",
                      "matched_title": "", "ratio": None,
                      "company_match": None, "location_match": None,
                      "chars": 0, "sha256": "", "attempts": [],
                      "failure_reason": f"resolver_error:{type(exc).__name__}"}
        job.setdefault("posting_resolution", provenance)
        return job["posting_resolution"]


def resolution_summary(job):
    """One-line provenance for red flags and the digest."""
    prov = job.get("posting_resolution") or {}
    status = prov.get("status", "")
    if status == "resolved":
        return (f"Full text resolved via {prov.get('provider')} "
                f"({prov.get('source_host')}, {prov.get('chars')} chars, "
                f"sha256 {str(prov.get('sha256') or '')[:12]})")
    if status in ("unresolved", "not_attempted"):
        attempts = prov.get("attempts") or []
        routes = ", ".join(
            f"{a.get('route')}:{a.get('outcome')}" for a in attempts) or "none"
        return (f"Full text {status} ({prov.get('failure_reason') or 'no reason recorded'}); "
                f"attempts: {routes}; capped at 69/SKIP")
    return ""


def _job_block(job):
    return {
        "company": job.get("company", "Unknown"),
        "title": job.get("title", "Unknown"),
        "location": job.get("location", "Unknown"),
        "url": job.get("url", ""),
        "portal": job.get("portal", job.get("source", "adzuna")),
        # Persisted (same excerpt the score was based on) so doc_generator.py
        # can write a CV/CL grounded in the actual posting -- it used to only
        # have title/company/location to work with, since this was never
        # saved, producing generic-sounding materials regardless of how good
        # the underlying description was.
        "description": _excerpt(job.get("description") or ""),
        "description_source": job.get("description_source", ""),
        "posting_resolution": job.get("posting_resolution") or {},
    }


def _sanitize_score(raw):
    """Coerces the model's score to an int in [0, 100]; None when absent or
    unparseable. The model sometimes returns "85" (a string -- used to crash
    the threshold comparison and turn a good evaluation into ERROR) or 120
    (passed straight through as APPLY)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = raw
    elif isinstance(raw, str):
        try:
            value = float(raw.strip())
        except ValueError:
            return None
    else:
        return None
    return max(0, min(100, int(round(value))))


def _no_text_record(job, chars):
    """A posting with no usable text gets NO SCORE, and costs no API call.

    The system already refuses to invent a score when the API fails ("a fake
    55/REVIEW once polluted 8 weeks of data"). Scoring a bare title is the
    same fabrication with a friendlier face: asked to judge six words, the
    model answered 88, 85 and 82 for three postings nobody had read. The
    low-confidence cap then held those at REVIEW, which is the right decision
    attached to a meaningless number -- and a dashboard showing "88 REVIEW"
    invites exactly the question it cannot answer.

    So below MIN_DESCRIPTION_CHARS there is no number at all. NOT_EVALUATED
    is an honest state: the posting exists, it was never readable, and it is
    excluded from ranking rather than competing on a score it never earned.
    """
    return {
        "score": None,
        "recommendation": "NOT_EVALUATED",
        "hard_blockers": [],
        "insufficient_info": True,
        "no_posting_text": True,
        "language_gap_intermediate": False,
        "key_match_points": [],
        "red_flags": [],
        "job": _job_block(job),
        "technical_fit": "Not evaluated: the posting text was never captured.",
        "contextual_fit": "Not evaluated",
        "salary_estimate": "Not disclosed",
        "culture_fit": "Not evaluated",
        "concerns": [f"No posting text available ({chars} characters). "
                     f"Paste the description into the Add Job workflow for a real score."],
        "decision": "NOT_EVALUATED",
        "posting_resolution": job.get("posting_resolution") or {},
        "materials_needed": [],
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
    }


def is_retryable_api_failure(err_msg):
    """True when a failed call is worth retrying on the next run.

    Network errors, rate limits, server errors and an empty balance all go
    away on their own; an HTTP 400 is the request itself being rejected
    (e.g. a content filter) and would fail the same way every run."""
    return "HTTP 400" not in str(err_msg)


def all_attempted_failed(evaluations):
    """The fail-loud test: did every evaluation that reached the API fail?

    NOT_EVALUATED records (no posting text, no API call made) are left out.
    Counting them hid a ten-week outage (2026-09-25 to 2026-12-06): every
    run mixed ERROR with NOT_EVALUATED, so "all failed" was never true and
    the workflow stayed green while nothing got scored."""
    attempted = [e for e in evaluations if e.get("decision") != "NOT_EVALUATED"]
    return bool(attempted) and all(e.get("decision") == "ERROR" for e in attempted)


def release_failed_jobs(jobs, evaluations):
    """Un-marks jobs whose evaluation failed at the API so they come back.

    `jobs` and `evaluations` are the same list, index for index. Never
    raises: seen-bookkeeping must not fail a scoring run."""
    failed = [job for job, ev in zip(jobs, evaluations)
              if ev.get("decision") == "ERROR" and ev.get("retry_next_run")]
    if not failed:
        return 0
    try:
        import deduplicator
        removed = deduplicator.forget_jobs(failed, db_path=deduplicator.DB_PATH)
    except Exception as exc:
        print(f"WARNING: could not release failed jobs for retry: {exc}")
        return 0
    if removed:
        print(f"Retry queue: {removed} job(s) whose evaluation failed at the "
              f"API will be picked up again next run.")
    return removed


def _error_record(job, err_msg, retry_next_run=False):
    """No invented score: ERROR entries are excluded from ranking and
    metrics downstream. A fake 55/REVIEW once polluted 8 weeks of data.

    retry_next_run marks failures that were not the posting's fault (the
    API was down or out of credits), so main() can release the job."""
    return {
        "retry_next_run": retry_next_run,
        "score": None,
        "recommendation": "ERROR",
        "hard_blockers": [],
        "insufficient_info": False,
        "language_gap_intermediate": False,
        "key_match_points": [],
        "red_flags": [err_msg[:300]],
        "job": _job_block(job),
        "technical_fit": "Not evaluated",
        "contextual_fit": "Not evaluated",
        "salary_estimate": "Not disclosed",
        "culture_fit": "Not evaluated",
        "concerns": [err_msg[:300]],
        "posting_resolution": job.get("posting_resolution") or {},
        "decision": "ERROR",
        "materials_needed": [],
    }


# Half-width of the re-sampling band around each threshold. 8 is roughly one
# standard deviation of the observed score noise, so a job this close to a
# boundary is genuinely a coin flip on a single sample.
DEFAULT_BORDERLINE_BAND = 8
DEFAULT_BORDERLINE_SAMPLES = 2


def _borderline_band() -> int:
    """Read dynamically, like max_evaluations_per_run, so tests and CI can
    override it via env without re-importing the module."""
    try:
        return int(os.environ.get("BORDERLINE_BAND") or DEFAULT_BORDERLINE_BAND)
    except ValueError:
        return DEFAULT_BORDERLINE_BAND


def _borderline_samples() -> int:
    """Extra opinions to buy for a borderline job. 0 disables the whole
    mechanism -- used by the test suite, and available for a run on a tight
    Kimi budget."""
    try:
        return int(os.environ.get("BORDERLINE_SAMPLES") or DEFAULT_BORDERLINE_SAMPLES)
    except ValueError:
        return DEFAULT_BORDERLINE_SAMPLES


def _is_borderline(score) -> bool:
    """Close enough to a decision boundary that noise could flip the outcome."""
    if _borderline_samples() <= 0:
        return False
    band = _borderline_band()
    return any(abs(score - t) <= band
               for t in (THRESHOLD_APPLY, THRESHOLD_REVIEW))


def _median_of_three(prompt, first_ev, first_score, title, company):
    """Re-scores a borderline job and returns (record, median score).

    The record kept is the sample whose score IS the median, so the reasoning
    the candidate reads always matches the number he is shown -- pairing a
    median score with the first sample's reasoning would be its own quiet lie.
    A failed re-sample is skipped, never fatal: one good score beats none.
    """
    samples = [(first_score, first_ev)]
    for _ in range(_borderline_samples()):
        try:
            again = call_kimi_json(prompt, system=SYSTEM_WITH_OUTCOMES,
                                   max_tokens=1000)
        except Exception as e:
            print(f"  [borderline] re-sample failed ({type(e).__name__}) -- "
                  f"keeping what we have")
            break
        again_score = _sanitize_score(again.get("score"))
        if again_score is not None:
            samples.append((again_score, again))
        time.sleep(1)

    if len(samples) == 1:
        return first_ev, first_score
    samples.sort(key=lambda pair: pair[0])
    median_score, median_ev = samples[len(samples) // 2]
    spread = samples[-1][0] - samples[0][0]
    print(f"  [borderline] {title[:34]} @ {company[:20]}: "
          f"{[s for s, _ in samples]} -> {median_score} (spread {spread})")
    return median_ev, median_score


def evaluate_job(job):
    ensure_full_text_before_scoring(job)
    title = job.get("title", "Unknown")
    company = job.get("company", "Unknown")
    location = job.get("location", "Unknown")
    desc_full = job.get("description", "") or ""
    desc = _excerpt(desc_full)
    # Too short to judge, OR long enough to look complete while actually being
    # a cut-off teaser. Adzuna returns exactly 500 characters for every single
    # posting, and the requirements never survive that cut -- see
    # utils.is_truncated_description for the measurement.
    insufficient_info = (len(desc_full.strip()) < MIN_DESCRIPTION_CHARS
                         or is_truncated_description(desc_full))

    # No usable text: refuse to produce a number, and do not spend the call.
    # A truncated 500-character teaser still carries real signal and IS
    # scored, capped below REVIEW with the reason recorded; an empty card
    # carries none.
    if len(desc_full.strip()) < MIN_DESCRIPTION_CHARS:
        print(f"NOT EVALUATED -> no posting text ({len(desc_full.strip())} chars); "
              f"no score invented, no API call spent")
        return _no_text_record(job, len(desc_full.strip()))

    url = job.get("url", "")

    # Today's date grounds any timeline reasoning (notice period vs start
    # date, posting age) -- without it the model works off its training
    # cutoff and once invented a "start date 16+ months away" blocker for a
    # start 2 months out.
    prompt = (f"Today's date: {date.today().isoformat()}\n"
              f"Job: {title} at {company}\nLocation: {location}\nDesc: {wrap_untrusted(desc)}\nURL: {url}")
    if is_truncated_description(desc_full):
        # Without this the model reads a truncated posting as a complete one.
        # What survives the cut is the pitch ("join our AI innovation lab,
        # bring agentic solutions to production"), which reads as a perfect
        # match; what is lost is "at least 5 years", "B.Sc. required" and
        # every other disqualifier. That is not a hypothetical: it scored the
        # Avaloq posting 82/APPLY blind and 58/SKIP with the full text.
        prompt += ("\n[Pipeline note: the description above is TRUNCATED -- it stops "
                   "mid-sentence and the requirements/qualifications section is missing "
                   "entirely. Judge only what is visible, assume nothing about seniority, "
                   "years of experience or degree requirements, and keep the score "
                   "conservative. Say in `concerns` that the requirements were not visible.]")

    lang_evidence = detect_hard_language_requirement(desc_full)
    if lang_evidence:
        if detect_language_requirement_tier(desc_full) == "hard":
            prompt += (f"\n[Pipeline note: the full posting contains this text, possibly beyond "
                       f"the excerpt above: \"{lang_evidence}\" -- if it is a HARD language "
                       f"requirement beyond English (or beyond {_LEVEL_LABEL}-level German), "
                       f"the auto-SKIP rule applies and it belongs in hard_blockers.]")
        else:
            prompt += (f"\n[Pipeline note: the full posting contains this text, possibly beyond "
                       f"the excerpt above: \"{lang_evidence}\" -- this looks like an "
                       f"INTERMEDIATE language requirement (working proficiency / "
                       f"{_INTERMEDIATE_LABEL}: above his {_LEVEL_LABEL}, below fluent). NOT a "
                       f"hard blocker: set language_requirement='intermediate' and report it "
                       f"as a prominent concern.]")
    prompt += "\nEvaluate."

    # Snapshot BEFORE the call so borderline re-sampling -- three calls for
    # one job -- is charged to that job instead of vanishing.
    _usage_before = kimi_client.usage_snapshot()

    try:
        ev = call_kimi_json(prompt, system=SYSTEM_WITH_OUTCOMES, max_tokens=1000)

        score = _sanitize_score(ev.get("score"))
        # Borderline jobs get a second opinion. Measured 2026-08-23 on one
        # posting, five samples each: the score wanders by up to 20 points
        # between identical calls (55, 55, 55, 35, 45 on the full text). That
        # is not fixable by turning the temperature down -- kimi-k2.6 answers
        # "invalid temperature: only 1 is allowed for this model" -- and it
        # usually does not matter, because all ten samples still agreed on
        # SKIP. It matters only when the score sits on a threshold, where the
        # same job becomes APPLY or REVIEW depending on which sample arrived.
        # So re-sample exactly there, take the median of three, and leave the
        # other ~90% of jobs at one call each.
        # Partial evidence cannot certify an APPLY-band score. A truncated
        # teaser is the marketing intro with the requirements cut off, and
        # the Avaloq posting proved what that is worth: 82 on the teaser, 58
        # on the full text. Capping only the DECISION left an unexplained
        # "85, REVIEW" on the dashboard, which is the question nobody can
        # answer in front of a manager.
        #
        # So the score itself is capped just below the APPLY threshold. The
        # invariant is then true by construction: a score in the APPLY band
        # means the posting was actually read.
        injection_signals = detect_injection(desc_full)
        if (score is not None and score >= THRESHOLD_APPLY
                and (insufficient_info or injection_signals
                     or ev.get("language_requirement") == "intermediate")):
            print(f"  capped {score} -> {THRESHOLD_APPLY - 1}: partial evidence "
                  f"cannot support an APPLY-band score")
            score = THRESHOLD_APPLY - 1

        # Title first: the seniority and central-stack detectors read the
        # title line, and a description that does not repeat the title must
        # not hide a Senior/Lead level from the caps.
        caps_text = f"{title}\n{desc_full}"
        score, calibration_caps = apply_calibration_caps(
            score, caps_text, insufficient_info=insufficient_info)
        if calibration_caps:
            print(f"  calibration caps: {'; '.join(calibration_caps)}")
        if score is not None and _is_borderline(score) and not calibration_caps:
            ev, score = _median_of_three(prompt, ev, score, title, company)
            score, calibration_caps = apply_calibration_caps(
                score, caps_text, insufficient_info=insufficient_info)
        if score is None:
            # A missing/invalid score is an evaluation failure, NOT a silent
            # 50/SKIP -- the old default fabricated exactly the kind of score
            # the no-fake-scores rule exists to prevent.
            msg = f"Model returned no usable score: {ev.get('score')!r}"
            print(f"EVALUATION ERROR -> {msg}")
            log_error(f"{title} @ {company}: {msg}")
            return _error_record(job, f"Evaluation error: {msg}")

        raw_concerns = ev.get("concerns") or []  # 'concerns': null must not propagate None
        if not isinstance(raw_concerns, list):
            raw_concerns = [raw_concerns]
        concerns = [str(c) for c in raw_concerns]
        soft_concerns = [c for c in concerns if not c.startswith("Blocker:")]

        model_blockers = ev.get("hard_blockers")
        if model_blockers is None:
            # Backward compat: a model still on the old contract reports
            # blockers as 'Blocker: '-prefixed concerns.
            model_blockers = [c[len("Blocker:"):].strip() for c in concerns
                              if c.startswith("Blocker:")]
        if not isinstance(model_blockers, list):
            model_blockers = [model_blockers]
        # Spurious 'Blocker: None -- ...' entries are filtered: the model
        # uses the prefix to say there is NO blocker, and taking the prefix
        # literally would SKIP the best jobs (2026-08-17 smoke, scenario 1).
        real_blockers = [b for b in (str(x).strip() for x in model_blockers)
                         if b and not is_spurious_blocker(b)]

        # Intermediate language zone (working proficiency, or a level above
        # his own but below fluent) -> never a blocker, but APPLY is capped
        # at REVIEW so the call stays his (2026-08-17 product decision).
        # Deterministic hard requirements win over the model's label: a
        # model saying "soft" cannot un-block verhandlungssicher German or
        # a mandatory degree read in the full text.
        if detect_language_requirement_tier(desc_full) == "hard" and not any(
                "german" in b.lower() or "deutsch" in b.lower()
                or "language" in b.lower() for b in real_blockers):
            real_blockers.append(lang_evidence or "Hard language requirement")
        degree_gap = detect_mandatory_degree_gap(desc_full)
        if degree_gap and not any("degree" in b.lower()
                                  or "master" in b.lower()
                                  or "bachelor" in b.lower()
                                  for b in real_blockers):
            real_blockers.append(
                f"Mandatory degree without equivalent route: {degree_gap}")
        seniority_gap = detect_seniority_gap(f"{title}\n{desc_full}")
        if seniority_gap and _SENIORITY_RANK[
                seniority_gap.replace(" of", "")] >= 4 and not any(
                "seniority" in b.lower() or seniority_gap in b.lower()
                for b in real_blockers):
            real_blockers.append(
                f"{seniority_gap} seniority above candidate level")
        lang_req = str(ev.get("language_requirement", "") or "").strip().lower()
        if lang_req in ("none", "soft", "intermediate", "hard"):
            language_gap_intermediate = lang_req == "intermediate"
            # Defence in depth: 'hard' in language_requirement must always
            # come with a matching hard_blocker entry.
            if lang_req == "hard" and not real_blockers:
                real_blockers = [lang_evidence or "Hard language requirement flagged by model"]
        else:
            # Field absent/invalid (older model contract): deterministic fallback.
            language_gap_intermediate = detect_language_requirement_tier(desc_full) == "intermediate"
            if language_gap_intermediate:
                soft_concerns.append(
                    f"Intermediate language requirement detected (working proficiency/"
                    f"{_INTERMEDIATE_LABEL}): above his {_LEVEL_LABEL}, below fluent")

        # Concerns always surface, regardless of tier (a real bug used to
        # drop them for APPLY-tier jobs -- exactly where they matter most).
        soft_concerns.extend(f"Calibration cap: {c}" for c in calibration_caps)
        red_flags = [f"Blocker: {b}" for b in real_blockers] + soft_concerns
        if injection_signals:
            red_flags.append(
                "Prompt injection suspected in posting text ("
                + ", ".join(injection_signals)
                + "): capped at REVIEW, human decides")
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
            summary = resolution_summary(job)
            if summary:
                red_flags.append(summary)
        if not red_flags and score < THRESHOLD_REVIEW:
            red_flags = ["Score below threshold"]

        key_match_points = []
        if score >= THRESHOLD_APPLY:
            key_match_points = [ev.get("technical_fit", ""), ev.get("contextual_fit", "")]
            key_match_points = [p for p in key_match_points if p]
        elif score >= THRESHOLD_REVIEW:
            key_match_points = [ev.get("technical_fit", "")]
            key_match_points = [p for p in key_match_points if p]

        # Backfill company/title/location from what the model detected in
        # the description when the caller didn't supply them: this is the
        # same reasoning the model already does for technical_fit/
        # contextual_fit (e.g. it correctly wrote "Zurich area (Oerlikon)"
        # in contextual_fit while the structured `location` field stayed
        # "Unknown" -- manually-added jobs in particular never had any
        # location-extraction logic at all).
        resolved_job = dict(job)
        for field, detected_key in (("company", "detected_company"), ("title", "detected_title"), ("location", "detected_location")):
            if resolved_job.get(field, "Unknown") in ("Unknown", "", None):
                detected = ev.get(detected_key)
                # Not just != "unknown": the model answers with speculation
                # when it cannot tell, and "Unknown (likely Palantir or
                # similar given 'Forward deployed')" was stored as a company
                # name. A guess in a field that reaches a CV is worse than an
                # empty one.
                detected_clean = (detected or "").strip()
                speculative = (detected_clean.lower().startswith("unknown")
                               or "likely" in detected_clean.lower())
                if detected_clean and not speculative:
                    resolved_job[field] = detected.strip()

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
            "job": _job_block(resolved_job),
            "technical_fit": ev.get("technical_fit", ""),
            "contextual_fit": ev.get("contextual_fit", ""),
            "salary_estimate": ev.get("salary_estimate", "Not disclosed"),
            "culture_fit": ev.get("culture_fit", ""),
            "concerns": concerns,
            # What this evaluation actually cost. None when nothing was spent
            # (a mocked call in the suite), so the field is never a row of
            # zeros pretending to be a measurement.
            "usage": kimi_client.usage_since(_usage_before),
            "posting_resolution": job.get("posting_resolution") or {},
        }

        # Decision is ALWAYS derived locally, never trusted verbatim from the
        # model: thresholds on the score + the hard-blocker lock (business
        # rule, no exception) + the low-confidence cap. See utils.py.
        decision = effective_decision(record)
        model_decision = ev.get("decision")
        if model_decision and model_decision != decision:
            print(f"  Note: model said decision={model_decision} but local rules map to "
                  f"{decision} (score={score}, blockers={len(real_blockers)}, "
                  f"insufficient={insufficient_info}); using {decision}.")

        record["recommendation"] = decision
        record["decision"] = decision
        record["materials_needed"] = ["cv"] if decision == "APPLY" else []
        return record
    except Exception as e:
        err_msg = f"{type(e).__name__}: {e}"
        print(f"API ERROR -> decision ERROR (no fake score) | {err_msg[:200]}")
        log_error(f"{title} @ {company}: {err_msg}")
        return _error_record(job, f"API error: {err_msg}",
                             retry_next_run=is_retryable_api_failure(err_msg))


def append_history(evaluations):
    """Appends this run's evaluations to data/history/evaluations_YYYYMMDD.json
    so the full evaluation history survives (job_evaluations_latest.json is
    overwritten every run and digests only keep the top 5)."""
    try:
        os.makedirs(HISTORY_DIR, exist_ok=True)
        path = os.path.join(HISTORY_DIR, f"evaluations_{datetime.now(timezone.utc).strftime('%Y%m%d')}.json")
        existing = []
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    existing = json.load(f)
            except (json.JSONDecodeError, IOError):
                existing = []
        run_ts = datetime.now(timezone.utc).isoformat()
        for ev in evaluations:
            entry = dict(ev)
            entry["evaluated_at"] = run_ts
            existing.append(entry)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(existing, f, ensure_ascii=False, indent=2)
        print(f"History: {len(evaluations)} evaluations appended to {path}")
    except OSError as e:
        print(f"WARNING: could not write history: {e}")


def main():
    if PROFILE_IS_FALLBACK:
        # Scoring the whole run against a generic profile would silently
        # distort every score -- fail loud instead (usually means the
        # CANDIDATE_PROFILE_B64 secret was not restored in CI).
        print("FATAL: config/candidate_profile.json missing/invalid. "
              "Refusing to evaluate with the generic fallback profile.")
        sys.exit(1)

    os.makedirs("digests", exist_ok=True)
    def _no_jobs():
        """Nothing to score: say so, and make the rest of the pipeline agree.

        job_evaluations_latest.json is what the digest and the document
        generator read. Leaving the PREVIOUS run's evaluations in a file
        called "latest" makes a quiet day indistinguishable from a busy one:
        on 2026-08-24 a run with zero new jobs re-sent the previous run's top
        five stamped with the new timestamp, and the quiet-day heartbeat --
        which exists precisely for that case -- never fired, because
        total_evaluated was 5 rather than 0. It would also have re-generated
        and re-announced documents for yesterday's APPLY jobs.

        Writing an empty list is the honest state, and it is what makes the
        heartbeat reachable.
        """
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

    if len(jobs) > MAX_EVALUATIONS_PER_RUN:
        print(f"Cost guard: {len(jobs)} jobs found, capping at {MAX_EVALUATIONS_PER_RUN} "
              f"(set MAX_EVALUATIONS_PER_RUN to change).")
        jobs = jobs[:MAX_EVALUATIONS_PER_RUN]

    print(f"Loaded {len(jobs)} jobs. 1 by 1 with 2s delay...\n")
    evaluations = []
    for i, job in enumerate(jobs, 1):
        title = job.get("title", "Unknown")[:50]
        print(f"[{i}/{len(jobs)}] {title}...", end=" ", flush=True)
        ev = evaluate_job(job)
        evaluations.append(ev)
        print(f"score={ev.get('score','?')} ({ev.get('decision','?')})")
        if i < len(jobs):
            time.sleep(2)

    scored = [e for e in evaluations if e.get("score") is not None]
    errors = [e for e in evaluations if e.get("decision") == "ERROR"]
    apply_ = [e for e in scored if e["score"] >= THRESHOLD_APPLY]
    review = [e for e in scored if THRESHOLD_REVIEW <= e["score"] < THRESHOLD_APPLY]
    skip = [e for e in scored if e["score"] < THRESHOLD_REVIEW]

    blind = [e for e in evaluations if e.get("insufficient_info")]

    print(f"\n{'='*50}")
    print(f"DONE: {len(evaluations)} jobs | APPLY: {len(apply_)} | REVIEW: {len(review)} | "
          f"SKIP: {len(skip)} | ERROR: {len(errors)}")
    if blind:
        # Visible on purpose: a title-only job can never reach APPLY (the
        # low-confidence cap), so a high blind ratio means the run mostly
        # burned LLM calls on postings it could not really judge. If this
        # stays high, agents/description_enricher.py is not finding matches.
        print(f"Scored on the title alone (no description): {len(blind)}/{len(evaluations)} "
              f"-- these are capped below REVIEW by design.")
    print(f"{'='*50}")
    with open("digests/job_evaluations_latest.json", "w", encoding="utf-8") as f:
        json.dump(evaluations, f, ensure_ascii=False, indent=2)

    append_history(evaluations)

    # Close the score -> outcome loop: APPLY-tier evaluations are recorded in
    # the tracker as 'recommended' (not 'sent' -- only the user's manual action
    # promotes). Future runs read the outcomes back via load_outcome_calibration.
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

    release_failed_jobs(jobs, evaluations)

    # Fail loud: if EVERY evaluation that called the API failed, the LLM
    # provider is down or the account has no credits -- a green "0 APPLY"
    # run hides outages.
    if all_attempted_failed(evaluations):
        print(f"FATAL: all {len(errors)} attempted evaluations failed. "
              f"Check KIMI_API_KEY / KIMI_BASE_URL and account balance.")
        sys.exit(1)


if __name__ == "__main__":
    main()
