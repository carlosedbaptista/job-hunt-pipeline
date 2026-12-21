"""Eligibility hardening: fictionalised real misses, deterministic caps.

A fluent-German clause at the end of a long posting once stayed in the
REVIEW band because fliessend/fließend/muttersprachlich were missing from
the hard level list. These tests pin every variant, the no-cap cases
(advantage wording, equivalent-experience route) and the profile-compared
detectors (years, seniority, certification, citizenship, salary), which
cap against the profile-declared fact, and fail closed at REVIEW with a
"profile fact missing" reason when that fact is not declared.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agents"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import job_evaluator as je

PROFILE = {
    "skills": {"technical_default": ["Python", "TypeScript"],
               "certifications": []},
    "years_experience": 2,
    "max_seniority": "mid",
    "citizenships": ["brazilian"],
    "residence_country": "Switzerland",
    "salary_floor": {"currency": "CHF", "amount": 90000, "period": "year"},
}


def capped(score, text, profile=PROFILE):
    return je.apply_calibration_caps(score, text, profile=profile)


def test_fliessend_at_end_of_long_posting_caps_skip():
    text = ("AI Solutions Engineer. You build LLM agents in Python for "
            "enterprise customers. " * 40) + "Du bist fliessend in Deutsch."
    assert je.detect_language_requirement_tier(text) == "hard"
    score, caps = capped(88, text)
    assert score == je.THRESHOLD_REVIEW - 1 and caps
    # The real miss scored 68: already below REVIEW, but the hard blocker
    # reason must now be recorded instead of a bare low score.
    score, caps = capped(68, text)
    assert score < je.THRESHOLD_REVIEW and caps


def test_hard_german_variants():
    for text in (
        "Fließende Deutschkenntnisse sind erforderlich.",
        "Fliessende Deutschkenntnisse werden vorausgesetzt.",
        "Muttersprachliches Deutsch wird erwartet.",
        "Deutschkenntnisse auf C1-Niveau erforderlich.",
        "Verhandlungssicheres Deutsch ist Voraussetzung.",
        "Sehr gute Deutschkenntnisse sind erforderlich.",
        "Business fluent German required for negotiations.",
        "German fluency is mandatory.",
        "Stilsicheres Deutsch in Wort und Schrift.",
    ):
        assert je.detect_language_requirement_tier(text) == "hard", text
        score, caps = capped(91, text)
        assert score == je.THRESHOLD_REVIEW - 1 and caps, text


def test_german_advantage_never_caps():
    for text in (
        "Fliessendes Deutsch von Vorteil.",
        "Sehr gute Deutschkenntnisse von Vorteil. English is the working language.",
        "Fluent German is a plus, not required.",
        "German is an advantage. English working language.",
    ):
        assert je.detect_language_requirement_tier(text) is None, text
        score, caps = capped(88, text)
        assert score == 88 and caps == [], text


def test_client_facing_german_without_level_caps_at_review():
    score, caps = capped(90, "Client workshops in German every week. Python role.")
    assert score == je.THRESHOLD_APPLY - 1 and caps
    score, caps = capped(90, "Beratung auf Deutsch bei Kunden vor Ort.")
    assert score == je.THRESHOLD_APPLY - 1 and caps


def test_degree_variants_and_equivalent_route():
    for text in ("Hochschulabschluss ist Voraussetzung.",
                 "Abgeschlossenes Hochschulstudium erforderlich.",
                 "University degree required.",
                 "PhD required for this research role."):
        assert je.detect_mandatory_degree_gap(text, profile=PROFILE), text
    for text in ("Hochschulabschluss oder entsprechende Berufserfahrung.",
                 "Masterabschluss oder gleichwertige Erfahrung.",
                 "Bachelor's degree or equivalent practical experience."):
        assert je.detect_mandatory_degree_gap(text, profile=PROFILE) is None, text
        score, caps = capped(88, text)
        assert score == 88 and caps == [], text


def test_required_years_gap():
    score, _ = capped(90, "Requirements: at least 8 years of experience.")
    assert score == je.THRESHOLD_REVIEW - 1
    score, _ = capped(90, "Mindestens fünf Jahre Berufserfahrung erforderlich.")
    assert score == je.THRESHOLD_REVIEW - 1
    score, _ = capped(90, "Requirements: 3+ years of experience with Python.")
    assert score == je.THRESHOLD_APPLY - 1
    # Vague wording never caps: only a stated number is evidence.
    score, caps = capped(90, "Several years of experience welcome.")
    assert score == 90 and caps == []
    # Undeclared profile years fail closed at REVIEW with the reason
    # recorded, instead of passing silently.
    score, caps = capped(90, "At least 8 years of experience required.",
                         profile={"skills": {}})
    assert score == je.THRESHOLD_APPLY - 1
    assert any("profile fact missing: years_experience" in c for c in caps)


def test_seniority_title_gap():
    score, _ = capped(90, "Senior AI Engineer\nYou build LLM agents.")
    assert score == je.THRESHOLD_APPLY - 1
    score, _ = capped(90, "Principal AI Engineer\nYou build LLM agents.")
    assert score == je.THRESHOLD_REVIEW - 1
    # A senior colleague in the body is not the role level.
    score, caps = capped(
        90, "AI Engineer\nYou pair with a senior engineer and a lead architect.")
    assert score == 90 and caps == []


def test_mandatory_certification_gap():
    score, caps = capped(
        90, "Requirements: Azure Certified Solutions Architect required.")
    assert score == je.THRESHOLD_APPLY - 1 and caps
    owned = {**PROFILE, "skills": {"technical_default": ["Python"],
                                   "certifications": ["Azure AI Engineer"]}}
    score, caps = capped(
        90, "Requirements: Azure Certified Solutions Architect required.",
        profile=owned)
    assert score == 90 and caps == []
    score, caps = capped(90, "PMP certification is a nice to have.")
    assert score == 90 and caps == []


def test_citizenship_and_residence_gap():
    score, _ = capped(90, "Swiss citizenship required. Python role.")
    assert score == je.THRESHOLD_REVIEW - 1
    score, _ = capped(90, "You must be based in Germany for this role.")
    assert score == je.THRESHOLD_REVIEW - 1
    # Undeclared profile facts never guess, and never pass silently:
    # fail closed at REVIEW with the missing fact named.
    score, caps = capped(90, "Swiss citizenship required.",
                         profile={"skills": {}})
    assert score == je.THRESHOLD_APPLY - 1
    assert any("profile fact missing: citizenships" in c for c in caps)


def test_salary_below_floor():
    score, _ = capped(90, "Salary CHF 70000 per year. Python role.")
    assert score == je.THRESHOLD_REVIEW - 1
    score, _ = capped(90, "Salary CHF 85000 per year. Python role.")
    assert score == je.THRESHOLD_APPLY - 1
    score, caps = capped(90, "Salary CHF 110000-120000 per year. Python role.")
    assert score == 90 and caps == []
    score, caps = capped(90, "Competitive salary. Python role.")
    assert score == 90 and caps == []


def test_new_specialist_stacks_cap():
    for text in ("Requirements: deep Databricks experience required.",
                 "Requirements: Snowflake expertise is mandatory."):
        score, caps = capped(92, text)
        assert score == je.THRESHOLD_APPLY - 1 and caps, text


def test_staff_title_caps_skip_without_declared_max_seniority():
    # Real miss: a Staff role with a fitting stack scored 72/REVIEW
    # because the missing max_seniority field capped only at REVIEW (79),
    # a no-op at 72. Title seniority above mid now caps against the
    # documented mid default, named in the reason.
    text = ("Staff Incubation Engineer-3\nDeep experience in AI/ML, "
            "architecture and ownership of large-scale systems required. "
            "Python and LLM agents.")
    for model_score in (72, 91):
        score, caps = capped(model_score, text, profile={"skills": {}})
        assert score == je.THRESHOLD_REVIEW - 1
        assert any("staff seniority" in c and "default mid" in c
                   for c in caps)
    # Declaring the level lifts the cap: the default never overrides a
    # declared fact.
    score, caps = capped(88, text, profile={"max_seniority": "staff"})
    assert score == 88 and caps == []


def test_seniority_catalogue_and_body_level():
    for title in ("Principal AI Engineer", "Lead AI Engineer",
                  "Head of AI", "Distinguished Engineer",
                  "Chief AI Architect"):
        score, _ = capped(91, f"{title}\nPython and LLM agents.",
                          profile={"skills": {}})
        assert score == je.THRESHOLD_REVIEW - 1, title
    score, _ = capped(91, "Senior AI Engineer\nPython agents.",
                      profile={"skills": {}})
    assert score == je.THRESHOLD_APPLY - 1
    # Central body requirement caps even with a neutral title.
    score, caps = capped(
        91, "AI Engineer\nRequirements: staff-level experience building "
            "agent platforms. Python required.", profile={"skills": {}})
    assert score == je.THRESHOLD_REVIEW - 1 and caps
    # Deep experience alone in a mid-level posting never caps, and a
    # bare Architect title is a role shape, not a level.
    score, caps = capped(
        88, "AI Architect\nDeep experience with Python and LLM agents "
            "welcome. English working language.")
    assert score == 88 and caps == []
