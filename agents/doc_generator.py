import os, sys, json, re, textwrap, time, html
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from utils import load_json, save_json, ensure_dir, now_iso, effective_decision
from kimi_client import KimiClient
from gdrive_uploader import upload_cv_cl, GDRIVE_AVAILABLE as GDRIVE_UPLOADER_AVAILABLE
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from email_notifier import send_email, claims_review_html
import claim_verifier
import document_gate
import fact_base
from approval_gate import ApprovalGate, file_hash
from private_storage import PrivateStorage

KIMI_TIMEOUT = 30
# Written by main(), read by agents/email_notifier.py so the daily digest
# can announce and attach whatever was generated this run.
DOCS_MANIFEST = os.path.join("digests", "generated_docs_latest.json")

# What gets DELIVERED to the candidate, as opposed to what gets generated.
# He asked for .docx only (2026-08-24): the PDF is the copy an employer
# receives, but the one he opens is the one he needs to correct, and the
# system will not always be right. Both formats are still generated and both
# still go to Drive, so the send-ready PDF is one click away when he wants
# it. Set DELIVER_FORMATS to ".pdf,.docx" to get both attached again.
DELIVER_FORMATS = tuple(
    f.strip().lower() for f in os.environ.get("DELIVER_FORMATS", ".docx").split(",")
    if f.strip())

# The claim check is a blocking gate, not advice. CLAIM_CHECK=0 no longer
# delivers unchecked documents: it blocks generation at the document gate
# (src/document_gate.py) with an open question for the human.
CLAIM_CHECK = os.environ.get("CLAIM_CHECK", "1").strip() != "0"


def _job_facts(profile, title, description):
    """The verified facts for THIS job: pinned backbone + the facts BM25
    ranks highest against the posting (agents/fact_base.py). The draft
    prompts get these, with their ids, and nothing else about him."""
    return fact_base.build(profile).for_job(title, description)


def _facts_section(facts):
    return (
        "\nVerified facts about him -- the ONLY facts you may use. The [ids] "
        "are for the review that checks your draft; never print them:\n"
        + fact_base.format_facts(facts) + "\n")


def _generate_summary(client, profile, title, company, description, facts=None):
    role = profile.get("role", "")
    if facts is None:
        facts = _job_facts(profile, title, description)
    prompt = (
        f"Candidate: {profile['name']} -- {role}.\n"
        + (f"Seeking: {profile['target_role']}\n" if profile.get("target_role") else "")
        # Bullets, not just job titles. Starved of material this produced
        # keyword soup ("Skilled in Python, SQL, REST APIs") rather than a
        # summary that knows anything -- the same failure that made the cover
        # letter invent a mechanism it had not been given. The bullets now
        # arrive as retrieved, citable facts (his own words included).
        + _facts_section(facts)
        + f"\nJob to tailor for: {title} at {company}.\n"
        f"Description: {_clip(description, 1500)}\n\n"
        "Write the Profile Summary that sits at the top of his CV: 3-4 sentences, "
        "at most 70 words, showing why THIS job fits what he already does.\n\n"
        f'HARD RULE: his job title is exactly "{role}", and it is printed directly '
        "above this summary on the same page. Never restate it differently, never "
        "drop a word from it, and never describe him as something else -- not as a "
        '"Software Developer" for a software role, not as a "Data Engineer" for a '
        "data role. A summary that renames him contradicts the line above it and "
        "reads as a template nobody checked. Write about what he DOES and where he "
        "is heading; if the role must be named, use that exact string.\n\n"
        "Same voice as the rest of his documents: concrete rather than adjectival, "
        'a named system or a number rather than "skilled in". No keyword lists, no '
        "filler (passionate, proven track record, results-driven).\n\n"
        f'NEVER name the employer being applied to ("{company}"). This paragraph '
        "sits on a CV, not a cover letter: a summary that says \"seeking the X "
        "internship\" makes the document single-use, and if the wrong file is "
        "attached it tells a reader he wants to work somewhere else. The letter "
        "already argues for this specific job. Point at the KIND of work instead.\n\n"
        "Quote his metrics exactly as written above, including any hedge. "
        '"reducing manual data entry by ~40%" must not become "automated 40% of '
        'manual data entry" -- that is a different claim, and he has to defend '
        "the number he prints in an interview.\n\n"
        "Prefer finished work to work in progress. A migration still under way is "
        "a task, not a capability, and it competes for words with what actually "
        "distinguishes him.\n\n"
        "Use only facts given above; invent nothing. Return ONLY the summary text."
    )
    r = client.chat(
        [{"role": "user", "content": prompt}],
        max_tokens=200,
        response_format={"type": "text"},
    )
    if r is None:
        # Fallback derived from the profile: the old literal described a
        # "Data Analyst ... JavaScript, Power BI, NetSuite", which stopped
        # being true when the positioning changed, and it goes into a PDF
        # sent to employers.
        return (profile.get("summary")
                or f"{profile.get('role', '')}. "
                   f"Skills: {', '.join(profile.get('skills', {}).get('technical_default', [])[:8])}.")
    return r.strip()

def _clip(text: str, limit: int) -> str:
    """Truncates while KEEPING the paragraph breaks. textwrap.shorten collapses
    all whitespace, which is fine for a job description and exactly wrong for
    anything the model is asked to imitate the rhythm of."""
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "..."


