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


PROFILE = {"skills": {"technical_default": ["Python", "TypeScript", "LLM APIs"]}}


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
