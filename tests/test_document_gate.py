"""test_document_gate.py -- Phase 5: the claim verifier blocks.

No draft reaches the human, Drive, the digest attachments or an approval
request with an unsupported claim, an unfinished check, a deterministic
rule violation or an open question. Verified drafts are bound by hash;
any later edit invalidates verification and approval. All data fictional.
"""
import json
import os

import pytest

import claim_eval
import doc_generator as dg
import document_gate
import email_notifier
from approval_gate import ApprovalBlocked, ApprovalGate

PROFILE = {
    "name": "Alex Example",
    "role": "Data Engineering Intern",
    "summary": "I moved from accounting into software.",
    "address": "8000 Zurich", "phone": "+41 00 000 00 00",
    "email": "alex@example.com", "linkedin": "linkedin.com/in/alex",
    "github": "github.com/alex", "permit": "B", "notice_period": "2 weeks",
    "languages": "English (C1) | German (B1)",
    "language_levels": {"german": "B1"},
    "availability_phrase": "available from mid-January onwards",
    "experience": [
        {"title": "Data Engineering Intern",
         "company": "Fictional Logistics AG", "period": "Mar 2025 - Present",
         "location": "Basel",
         "bullets": ["Built an Airflow pipeline that loads 12 supplier "
                     "feeds into PostgreSQL"]}],
    "projects": [],
    "education": [{"degree": "BSc in Business Administration",
                   "institution": "Fictional University",
                   "period": "2015 - 2019"}],
    "skills": {"technical_default": ["Python", "SQL"],
               "communication": ["Writing"], "certifications": []},
}

CLEAN_REVIEW = {"status": "checked", "claims": 2, "to_confirm": [],
                "fact_ids": ["exp1.b1"]}


def gate(review=None, summary="Built pipelines.", letter="Dear team, hello.",
         **kw):
    return document_gate.evaluate(review or dict(CLEAN_REVIEW), summary,
                                  letter, profile=PROFILE, **kw)


class TestDeterministicRules:
    def test_clean_draft_verifies(self):
        result = gate()
        assert result["status"] == "verified"
        assert result["questions"] == [] and result["violations"] == []

    @pytest.mark.parametrize("text", ["Built pipelines — fast.",
                                      "Built pipelines – fast."])
    def test_dashes_block(self, text):
        result = gate(summary=text)
        assert result["status"] == "blocked"
        assert "dash_in_candidate_text" in {
            v["code"] for v in result["violations"]}

    @pytest.mark.parametrize("text", ["I hold a Bachelor degree.",
                                      "I hold a Master's degree."])
    def test_degree_wording_blocks(self, text):
        result = gate(letter=text)
        assert "degree_wording" in {v["code"] for v in result["violations"]}

    def test_profile_degree_wording_blocks_rendering(self):
        profile = {**PROFILE, "education": [
            {"degree": "Bachelor of Science", "institution": "X",
             "period": "2020"}]}
        result = document_gate.evaluate(
            dict(CLEAN_REVIEW), "Built pipelines.", "Hello.",
            profile=profile)
        assert "degree_wording" in {v["code"] for v in result["violations"]}

    @pytest.mark.parametrize("text", ["My German is C1.",
                                      "I speak fluent German.",
                                      "German (B2) for client work."])
    def test_german_above_configured_level_blocks(self, text):
        result = gate(letter=text)
        assert "german_level_upgraded" in {
            v["code"] for v in result["violations"]}

    def test_german_at_configured_level_passes(self):
        assert gate(letter="My German is B1 and improving.")["status"] \
            == "verified"

    def test_availability_needs_exact_configured_wording(self):
        result = gate(letter="I am available from March.")
        assert "availability_wording" in {
            v["code"] for v in result["violations"]}
        ok = gate(letter="I am available from mid-January onwards.")
        assert ok["status"] == "verified"

    def test_photo_only_on_cv(self):
        result = gate(photo_in_letter=True)
        assert "photo_in_cover_letter" in {
            v["code"] for v in result["violations"]}