def _load_text_model(path: str) -> str:
    """Reads an optional plain-text style model (config/cv_model.txt,
    config/cover_letter_model.txt). These are restored in CI from the
    CV_MODEL_B64 / CL_MODEL_B64 secrets and were, until now, never read by
    any code path."""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _generate_cover_letter(client, profile, title, company, location, description, score,
                           facts=None):
    job_desc = textwrap.shorten(description, width=600, placeholder="...")
    if facts is None:
        facts = _job_facts(profile, title, description)

    # Every fact below comes from the profile. Nothing about the candidate is
    # hardcoded here: the languages line used to read "DE (A2, learning)" as
    # a literal, so the moment he reaches B1 the CV would say B1 while every
    # cover letter for the same job still said A2 -- and this is text sent to
    # employers. Same reason the relocation sentence is now conditional.
    target = profile.get("target_role", "")
    # The BULLETS, not just the titles. The prompt asks for a concrete example
    # of how he works, ideally one where he audited himself, and used to hand
    # over nothing but a project NAME to build it from. The model duly invented
    # the details: "a guardrail firing too late in the sequence", "rebuilt the
    # threshold layer", "re-ran the validation set". None of that happened, and
    # all of it went into a letter he would have to defend in an interview.
    # Forbidding invention cannot work while the facts are withheld, and the
    # true story is right here in the profile: an ad buried its "fluent German
    # required" clause past the excerpt window and scored 96/100. That is
    # better than anything the model made up.
    #
    # Since 2026-12-08 those facts arrive from the fact base
    # (agents/fact_base.py): the pinned backbone plus the facts retrieved
    # for this posting, each with an id, and the draft is then checked claim
    # by claim (agents/claim_verifier.py). Project bullets, experience,
    # skills, languages and the relocation date are all facts there.

    # Optional voice reference: config/cover_letter_model.txt, restored in CI
    # from the CL_MODEL_B64 secret. It was being restored and then ignored by
    # every code path -- now it steers the tone.
    model_letter = _load_text_model("config/cover_letter_model.txt")

    prompt = (
        f"Candidate: {profile['name']} ({profile.get('role', '')})\n"
        f"Address: {profile.get('address', '')}\n"
        f"LinkedIn: {profile.get('linkedin', '')}\n"
        + (f"Seeking: {target}\n" if target else "")
        + _facts_section(facts)
        + "Use THESE facts for any project example, and never invent a mechanism, "
        "bug or fix that is not written in them.\n"
        + f"\nJob to apply: {title} at {company} ({location or 'Switzerland'})\n"
        f"Description: {job_desc}\n"
        f"Evaluation score: {score}/100\n\n"
        "Write a cover letter in English, five or six short paragraphs.\n\n"
        "Open with the story, never with an application sentence. Find the "
        "candidate's own story in the facts above (the summary fact is usually where it "
        "lives): the path that led them to this work. That belongs in the FIRST "
        "paragraph. It is the image that makes a recruiter stop reading job boards for a "
        "second, and it is what makes the move into this role read as deliberate rather "
        "than random. Do not demote it to a caveat further down. If the facts hold no "
        "such story, open with the most concrete thing the candidate built.\n\n"
        "Then carry the path forward as a journey into what he does now, and why that "
        "points at THIS role -- use the 'Seeking' line for direction, not his current "
        "job title. Somewhere include a concrete example of HOW he works, preferably one "
        "where he audited his own work and found his own mistake. Close by asking for "
        "one specific thing.\n\n"
        "Voice:\n"
        "- Vary the rhythm. Long sentences carry the story, short ones land the point.\n"
        "- Contractions are fine. It should sound like a person talking, not a form.\n"
        "- Prefer a named system or a number to any adjective.\n\n"
        "Never write, in any wording:\n"
        "- an opening of the shape \"I am applying for the X role at Y\" or \"I am writing "
        "to express my interest\", and never the phrase \"What draws me to it is\";\n"
        "- a chronological roll-call of jobs (\"I work today as... Before that... "
        "Earlier...\"). That cadence is the clearest tell of a machine reading a CV out "
        "loud. Weave the experience into the narrative instead;\n"
        "- filler that signals a machine: passionate, excited to, thrilled, leverage, "
        "align with, deep dive, fast-paced, I believe my skills, perfect fit, proven "
        "track record, hit the ground running.\n\n"
        "Mention the language situation only if the posting raises it, and state it "
        "exactly as the Languages fact above says -- never upgrade it.\n\n"
        "Rules: no invented facts, employers, dates, metrics or technologies -- use ONLY "
        "what is above. This includes TECHNICAL DETAIL: describe his own projects only in "
        "the terms given, and never invent a specific mechanism, bug or fix to make the "
        "story land better. He has to defend every sentence in an interview. "
        "No addresses, dates or signatures in the body. No em dashes, and no en dashes "
        "either: write a plain hyphen, a comma, or restructure the sentence. "
        "Return ONLY the letter body, starting at the first paragraph."
    )
    if model_letter:
        prompt += (
            "\n\nReference letter previously written by the candidate. Match its voice, "
            "rhythm and paragraph shape. Do NOT copy its sentences or reuse its "
            "company-specific details:\n---\n"
            # NOT textwrap.shorten: that collapses every newline into a space,
            # so the reference used to arrive as one run-on block -- the model
            # was told to match a rhythm that had just been erased.
            + _clip(model_letter, 3200)
            + "\n---"
        )
    r = client.chat(
        [{"role": "user", "content": prompt}],
        max_tokens=800,
        response_format={"type": "text"},
    )
    if r is None:
        # Offline fallback, used when the LLM call fails. It used to be a
        # fully written letter with facts baked in ("relocated in April
        # 2025", "German (A2 level)", "JavaScript, Power BI") that drifted
        # out of date the moment the CV changed -- and this text goes to
        # employers. It now says only what the profile says, and says less.
        # It also opened with "I am writing to apply for the X role at Y",
        # which is the single sentence the letter is supposed to avoid. The
        # profile summary already starts with the story in his own voice, so
        # the fallback leads with that and adds as little of its own as it can.
        top_experience = (profile.get("experience") or [{}])[0]
        employer = str(top_experience.get("company", "")).split("--")[0].strip()
        r = (
            "Dear Hiring Manager,\n\n"
            + (f"{profile.get('summary', '')}\n\n" if profile.get("summary") else "")
            + (f"That is the work I do today as {top_experience.get('title', '')}"
               + (f" at {employer}" if employer else "") + ", and it is why "
               f"{title} at {company} caught my attention.\n\n"
               if top_experience.get("title") else "")
            + (f"Languages: {profile.get('languages', '')}.\n\n"
               if profile.get("languages") else "")
            + "I would welcome a conversation about what your team is building and "
            "where I could contribute. My project work is on GitHub"
            + (f" at {profile.get('github', '')}" if profile.get("github") else "")
            + f".\n\nKind regards,\n{profile.get('name', '')}"
        )
    return r.strip()

