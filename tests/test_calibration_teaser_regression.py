"""Teaser regression: a REVIEW score on text that never showed the
requirements.

Fictionalised from a real miss: an insurer's AI Software Engineer posting
scored 72/REVIEW from a 500-character opening pitch (source: an alert
card). The full posting demands a minimum of five years, fluent German
and a .NET/Azure/Kubernetes stack. Every deterministic detector was
correct on the full text; none of them could fire on the teaser, and the
insufficient-evidence flag only capped APPLY at REVIEW, so the job sat
in the REVIEW band as if it had been evaluated.

Pins: insufficient evidence caps below REVIEW with the reason recorded;
the full-text pattern caps below REVIEW at 72 and at an inflated 91;
hard requirements hidden in a footer still cap; a hard requirement the
profile cannot be compared against fails closed at REVIEW naming the
missing fact; and the no-cap counter-cases (German advantage, degree or
equivalent, years inside the profile, optional stack) stay uncapped.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agents"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import job_evaluator as je
from utils import effective_decision

PROFILE = {
    "skills": {"technical_default": ["Python", "TypeScript"],
               "certifications": []},
    "years_experience": 2,
    "max_seniority": "mid",
    "citizenships": ["brazilian"],
    "residence_country": "Switzerland",
    "salary_floor": {"currency": "CHF", "amount": 90000, "period": "year"},
}

TEASER = (
    "AI Software Engineer (w/m/d) 80-100% Wir suchen einen pragmatischen, "
    "lösungsorientierten AI Software Engineer, der in dynamischen, "
    "interdisziplinären Teams strategische Business-Vorhaben in "
    "produktionsreife Agentic-AI-Lösungen umsetzt. Du denkst vom "
    "Business-Problem her und verbindest solides Software Engineering mit "
    "autonomen AI-Architekturen und Recursive Self-Improvement (RSI), um "
    "verlässliche, betriebsfähige Software mit spürbarem Mehrwert zu "
    "liefern. Wir bieten ein modernes Umfeld und spannende Projekte in "
    "Zürich. AI…")

FULL = (
    "AI Software Engineer (w/m/d) 80-100%\n"
    "Wir suchen einen AI Software Engineer. Dein Profil: Mindestens 5 Jahre "
    "Berufserfahrung in der Softwareentwicklung. Fliessende "
    "Deutschkenntnisse sind Voraussetzung. Du bringst Erfahrung mit .NET, "
    "Azure und Kubernetes mit; diese Technologien sind zentral. "
    "Abgeschlossenes Studium der Informatik erforderlich.")


def capped(score, text, profile=PROFILE, **kw):
    return je.apply_calibration_caps(score, text, profile=profile, **kw)


def test_teaser_72_caps_below_review_with_reason():
    score, caps = capped(72, TEASER, insufficient_info=True)
    assert score == je.THRESHOLD_REVIEW - 1
    assert any("insufficient posting text" in c for c in caps)
    record = {"score": score, "hard_blockers": [],
              "insufficient_info": True, "calibration_caps": caps}
    assert effective_decision(record) == "SKIP"


def test_truncated_text_caps_even_without_the_flag():
    # Belt and braces: the cap reads the text shape itself, so a caller
    # that forgets the flag cannot reopen the hole.
    score, caps = capped(91, TEASER)
    assert score == je.THRESHOLD_REVIEW - 1 and caps


def test_full_text_pattern_caps_at_72_and_91():
    for model_score in (72, 91):
        score, caps = capped(model_score, FULL)
        assert score == je.THRESHOLD_REVIEW - 1, model_score
        joined = " ".join(caps)
        assert "hard language" in joined
        assert "5 years" in joined
        assert ".NET" in joined and "Kubernetes" in joined


def test_dotnet_sentence_does_not_hide_kubernetes():
    text = ("Du bringst Erfahrung mit .NET, Azure und Kubernetes mit; "
            "diese Technologien sind zentral.")
    missing = je.detect_central_stack_gap(text, profile=PROFILE)
    assert ".NET" in missing and "Kubernetes platform" in missing
    assert "Microsoft Azure" in missing


def test_footer_hard_requirement_still_caps():
    text = ("AI Engineer. You build LLM agents in Python with human "
            "approval and evaluation harnesses. English working language, "
            "hybrid in Zurich, modern stack, supportive team. " * 6
            + "Please note the formal requirements: mindestens 5 Jahre "
              "Berufserfahrung und fliessende Deutschkenntnisse sind "
              "Voraussetzung.")
    score, caps = capped(90, text)
    assert score == je.THRESHOLD_REVIEW - 1 and caps


def test_rocken_pattern_final_line_fliessend():
    text = (("AI Solutions Engineer. You build LLM agents in Python for "
             "enterprise customers. ") * 40) + "Du bist fliessend in Deutsch."
    score, caps = capped(91, text)
    assert score == je.THRESHOLD_REVIEW - 1 and caps


def test_years_variants_en_de():
    for text in ("Minimum 5 years in software development.",
                 "At least five years building production systems.",
                 "Mindestens 5 Jahre in der Softwareentwicklung.",
                 "5-jährige Berufserfahrung wird vorausgesetzt.",
                 "Berufserfahrung von mindestens 5 Jahren erforderlich.",
                 "5+ years of software engineering."):
        assert je.detect_required_years(text) == 5, text
        score, _ = capped(90, "AI Engineer. " + text)
        assert score == je.THRESHOLD_REVIEW - 1, text


def test_years_range_requires_lower_bound_only():
    text = "AI Engineer. Requirements: 3-5 years of experience with Python."
    assert je.detect_required_years(text) == 3
    score, _ = capped(90, text)
    assert score == je.THRESHOLD_APPLY - 1


def test_profile_fact_missing_fails_closed_at_review():
    profile = {"skills": {"technical_default": ["Python"]}}
    score, caps = capped(
        92, "AI Engineer. At least 5 years of experience required.",
        profile=profile)
    assert score == je.THRESHOLD_APPLY - 1
    assert any("profile fact missing: years_experience" in c for c in caps)

    score, caps = capped(92, "Senior AI Engineer\nYou build LLM agents.",
                         profile=profile)
    assert score == je.THRESHOLD_APPLY - 1
    assert any("default mid" in c and "max_seniority not declared" in c
               for c in caps)


def test_no_cap_counter_cases():
    for text in (
        # German as an advantage, English working language.
        "AI Engineer. English working language. German is a plus. "
        "Requirements: Python and LLM APIs.",
        "AI Engineer. Sehr gute Deutschkenntnisse von Vorteil. "
        "Requirements: Python.",
        # Degree or equivalent experience.
        "AI Engineer. Bachelor's degree or equivalent practical "
        "experience. Requirements: Python.",
        "AI Engineer. Hochschulabschluss oder entsprechende "
        "Berufserfahrung. Python erforderlich.",
        # Years inside the declared profile.
        "AI Engineer. Requirements: 2 years of experience with Python. "
        "English working language.",
        # Optional stack mention.
        "AI Engineer. Python required. Kubernetes is a nice to have.",
    ):
        score, caps = capped(88, text)
        assert score == 88 and caps == [], (text, caps)