class TestBlocking:
    @pytest.mark.parametrize("status", ["incomplete", "off", "skipped", None])
    def test_unfinished_check_never_passes(self, status):
        result = gate(review={"status": status, "claims": 0,
                              "to_confirm": []})
        assert result["status"] == "blocked"
        assert "claim_check_not_finished" in {
            q["code"] for q in result["questions"]}

    def test_unsupported_claim_becomes_a_question_not_a_rewrite(self):
        review = {"status": "checked", "claims": 3,
                  "to_confirm": [{"claim": "Deployed on Kubernetes",
                                  "reason": "not in facts", "rail": None}]}
        result = gate(review=review)
        assert result["status"] == "blocked"
        assert any("Kubernetes" in q["question"]
                   for q in result["questions"])

    def test_unanswered_application_question_blocks(self):
        ev = {"job": {"application_questions": [
            {"question": "Salary expectation?", "answer": ""},
            {"question": "Notice period?", "answer": "2 weeks"}]}}
        result = gate(ev=ev)
        assert [q["code"] for q in result["questions"]] == [
            "unanswered_application_question"]

    def test_trace_is_metadata_only(self):
        review = {"status": "checked", "claims": 1,
                  "to_confirm": [{"claim": "Secret invented claim",
                                  "reason": "x", "rail": None}],
                  "fact_ids": ["exp1.b1"]}
        entry = document_gate.trace_entry(gate(review=review), job_id="j1")
        assert "Secret" not in json.dumps(entry)
        assert entry["fact_ids"] == ["exp1.b1"]
        assert entry["question_codes"] == ["unsupported_claim"]


class TestHashBinding:
    def test_edit_invalidates_verification(self):
        result = gate()
        record = document_gate.verification_record(
            result, {"CV.pdf": "a" * 64, "CL.pdf": "b" * 64},
            approval_id="apr_x")
        assert document_gate.check_verification(
            record, "Built pipelines.", "Dear team, hello.",
            {"CV.pdf": "a" * 64, "CL.pdf": "b" * 64})
        assert not document_gate.check_verification(
            record, "Built pipelines, edited.", "Dear team, hello.",
            {"CV.pdf": "a" * 64, "CL.pdf": "b" * 64})
        assert not document_gate.check_verification(
            record, "Built pipelines.", "Dear team, hello.",
            {"CV.pdf": "c" * 64, "CL.pdf": "b" * 64})

    def test_blocked_result_cannot_be_recorded_as_verified(self):
        with pytest.raises(document_gate.DocumentGateBlocked):
            document_gate.verification_record(
                gate(review={"status": "incomplete", "claims": 0,
                             "to_confirm": []}), {})


class Scripted:
    """Generation chat + scripted verifier tool calls, no network."""

    def __init__(self, verifier_rounds, generated="Generated text."):
        self.rounds = list(verifier_rounds)
        self.generated = generated

    def chat(self, *a, **k):
        return self.generated

    def chat_completion(self, messages, **kw):
        r = self.rounds.pop(0) if self.rounds else "done"
        if isinstance(r, str):
            return {"content": r, "tool_calls": [],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                    "model": "fake"}
        return {"content": None, "model": "fake",
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                "tool_calls": [{"id": f"c{i}", "type": "function",
                                "function": {"name": name,
                                             "arguments": json.dumps(args)}}
                               for i, (name, args) in enumerate(r)]}


FINISH = ("finish", {})
EV = {"score": 90, "decision": "APPLY",
      "job": {"id": "job-1", "title": "Data Engineer", "company": "Acme",
              "location": "Basel", "description": "airflow " * 400}}