def _order_skills_for_job(skills, description):
    """Puts the skills the posting actually asks for first.

    Reordering only: nothing is added, nothing is dropped, nothing is
    reworded. A recruiter reads the first line of SKILLS and stops, so
    leading with the stack the job names is worth real money -- and unlike
    rewriting experience bullets, it cannot introduce a claim he would have
    to defend.

    Matching is plain case-insensitive containment rather than a regex: skill
    names here are multi-character and concrete ("Docker", "GitHub Actions"),
    and a clever pattern is not worth the risk of a wrong match in a document
    sent to an employer.
    """
    text = str(description or "").lower()
    if not text:
        return list(skills)
    wanted, rest = [], []
    for skill in skills:
        name = str(skill).strip()
        # Two characters minimum: a one-letter "skill" would match anything.
        (wanted if len(name) >= 2 and name.lower() in text else rest).append(skill)
    return wanted + rest


def _format_employer(company: str) -> str:
    """"Name -- what it is" becomes "Name (what it is)".

    The profile stores the descriptor after a "--" separator, which
    job_evaluator splits on to get the bare company name. Rendering it
    verbatim put TWO "--" on one CV line:

        AI Software Engineer Intern -- Example Agency -- Swiss-based digital
        agency, DACH market | 06.2026 - Present

    where the structural separator and the descriptor separator are the same
    token, so a reader cannot tell which is which. Parentheses make the
    descriptor visibly subordinate, which is what it is -- and the descriptor
    earns its place: an unknown employer name needs its descriptor.
    """
    name, _, descriptor = str(company or "").partition("--")
    name = name.strip()
    descriptor = descriptor.strip()
    return f"{name} ({descriptor})" if descriptor else name


def _role_keywords(title):
    title_lower = title.lower()
    if any(k in title_lower for k in ["data", "analyst", "business intelligence", "bi"]):
        return "data_focused"
    if any(k in title_lower for k in ["ai", "ml", "machine learning", "nlp"]):
        return "ai_focused"
    return "default"

# Import FPDF2
try:
    from fpdf import FPDF
    from fpdf.enums import XPos, YPos
    FPDF_AVAILABLE = True
except Exception:
    FPDF_AVAILABLE = False
    print("WARNING: fpdf2 not available; PDF generation disabled. Install: pip install fpdf2>=2.8.0")

# python-docx: the EDITABLE copy of the same two documents. The PDF is what
# gets sent -- fixed layout, nobody edits it by accident -- but the model will
# occasionally write a sentence the candidate wants to change, and he should
# not have to retype a letter to fix one line. Same content, same order.
try:
    import docx
    from docx.shared import Inches, Pt
    DOCX_AVAILABLE = True
except Exception:
    DOCX_AVAILABLE = False
    print("WARNING: python-docx not available; editable copies disabled.")

# Characters the model reaches for that Latin-1 cannot represent. Order
# matters: these are substituted BEFORE the encode, because "ignore" DELETES
# whatever it cannot map. That bug was live and visible in a letter that went
# to an employer: every em dash became a double space, leaving six holes
# mid-sentence ("LLM APIs  Claude, Kimi  and ship them"). The replace() calls
# that were meant to prevent it ran AFTER the encode had already dropped the
# character, so they were dead code.
_PDF_SUBSTITUTIONS = {
    "\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"',
    "\u2013": "-", "\u2014": "-", "\u2212": "-",
    "\u2026": "...", "\u00a0": " ", "\u2022": "-", "\u2192": "->",
    "\u20ac": "EUR", "\u2122": "(TM)",
}


