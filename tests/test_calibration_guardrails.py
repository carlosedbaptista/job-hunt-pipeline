"""Deterministic calibration caps: fictional MTF-like regression.

A role can sound like AI automation while requiring very good German and a
central specialist stack absent from the profile. The model once scored that
shape 72; code must cap it below REVIEW regardless of model enthusiasm.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agents"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import job_evaluator as je


PROFILE = {"skills": {"technical_default": ["Python", "TypeScript", "LLM APIs"]},
           "years_experience": 2, "max_seniority": "mid"}


def test_very_good_german_is_hard():
    text = "Requirements: very good German skills and several years of experience."
    assert je.detect_language_requirement_tier(text) == "hard"
    text_de = "Anforderungen: sehr gute Deutschkenntnisse sind erforderlich."
    assert je.detect_language_requirement_tier(text_de) == "hard"


def test_german_plus_stays_soft():
    assert je.detect_language_requirement_tier("German is a plus.") is None


def test_mtf_like_central_stack_caps_below_review():
    text = (
        "AI Automation Engineer. Requirements: several years of experience "
        "with Power Automate, n8n and the Power Platform, plus data "
        "engineering experience. Very good German required."
    )
    missing = je.detect_central_stack_gap(text, profile=PROFILE)
    assert len(missing) >= 2
    capped, caps = je.apply_calibration_caps(72, text, profile=PROFILE)
    assert capped < je.THRESHOLD_REVIEW
    assert caps


def test_single_missing_specialist_stack_caps_at_review():
    text = "Requirements: deep Terraform experience is required."
    capped, caps = je.apply_calibration_caps(95, text, profile=PROFILE)
    assert capped == je.THRESHOLD_APPLY - 1
    assert caps


def test_owned_stack_is_not_a_gap():
    profile = {"skills": {"technical_default": ["Terraform", "Kubernetes"]}}
    text = "Requirements: deep Terraform experience and Kubernetes experience."
    assert je.detect_central_stack_gap(text, profile=profile) == []
    capped, caps = je.apply_calibration_caps(95, text, profile=profile)
    assert capped == 95 and caps == []


def test_passing_mention_without_requirement_context_does_not_cap():
    text = "Our customers sometimes export reports to SAP. You build LLM APIs in Python."
    capped, caps = je.apply_calibration_caps(90, text, profile=PROFILE)
    assert capped == 90 and caps == []


def test_mandatory_rust_caps_like_kubernetes():
    text = "Backend Engineer. Requirements: deep Rust experience is mandatory."
    assert je.detect_central_stack_gap(text, profile=PROFILE) == ["Rust"]
    capped, caps = je.apply_calibration_caps(96, text, profile=PROFILE)
    assert capped == je.THRESHOLD_APPLY - 1 and caps


def test_stack_named_title_is_central():
    assert je.detect_central_stack_gap(
        "Rust Engineer. You build backend services.", profile=PROFILE) == ["Rust"]


def test_optional_stack_mention_does_not_cap():
    for text in ("Python role. Rust is a nice to have.",
                 "Python role. Go experience is a plus.",
                 "Requirements: Kubernetes experience required, Python a plus."):
        capped, caps = je.apply_calibration_caps(92, text, profile=PROFILE)
        if "Kubernetes" in text:
            assert capped == je.THRESHOLD_APPLY - 1
        else:
            assert capped == 92 and caps == []


def test_mandatory_go_and_configured_stack():
    assert je.detect_central_stack_gap(
        "Must have several years of Golang experience.",
        profile=PROFILE) == ["Go"]
    profile = {**PROFILE, "central_stacks": [{"label": "COBOL",
                                              "aliases": ["mainframe"]}]}
    assert je.detect_central_stack_gap(
        "Requirements: deep mainframe experience.", profile=profile) == ["COBOL"]


def test_owned_rust_is_not_a_gap():
    profile = {"skills": {"technical_default": ["Python", "Rust"]}}
    assert je.detect_central_stack_gap(
        "Requirements: deep Rust experience.", profile=profile) == []


def test_digest_a_master_and_verhandlungssicher_caps_72_to_skip():
    text = ("AI Engineer. Requirements: a Master's degree is required. "
            "Verhandlungssicheres Deutsch ist Voraussetzung.")
    assert je.detect_language_requirement_tier(text) == "hard"
    assert je.detect_mandatory_degree_gap(text, profile=PROFILE)
    capped, caps = je.apply_calibration_caps(72, text, profile=PROFILE)
    assert capped == je.THRESHOLD_REVIEW - 1 and len(caps) == 2


def test_digest_b_very_good_german_caps_72_to_skip():
    text = ("Forward Deployed Engineer, senior client-facing profile. "
            "Anforderungen: sehr gute Deutschkenntnisse sind erforderlich.")
    capped, caps = je.apply_calibration_caps(72, text, profile=PROFILE)
    assert capped == je.THRESHOLD_REVIEW - 1 and caps


def test_digest_c_equivalent_experience_and_german_advantage_no_cap():
    text = ("Senior Software Engineer, Knowledge Retrieval. Requirements: "
            "Bachelor's degree or equivalent practical experience. "
            "Very good German is an advantage, English is the working language.")
    assert je.detect_language_requirement_tier(text) is None
    assert je.detect_mandatory_degree_gap(text, profile=PROFILE) is None
    capped, caps = je.apply_calibration_caps(72, text, profile=PROFILE)
    # Degree-or-equivalent and German-as-advantage do not cap; the Senior
    # title above the declared mid ceiling is recorded as a REVIEW cap,
    # which does not move a score already in the REVIEW band.
    assert capped == 72
    assert len(caps) == 1 and "senior" in caps[0]


def test_degree_equivalent_german_wording_no_cap():
    for text in ("Anforderungen: Masterabschluss oder gleichwertige Erfahrung.",
                 "Requirements: Master's degree preferred, equivalent experience welcome.",
                 "Bachelorabschluss von Vorteil."):
        assert je.detect_mandatory_degree_gap(text, profile=PROFILE) is None, text


def test_mandatory_bachelor_german_wording_caps():
    text = "Anforderungen: abgeschlossenes Bachelorstudium ist Voraussetzung."
    assert je.detect_mandatory_degree_gap(text, profile=PROFILE)
    capped, _ = je.apply_calibration_caps(88, text, profile=PROFILE)
    assert capped == je.THRESHOLD_REVIEW - 1


def test_german_advantage_optional_but_required_clause_still_hard():
    assert je.detect_language_requirement_tier(
        "German is an advantage. English working language.") is None
    assert je.detect_language_requirement_tier(
        "Fluent German required, English is a plus.") == "hard"
    assert je.detect_language_requirement_tier(
        "Sehr gute Deutschkenntnisse von Vorteil.") is None