class TestGenerationGate:
    def test_unsupported_claim_renders_and_delivers_nothing(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(dg.time, "sleep", lambda s: None)
        client = Scripted([
            [("search_facts", {"query": "kubernetes"})],
            [("mark_claim", {"claim": "Deployed on Kubernetes",
                             "supported": False, "fact_ids": [],
                             "reason": "not in facts"})],
            [FINISH], "done"],
            generated="I deployed on Kubernetes.")
        folder = dg.generate_docs_for_job(
            client, PROFILE, EV, str(tmp_path), mail=False)
        names = os.listdir(folder)
        assert not [n for n in names if n.endswith((".pdf", ".docx"))]
        assert "ai_summary.json" not in names
        blocked = json.load(open(os.path.join(folder, "document_gate.json")))
        assert blocked["status"] == "blocked"
        assert blocked["questions"]
        assert "Kubernetes" in json.dumps(blocked["questions"])
        # The draft text itself is not stored for delivery.
        assert "summary" not in blocked and "letter" not in blocked

    def test_blocked_run_removes_stale_verified_files(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(dg.time, "sleep", lambda s: None)
        folder = tmp_path / "Acme_Data_Engineer"
        folder.mkdir()
        (folder / "CV_old.pdf").write_bytes(b"stale")
        (folder / "ai_summary.json").write_text("{}")
        client = Scripted([[FINISH], "done"],
                          generated="Text with an em dash — here.")
        out = dg.generate_docs_for_job(
            client, PROFILE, EV, str(tmp_path), mail=False)
        assert out == str(folder)
        assert not list(folder.glob("*.pdf"))
        assert not (folder / "ai_summary.json").exists()

    def test_clean_draft_binds_approval_to_verified_bundle(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(dg.time, "sleep", lambda s: None)
        client = Scripted([[FINISH], "done"])
        folder = dg.generate_docs_for_job(
            client, PROFILE, EV, str(tmp_path), mail=False)
        verification = json.load(
            open(os.path.join(folder, "verification.json")))
        assert verification["status"] == "verified"
        assert verification["approval_id"]
        gate = ApprovalGate()
        record = gate.get(verification["approval_id"])
        assert record["state"] == "pending"
        assert record["job_id"] == "job-1"
        assert record["document_sha256"] == verification["bundle_sha256"]
        # Editing any rendered file invalidates the approval match.
        with pytest.raises(ApprovalBlocked):
            gate.check(verification["approval_id"], "submit_application",
                       "job-1", "0" * 64)

    def test_claim_check_disabled_blocks_instead_of_delivering(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(dg.time, "sleep", lambda s: None)
        monkeypatch.setattr(dg, "CLAIM_CHECK", False)
        folder = dg.generate_docs_for_job(
            Scripted([]), PROFILE, EV, str(tmp_path), mail=False)
        assert not list(tmp_path.rglob("*.pdf"))
        blocked = json.load(open(os.path.join(folder, "document_gate.json")))
        assert blocked["claims_review"]["status"] == "off"


class TestDraftEval:
    def test_drafts_are_fictional_and_labelled(self):
        drafts = claim_eval.load_drafts()
        assert len(drafts) == 16
        assert [d["label"] for d in drafts].count("clean") == 8
        assert [d["label"] for d in drafts].count("invented") == 8
        assert all(d.get("why") for d in drafts
                   if d["label"] == "invented")

    def test_lexical_draft_numbers(self):
        """Pinned draft-eval baseline: longer messy drafts, one buried
        invention each. If the set or baseline changes, docs update."""
        fb, _ = claim_eval.load_eval()
        metrics = claim_eval.score_drafts(
            claim_eval.run_draft_lexical(fb, claim_eval.load_drafts()))
        assert (metrics["caught"], metrics["invented"]) == (8, 8)
        assert (metrics["false_alarms"], metrics["true"]) == (3, 8)


class TestBlockedInDigest:
    def test_blocked_entry_announces_questions_without_files(
            self, tmp_path, monkeypatch):
        folder = tmp_path / "docs"
        folder.mkdir()
        (folder / "document_gate.json").write_text(json.dumps({
            "status": "blocked",
            "questions": [{"code": "unsupported_claim",
                           "question": "Confirm Kubernetes?"}]}))
        manifest = tmp_path / "manifest.json"
        from datetime import datetime
        manifest.write_text(json.dumps({
            "generated_at": datetime.now().isoformat(),
            "documents": [{"title": "Data Engineer", "company": "Acme",
                           "score": 90, "folder": str(folder),
                           "claims_status": "blocked", "files": []}]}))
        monkeypatch.setattr(email_notifier, "DOCS_MANIFEST", str(manifest))
        docs = email_notifier.load_generated_docs()
        assert len(docs) == 1 and docs[0]["files"] == []
        html = email_notifier.claims_review_html(str(folder))
        assert "blocked" in html and "Confirm Kubernetes?" in html