def _safe_text(text):
    """Makes text safe for the Latin-1-only PDF core fonts.

    Substitutes first, then drops whatever is still unrepresentable (emoji,
    other scripts), so nothing the model routinely writes vanishes silently
    from a document that goes to an employer.
    """
    if not text:
        return ""
    for bad, good in _PDF_SUBSTITUTIONS.items():
        text = text.replace(bad, good)
    return text.encode("latin-1", "ignore").decode("latin-1")

def _docx_heading(document, text):
    """Section heading, matching the PDF's bold 11pt block headings."""
    para = document.add_paragraph()
    run = para.add_run(text)
    run.bold = True
    run.font.size = Pt(11)
    para.paragraph_format.space_after = Pt(2)
    return para


def _docx_body(document, text, size=10, bold=False, space_after=2):
    para = document.add_paragraph()
    run = para.add_run(text)
    run.bold = bold
    run.font.size = Pt(size)
    para.paragraph_format.space_after = Pt(space_after)
    return para


def cv_docx(profile, job, summary, path):
    """The CV as an editable .docx. Mirrors cv_pdf section for section.

    No _safe_text here: .docx is UTF-8, so the em dashes and accents that the
    PDF's Latin-1 core fonts cannot represent survive intact. That is a
    feature of the editable copy, not an oversight.
    """
    if not DOCX_AVAILABLE:
        raise RuntimeError("python-docx is not installed")
    d = docx.Document()
    for section in d.sections:
        section.top_margin = section.bottom_margin = Inches(0.5)
        section.left_margin = section.right_margin = Inches(0.6)

    _docx_body(d, profile["name"], size=16, bold=True, space_after=0)
    for line in (f"{profile.get('role', '')} | {profile.get('location', '')}",
                 f"{profile.get('phone', '')} | {profile.get('email', '')} | {profile.get('linkedin', '')}",
                 f"Permit: {profile.get('permit', '')} | Notice: {profile.get('notice_period', '')}"):
        _docx_body(d, line, space_after=0)

    photo = profile.get("photo_path", "")
    if photo and os.path.exists(photo):
        try:
            d.add_picture(photo, width=Inches(1.4))
        except Exception:
            pass

    _docx_heading(d, "PROFILE SUMMARY")
    _docx_body(d, summary)

    role_key = _role_keywords(job.get("title", ""))
    skill_key = (f"technical_{role_key}" if f"technical_{role_key}" in profile["skills"]
                 else "technical_default")
    tech_skills = profile["skills"].get(skill_key, profile["skills"]["technical_default"])
    # Lead with what the posting actually asks for. Reordering only.
    tech_skills = _order_skills_for_job(tech_skills, job.get("description", ""))
    _docx_heading(d, "SKILLS")
    _docx_body(d, "Technical: " + ", ".join(tech_skills)
               + " | Communication: " + ", ".join(profile["skills"].get("communication", []))
               + " | Certifications: " + ", ".join(profile["skills"].get("certifications", [])))

    _docx_heading(d, "EXPERIENCE")
    for exp in profile["experience"]:
        _docx_body(d, f"{exp['title']} - {_format_employer(exp['company'])} | {exp['period']}",
                   bold=True, space_after=0)
        for b in exp["bullets"]:
            bullet = d.add_paragraph(b, style="List Bullet")
            bullet.paragraph_format.space_after = Pt(0)
            for run in bullet.runs:
                run.font.size = Pt(10)

    projects = profile.get("projects") or []
    if projects:
        _docx_heading(d, "PROJECTS")
        for pr in projects[:2]:
            heading = pr.get("title", "")
            if pr.get("url"):
                heading = f"{heading} - {pr['url']}"
            _docx_body(d, heading, bold=True, space_after=0)
            for b in pr.get("bullets", []):
                bullet = d.add_paragraph(b, style="List Bullet")
                bullet.paragraph_format.space_after = Pt(0)
                for run in bullet.runs:
                    run.font.size = Pt(10)

    _docx_heading(d, "EDUCATION")
    for edu in profile["education"]:
        _docx_body(d, f"{edu['degree']} | {edu['institution']} | {edu['period']}", space_after=0)

    _docx_heading(d, "LANGUAGES")
    _docx_body(d, profile.get("languages", ""))

    # Omitted entirely when empty, exactly like the PDF: a dangling heading
    # with nothing under it looks like a mistake on a CV sent to an employer.
    if str(profile.get("hobbies", "")).strip():
        _docx_heading(d, "HOBBIES & INTERESTS")
        _docx_body(d, profile["hobbies"])

    d.save(path)


def cl_docx(profile, letter, title, company, location, path):
    """The cover letter as an editable .docx. Mirrors cl_pdf."""
    if not DOCX_AVAILABLE:
        raise RuntimeError("python-docx is not installed")
    d = docx.Document()
    for section in d.sections:
        section.top_margin = section.bottom_margin = Inches(0.8)
        section.left_margin = section.right_margin = Inches(0.9)

    _docx_body(d, now_iso().split("T")[0], space_after=8)
    for line in (profile["name"], profile["address"], profile["phone"],
                 profile["email"], profile["linkedin"]):
        _docx_body(d, line, space_after=0)
    _docx_body(d, "", space_after=6)
    _docx_body(d, company, space_after=0)
    _docx_body(d, location or "Switzerland", space_after=10)

    _docx_body(d, f"Re: Application for {title}", size=11, bold=True, space_after=8)

    for para in letter.split("\n\n"):
        para = para.strip()
        if para:
            _docx_body(d, para, size=11, space_after=8)

    _docx_body(d, "Kind regards,", size=11, space_after=0)
    _docx_body(d, profile["name"], size=11)
    d.save(path)


def cv_pdf(profile, job, summary, path):
    if not FPDF_AVAILABLE:
        raise RuntimeError("fpdf2 is not installed")
    pdf = FPDF()
    # Was auto=False: anything past the bottom of page 1 was silently dropped,
    # and this profile has four roles with bullets. A CV that loses its last
    # section without telling anyone is worse than a two-page CV.
    pdf.set_auto_page_break(auto=True, margin=12)
    pdf.add_page()
    m = 10
    pdf.set_margins(m, m, m)
    w = 210 - 2*m

    # Header with photo. The image occupies x=165..200, so the header text is
    # given a reduced width instead of the full page: it used to run under the
    # photo, and the profile summary started before the image ended.
    photo_w = 0
    if os.path.exists(profile.get("photo_path", "")):
        try:
            pdf.image(profile["photo_path"], x=165, y=10, w=35)
            photo_w = 40
        except Exception:
            photo_w = 0
    header_w = w - photo_w

    pdf.set_font("Helvetica", "B", 16)
    pdf.multi_cell(header_w, 8, _safe_text(profile["name"]), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font("Helvetica", "", 10)
    for line in (f"{profile.get('role', '')} | {profile.get('location', '')}",
                 f"{profile.get('phone', '')} | {profile.get('email', '')} | {profile.get('linkedin', '')}",
                 f"Permit: {profile.get('permit', '')} | Notice: {profile.get('notice_period', '')}"):
        pdf.multi_cell(header_w, 5, _safe_text(line), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    # Clear the photo before the first full-width block.
    if photo_w:
        pdf.set_y(max(pdf.get_y(), 10 + 35 * 5 / 4 + 3))
    pdf.ln(3)

    # AI-tailored summary
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(0, 6, "PROFILE SUMMARY", ln=True)
    pdf.set_font("Helvetica", "", 10)
    pdf.multi_cell(w, 5, _safe_text(summary), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(2)

    # Skills
    role_key = _role_keywords(job.get("title", ""))
    skill_key = f"technical_{role_key}" if f"technical_{role_key}" in profile["skills"] else "technical_default"
    tech_skills = profile["skills"].get(skill_key, profile["skills"]["technical_default"])
    # Lead with what the posting actually asks for. Reordering only.
    tech_skills = _order_skills_for_job(tech_skills, job.get("description", ""))
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(0, 6, "SKILLS", ln=True)
    pdf.set_font("Helvetica", "", 10)
    pdf.multi_cell(w, 5, _safe_text(
        "Technical: " + ", ".join(tech_skills) +
        " | Communication: " + ", ".join(profile["skills"].get("communication", [])) +
        " | Certifications: " + ", ".join(profile["skills"].get("certifications", []))
    ), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(2)

    # Experience
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(0, 6, "EXPERIENCE", ln=True)
    pdf.set_font("Helvetica", "", 10)
    for exp in profile["experience"]:
        pdf.set_font("Helvetica", "B", 10)
        # multi_cell, not cell: cell() clips at the right margin, and these
        # lines are long ("Business Process & NetSuite Intern -- Gestora de
        # Inteligencia de Credito S.A. -- credit-intelligence bureau | ...").
        pdf.multi_cell(w, 5, _safe_text(
            f"{exp['title']} - {_format_employer(exp['company'])} | {exp['period']}"),
                       new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_font("Helvetica", "", 10)
        for b in exp["bullets"]:
            pdf.multi_cell(w, 4, _safe_text("  -- " + b), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.ln(1)
    pdf.ln(1)

    # Projects. The profile has carried this section since the beginning and
    # only the cover letter ever read it, so the CV silently omitted the
    # strongest evidence on it: an unattended production system the candidate
    # audited and corrected himself. For someone moving into engineering from
    # another field, that is what the job titles cannot say.
    #
    # Placed after EXPERIENCE, not before it: his current role is the relevant
    # technical one, and pushing it down the page to lead with a side project
    # reads as having no job.
    projects = profile.get("projects") or []
    if projects:
        pdf.set_font("Helvetica", "B", 11)
        pdf.cell(0, 6, "PROJECTS", ln=True)
        for pr in projects[:2]:
            pdf.set_font("Helvetica", "B", 10)
            heading = pr.get("title", "")
            if pr.get("url"):
                heading = f"{heading} -- {pr['url']}"
            pdf.multi_cell(w, 5, _safe_text(heading), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.set_font("Helvetica", "", 10)
            for b in pr.get("bullets", []):
                pdf.multi_cell(w, 4, _safe_text("  -- " + b),
                               new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.ln(1)
        pdf.ln(1)

    # Education
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(0, 6, "EDUCATION", ln=True)
    pdf.set_font("Helvetica", "", 10)
    for edu in profile["education"]:
        pdf.multi_cell(w, 5, _safe_text(f"{edu['degree']} | {edu['institution']} | {edu['period']}"),
                       new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(2)

    # Languages
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(0, 6, "LANGUAGES", ln=True)
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 5, _safe_text(profile.get("languages", "")), ln=True)
    pdf.ln(2)

    # Hobbies -- omitted entirely when empty, rather than leaving a dangling
    # heading with nothing under it on a CV sent to an employer.
    if str(profile.get("hobbies", "")).strip():
        pdf.set_font("Helvetica", "B", 11)
        pdf.cell(0, 6, "HOBBIES & INTERESTS", ln=True)
        pdf.set_font("Helvetica", "", 10)
        pdf.multi_cell(w, 5, _safe_text(profile["hobbies"]), new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    pdf.output(path)

def cl_pdf(profile, letter, title, company, location, path):
    if not FPDF_AVAILABLE:
        raise RuntimeError("fpdf2 is not installed")
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    m = 15
    pdf.set_margins(m, m, m)
    w = 210 - 2*m

    # Date + addresses
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 5, now_iso().split("T")[0], ln=True)
    pdf.ln(4)
    pdf.multi_cell(w, 5, _safe_text(f"{profile['name']}\n{profile['address']}\n{profile['phone']}\n{profile['email']}\n{profile['linkedin']}"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(3)
    pdf.multi_cell(w, 5, _safe_text(f"{company}\n{location or 'Switzerland'}"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(5)

    # Subject
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(0, 6, _safe_text(f"Re: Application for {title}"), ln=True)
    pdf.ln(3)

    # Body
    pdf.set_font("Helvetica", "", 11)
    for para in letter.split("\n\n"):
        para = para.strip()
        if para:
            pdf.multi_cell(w, 6, _safe_text(para), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.ln(2)

    # Signature
    pdf.ln(4)
    pdf.cell(0, 6, _safe_text("Kind regards,"), ln=True)
    pdf.ln(1)
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(0, 6, _safe_text(profile["name"]), ln=True)

    pdf.output(path)

def _email_docs_to_candidate(folder, title, company, score, paths):
    """Mails the generated CV/CL to the candidate.

    Why this exists: the repo is public, so the PDFs can be neither committed
    nor uploaded as an Actions artifact (they carry full name, phone, personal
    e-mail, LinkedIn, permit status and photo), and the Google Drive upload
    fails with "Service Accounts do not have storage quota" until
    GDRIVE_REFRESH_TOKEN_B64 is set. Without this the documents live only on
    the runner and die with it. Recipient is always GMAIL_RECIPIENT -- the
    candidate -- never a recruiter.
    """
    sender = os.environ.get("GMAIL_SENDER")
    password = os.environ.get("GMAIL_APP_PASSWORD")
    recipient = os.environ.get("GMAIL_RECIPIENT")
    if not (sender and password and recipient):
        print("  [mail] GMAIL_* not configured -- CV/CL not mailed (they live only on this machine)")
        return False

    body = (
        f"<p>Tailored application materials for <b>{html.escape(str(title))}</b> "
        f"at <b>{html.escape(str(company))}</b> (match {html.escape(str(score))}).</p>"
        "<p>Attached: CV and cover letter. Review them before sending anything: "
        "nothing has been submitted to the employer.</p>"
        + claims_review_html(folder)
    )
    # The subject is a mail HEADER, and title/company are scraped from
    # third-party job alerts: a newline in either would inject headers.
    # Collapse whitespace and cap the length.
    subject = " ".join(f"[Job Hunt] CV + cover letter: {title} @ {company}".split())[:180]
    ok = send_email(recipient, subject, body, sender, password, attachments=paths)
    print(f"  [mail] {'Sent to candidate' if ok else 'Send FAILED'}: {len(paths)} file(s)")
    return ok


def _review_claims(client, fb, summary, letter, job_text):
    """Runs the claim verifier over the CV summary and the letter together.

    Returns what goes into ai_summary.json (gitignored, never committed):
    status checked|incomplete|off|skipped, the claims to confirm with the
    reason each was flagged, and the decision log. Anything but a finished
    check with zero flags blocks the documents at the document gate; an
    incomplete review is never presented as a clean one and never
    delivered.

    Only COUNTS are printed: CI logs of this repo are public, and a claim
    is a sentence about the candidate."""
    if not CLAIM_CHECK:
        return {"status": "off"}
    if not hasattr(client, "chat_completion") or not len(fb):
        return {"status": "skipped"}
    draft = f"CV PROFILE SUMMARY:\n{summary}\n\nCOVER LETTER:\n{letter}"
    try:
        r = claim_verifier.verify_draft(client, draft, fb, job_text=job_text)
    except Exception as e:
        print(f"  [claims] Check failed (documents kept): {type(e).__name__}")
        return {"status": "incomplete", "error": f"{type(e).__name__}: {e}"[:300],
                "to_confirm": [], "claims": 0}
    review = {"status": r["status"],
              "claims": len(r["claims"]),
              "fact_ids": sorted({fid for c in r["claims"]
                                  if c["verdict"] == "supported"
                                  for fid in c.get("fact_ids") or []}),
              "claims_detail": r["claims"],
              "to_confirm": [{"claim": c["claim"], "reason": c["reason"], "rail": c["rail"]}
                             for c in r["to_confirm"]],
              "error": r["error"],
              "iterations": r["iterations"],
              "usage": r["usage"],
              "log": r["log"]}
    print(f"  [claims] {review['status']}: {review['claims']} claim(s), "
          f"{len(review['to_confirm'])} to confirm, {r['iterations']} call(s)")
    return review


def _job_id(ev, job, safe_name):
    return str(job.get("id") or ev.get("job_id") or safe_name)


def _clear_rendered(folder):
    """Remove rendered documents and draft copies from a folder.

    A blocked draft must not leave yesterday's verified files behind for
    the manifest or the digest to deliver by accident."""
    for name in os.listdir(folder):
        if name.lower().endswith((".pdf", ".docx")) or name in (
                "ai_summary.json", "verification.json"):
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                pass


def _write_blocked(folder, gate, review, score, job_id):
    """Record a blocked draft for the human decision: questions and
    violations, counts and hashes. The draft text is not stored or
    delivered, and no document is rendered."""
    _clear_rendered(folder)
    save_json(os.path.join(folder, "document_gate.json"), {
        "status": "blocked",
        "score": score,
        "job_id": job_id,
        "draft_sha256": gate["draft_sha256"],
        "claims": gate["claims"],
        "to_confirm": gate["to_confirm"],
        "fact_ids": gate["fact_ids"],
        "violations": gate["violations"],
        "questions": gate["questions"],
        "claims_review": {"status": review.get("status"),
                          "claims": review.get("claims", 0),
                          "to_confirm": review.get("to_confirm") or []},
        "trace": document_gate.trace_entry(gate, job_id=job_id),
    })
    print(f"  [document gate] BLOCKED: {gate['to_confirm']} unsupported "
          f"claim(s), {len(gate['violations'])} rule violation(s), "
          f"{len(gate['questions'])} open question(s). "
          "No document rendered or delivered.")
    return folder


def _trace_gate(entry):
    """Metadata-only gate trace into private storage. A trace failure
    never delivers a document by itself; it is reported by count."""
    try:
        PrivateStorage().append_jsonl("trace", "document_gate.jsonl", entry)
    except Exception as e:
        print(f"  [document gate] trace not recorded: {type(e).__name__}")


def generate_docs_for_job(client, profile, ev: dict, gen_dir: str = "generated_docs",
                          mail: bool = True, force: bool = False) -> str | None:
    """Generates (and, if configured, uploads to Drive) the CV/CL for a
    single evaluation record. Shared by main() (daily batch, reads
    job_evaluations_latest.json) and agents/add_job.py (single manual
    evaluation) -- the two used to be on separate tracks entirely, so a
    manually-added job scoring APPLY never got tailored materials no
    matter how high it scored. Returns the output folder, or None on
    failure/skip."""
    score = ev.get("score") or 0  # ERROR evaluations carry score None
    # Only APPLY jobs get tailored materials -- the EFFECTIVE decision:
    # a hard-blocked or low-confidence (insufficient_info) job keeps its
    # high score visible but must never trigger automatic CV/CL generation.
    # The APPLY gate exists to stop the pipeline generating documents on its
    # own for a job it is not confident about. It was never meant to stop the
    # CANDIDATE: "scoring is input, not gospel -- the user can override any
    # decision". force=True is that override, for when he reads a REVIEW job
    # and decides it is worth applying to. Nothing is sent either way; the
    # documents go to him.
    if not force and effective_decision(ev) != "APPLY":
        return None

    job = ev.get("job", ev)
    title = job.get("title", "Job")
    company = job.get("company", "Company")
    location = job.get("location", "")
    desc = job.get("description", "")

    safe_name = re.sub(r"[^\w\-]", "_", f"{company}_{title}")[:60]
    folder = os.path.join(gen_dir, safe_name)
    ensure_dir(folder)

    print(f"[doc_generator] Generating for {title} @ {company} (score {score})")

    try:
        fb = fact_base.build(profile)
        facts = fb.for_job(title, desc)
        summary = _generate_summary(client, profile, title, company, desc, facts=facts)
        letter = _generate_cover_letter(client, profile, title, company, location, desc, score,
                                        facts=facts)
    except Exception as e:
        print(f"  [doc_generator] API error for {company} -- skipping ({type(e).__name__}: {str(e)[:120]})")
        return None
    time.sleep(1.5)
    review = _review_claims(client, fb, summary, letter, desc)
    job_id = _job_id(ev, job, safe_name)
    gate = document_gate.evaluate(review, summary, letter, profile=profile,
                                  ev=ev, photo_in_letter=False)
    if gate["status"] != "verified":
        _trace_gate(document_gate.trace_entry(gate, job_id=job_id))
        return _write_blocked(folder, gate, review, score, job_id)
    if not FPDF_AVAILABLE:
        gate = {**gate, "status": "blocked",
                "questions": gate["questions"] + [{
                    "code": "renderer_unavailable",
                    "question": "PDF rendering is unavailable, so no "
                                "verified document bundle can be produced."}]}
        _trace_gate(document_gate.trace_entry(gate, job_id=job_id))
        return _write_blocked(folder, gate, review, score, job_id)

    cv_pdf(profile, job, summary, os.path.join(folder, f"CV_{safe_name}.pdf"))
    cl_pdf(profile, letter, title, company, location, os.path.join(folder, f"CL_{safe_name}.pdf"))
    # Editable twins. The PDF is the copy that gets sent; the .docx exists
    # so a sentence the model got wrong can be fixed without retyping the
    # whole document. A failure here must never cost the PDFs. Any later
    # edit of either copy changes its hash and invalidates verification
    # and approval, which is the point of binding both.
    if DOCX_AVAILABLE:
        try:
            cv_docx(profile, job, summary, os.path.join(folder, f"CV_{safe_name}.docx"))
            cl_docx(profile, letter, title, company, location,
                    os.path.join(folder, f"CL_{safe_name}.docx"))
        except Exception as e:
            print(f"  [docx] Editable copies failed (continuing): "
                  f"{type(e).__name__}: {str(e)[:120]}")
    rendered = sorted(f for f in os.listdir(folder)
                      if f.lower().endswith((".pdf", ".docx")))
    file_hashes = {name: file_hash(os.path.join(folder, name))
                   for name in rendered}
    bundle = document_gate.bundle_hash(gate["draft_sha256"], file_hashes)
    try:
        approval = ApprovalGate().request(
            job_id, "submit_application", bundle, "document_gate")
    except Exception as e:
        gate = {**gate, "status": "blocked",
                "questions": gate["questions"] + [{
                    "code": "approval_gate_unavailable",
                    "question": "The approval gate could not record a "
                                f"request ({type(e).__name__}); documents "
                                "were not delivered."}]}
        _trace_gate(document_gate.trace_entry(gate, job_id=job_id))
        return _write_blocked(folder, gate, review, score, job_id)
    verification = document_gate.verification_record(
        gate, file_hashes, approval_id=approval["approval_id"])
    _trace_gate(document_gate.trace_entry(
        gate, job_id=job_id, approval_id=approval["approval_id"],
        bundle_sha256=bundle))
    save_json(os.path.join(folder, "verification.json"), verification)
    try:
        os.remove(os.path.join(folder, "document_gate.json"))
    except OSError:
        pass
    save_json(os.path.join(folder, "ai_summary.json"),
              {"summary": summary, "letter": letter, "score": score,
               "claims_review": review, "document_gate": verification})
    print(f"  [document gate] VERIFIED: {gate['claims']} claim(s), "
          f"approval {approval['approval_id']} pending for the bundle.")
    print(f"  Saved to {folder}/")

    drive_link = ""
    if GDRIVE_UPLOADER_AVAILABLE:
        try:
            uploaded = upload_cv_cl(folder, company, title) or {}
            drive_link = uploaded.get("folder_link", "")
        except Exception as e:
            print(f"  [GDrive] Upload failed (continuing): {e}")
    save_json(os.path.join(folder, "ai_summary.json"),
              {"summary": summary, "letter": letter, "score": score,
               "claims_review": review, "document_gate": verification,
               "drive_link": drive_link})
    if mail:
        try:
            _email_docs_to_candidate(
                folder, title, company, score,
                sorted(os.path.join(folder, f) for f in rendered
                       if f.lower().endswith(DELIVER_FORMATS)),
            )
        except Exception as e:
            print(f"  [mail] Failed (continuing): {type(e).__name__}: {str(e)[:120]}")
    return folder


def main():
    evals = load_json("digests/job_evaluations_latest.json")
    profile = load_json("config/candidate_profile.json")
    client = KimiClient()
    gen_dir = "generated_docs"
    ensure_dir(gen_dir)

    if not evals:
        print("No evaluations found."); return
    if not profile:
        print("config/candidate_profile.json missing or invalid (check CANDIDATE_PROFILE_B64 secret) -- skipping doc generation")
        return

    manifest = []
    for ev in evals:
        folder = generate_docs_for_job(client, profile, ev, gen_dir, mail=False)
        if not folder:
            continue
        job = ev.get("job", ev)
        # A Drive link means the digest offers a download instead of
        # attaching the PDFs. Empty (Drive unconfigured or failed) keeps the
        # attachment path, so the documents reach him either way.
        saved = load_json(os.path.join(folder, "ai_summary.json")) or {}
        blocked = load_json(os.path.join(folder, "document_gate.json")) or {}
        link = saved.get("drive_link", "")
        review_of = saved.get("claims_review") or blocked.get("claims_review") or {}
        gate_of = saved.get("document_gate") or {}
        verified = gate_of.get("status") == "verified"
        manifest.append({
            "title": job.get("title", "Job"),
            "company": job.get("company", "Company"),
            "score": ev.get("score"),
            "folder": folder,
            "link": link if verified else "",
            # Counts and ids only: this manifest is committed to the
            # public repo. Claims and questions stay in the gitignored
            # folder; blocked drafts list no files at all.
            "claims_status": "verified" if verified else "blocked",
            "to_confirm": (len(review_of.get("to_confirm") or [])
                           if verified else blocked.get("to_confirm", 0)),
            "questions": 0 if verified else len(blocked.get("questions") or []),
            "approval_id": gate_of.get("approval_id"),
            "files": (sorted(os.path.join(folder, f)
                             for f in os.listdir(folder)
                             if f.lower().endswith((".pdf", ".docx")))
                      if verified else []),
        })

    # The digest e-mail reads this and announces (and carries) the documents,
    # so the candidate gets one message a day instead of one per APPLY job.
    save_json(DOCS_MANIFEST, {"generated_at": now_iso(), "documents": manifest})

    # Say so out loud. This step used to print absolutely nothing when no job
    # reached APPLY, which is indistinguishable from a crash in the CI log.
    verified = sum(1 for m in manifest if m["claims_status"] == "verified")
    print(f"[doc_generator] {verified} job(s) got verified tailored "
          f"documents, {len(manifest) - verified} blocked at the document "
          f"gate, out of {len(evals)} evaluated (only APPLY qualifies). "
          f"Manifest: {DOCS_MANIFEST}")

if __name__ == "__main__":
    main()
