"""
test_fact_rag_claims.py -- Pins the verified-fact RAG and the claim verifier.

Three pieces, all checked here with a scripted LLM (no network, no key):

  * agents/fact_base.py: the approved facts, with stable ids, retrieved per
    job with BM25. The draft prompts receive pinned + retrieved facts and
    nothing else about the candidate.
  * agents/claim_verifier.py: a tool-calling agent that marks each claim of
    a draft supported or to_confirm. Its deterministic rails (cited fact must
    exist and have been retrieved, numbers must match, skipped numbers get
    flagged) are what the tests lean on hardest: they hold no matter what
    the model says.
  * agents/claim_eval.py over evals/claims/: labelled true/invented
    sentences about a FICTIONAL candidate, and the metric (caught, false
    alarms).

Only fictional data appears in this file and in the eval set.
"""
import json
import os

import pytest

import claim_eval
import claim_verifier as cv
import doc_generator as dg
import email_notifier
import fact_base

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PROFILE = {
    "name": "Alex Example",
    "role": "Data Engineering Intern",
    "summary": "I moved from accounting into software.",
    "languages": "English (C1) | German (B1)",
    "experience": [
        {"title": "Data Engineering Intern", "company": "Fictional Logistics AG -- via agency",
         "period": "Mar 2025 - Present", "location": "Basel",
         "bullets": ["Built an Airflow pipeline that loads 12 supplier feeds into PostgreSQL",
                     "Cut a nightly report from about 3 hours to 20 minutes"]},
    ],
    "projects": [
        {"title": "Receipt Reader",
         "bullets": ["Python OCR app using Tesseract", "91% field accuracy on 150 receipts"]},
        {"title": "Garden Planner", "bullets": ["Mobile app that schedules watering for roses"]},
    ],
    "education": [{"degree": "BSc in Business Administration",
                   "institution": "Fictional University", "period": "2015 - 2019"}],
    "skills": {"technical_default": ["Python", "SQL", "Airflow"],
               "certifications": ["AWS Certified Cloud Practitioner"]},
}


@pytest.fixture
def fb():
    return fact_base.FactBase(fact_base.facts_from_profile(PROFILE))


# --- scripted LLM ------------------------------------------------------------

class Scripted:
    """Replays chat_completion responses; each is a list of tool calls
    (name, args) or a final string. Raises when a response is an Exception."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def chat_completion(self, messages, **kw):
        self.calls += 1
        r = self.responses.pop(0) if self.responses else "done"
        if isinstance(r, Exception):
            raise r
        if isinstance(r, str):
            return {"content": r, "tool_calls": [], "usage": {"prompt_tokens": 10,
                    "completion_tokens": 2}, "model": "fake"}
        return {"content": None, "model": "fake",
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                "tool_calls": [{"id": f"c{self.calls}_{i}", "type": "function",
                                "function": {"name": n, "arguments": json.dumps(a)}}
                               for i, (n, a) in enumerate(r)]}


def search(q):
    return ("search_facts", {"query": q})


def mark(claim, supported, ids=(), reason=""):
    return ("mark_claim", {"claim": claim, "supported": supported,
                           "fact_ids": list(ids), "reason": reason})


FINISH = ("finish", {})


# --- fact base -----------------------------------------------------------------

class TestFactBase:
    def test_ids_are_stable_and_citable(self, fb):
        ids = [f["id"] for f in fb.facts]
        assert ids[:2] == ["role", "summary"]
        assert {"exp1", "exp1.b1", "exp1.b2", "proj1", "proj1.b2", "edu1",
                "skills.technical_default", "cert1", "languages"} <= set(ids)

    def test_backbone_is_pinned_details_are_retrieved(self, fb):
        pinned = {f["id"] for f in fb.facts if f["pinned"]}
        assert {"role", "summary", "exp1", "edu1", "languages",
                "skills.technical_default"} <= pinned
        assert not {"exp1.b1", "proj1.b1", "cert1"} & pinned

    def test_employer_note_after_double_dash_is_dropped(self, fb):
        assert fb.get("exp1")["text"].startswith(
            "Data Engineering Intern at Fictional Logistics AG (")
        assert "agency" not in fb.get("exp1.b1")["text"]

    def test_search_finds_the_fact_by_its_words(self, fb):
        top = fb.search("airflow supplier feeds", k=1)
        assert top[0][1]["id"] == "exp1.b1"

    def test_duplicate_ids_keep_the_first(self):
        base = fact_base.FactBase([
            {"id": "a", "text": "first", "kind": "x", "pinned": False},
            {"id": "a", "text": "second", "kind": "x", "pinned": False}])
        assert len(base) == 1 and base.get("a")["text"] == "first"

    def test_empty_base_searches_to_nothing(self):
        assert fact_base.FactBase([]).search("anything") == []

    def test_numbers_are_normalised(self):
        assert fact_base.numbers_in("1,000 rows, 91% and 3.5 hours.") == {"1000", "91", "3.5"}


class TestRetrievalPerJob:
    def test_pinned_first_then_the_relevant_facts(self, fb):
        facts = fb.for_job("OCR Engineer", "Tesseract receipts accuracy", k=2)
        ids = [f["id"] for f in facts]
        pinned = [f["id"] for f in fb.facts if f["pinned"]]
        assert ids[:len(pinned)] == pinned
        assert set(ids[len(pinned):]) <= {"proj1", "proj1.b1", "proj1.b2"}

    def test_irrelevant_facts_stay_out_when_the_slots_are_full(self, fb):
        ids = {f["id"] for f in fb.for_job("OCR Engineer", "Tesseract receipts accuracy", k=2)}
        assert "proj2.b1" not in ids, "watering roses has nothing to do with OCR"

    def test_free_slots_are_filled_with_other_verified_facts(self, fb):
        """A posting sharing no word with the facts still gets k of them."""
        facts = fb.for_job("Zzz", "qqq", k=3)
        assert len([f for f in facts if not f["pinned"]]) == 3


class TestExtraFacts:
    def test_example_file_loads_and_is_fictional(self):
        path = os.path.join(ROOT, "config", "candidate_facts.example.json")
        assert "FICTIONAL" in json.load(open(path, encoding="utf-8"))["_comment"]
        facts = fact_base.load_extra_facts(path)
        assert [f["id"] for f in facts] == ["extra.degree", "extra.metric1"]
        assert facts[0]["pinned"] is True

    def test_missing_or_broken_file_adds_nothing(self, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("{not json")
        assert fact_base.load_extra_facts(str(tmp_path / "nope.json")) == []
        assert fact_base.load_extra_facts(str(bad)) == []

    def test_build_merges_profile_and_extras(self, tmp_path):
        extra = tmp_path / "facts.json"
        extra.write_text(json.dumps({"facts": [{"text": "Ran a 10 km race"}]}))
        base = fact_base.build(PROFILE, facts_path=str(extra))
        assert base.get("extra1")["text"] == "Ran a 10 km race"
        assert base.get("exp1.b1")

    def test_real_facts_file_is_gitignored(self):
        lines = open(os.path.join(ROOT, ".gitignore"), encoding="utf-8").read().splitlines()
        assert "config/candidate_facts.json" in lines

    def test_tests_never_read_the_real_files(self):
        assert "config/" not in fact_base.FACTS_PATH
        assert "config/" not in fact_base.PROFILE_PATH


# --- the draft prompts -----------------------------------------------------------

def _captured_prompt(generate):
    seen = {}

    class Client:
        def chat(self, messages, **kw):
            seen["prompt"] = messages[0]["content"]
            return "text"

    generate(Client())
    return seen["prompt"]


class TestPromptsUseRetrievedFacts:
    def test_letter_gets_facts_with_ids(self):
        prompt = _captured_prompt(lambda c: dg._generate_cover_letter(
            c, PROFILE, "OCR Engineer", "Acme", "Zurich", "Tesseract receipts", 90))
        assert "[proj1.b2] Project Receipt Reader: 91% field accuracy on 150 receipts" in prompt
        assert "the ONLY facts you may use" in prompt
        assert "never print them" in prompt

    def test_letter_gets_only_the_facts_it_is_given(self):
        facts = [{"id": "edu1", "text": "Education: BSc", "kind": "education", "pinned": True}]
        prompt = _captured_prompt(lambda c: dg._generate_cover_letter(
            c, PROFILE, "OCR Engineer", "Acme", "Zurich", "Tesseract", 90, facts=facts))
        assert "[edu1] Education: BSc" in prompt
        assert "Airflow pipeline" not in prompt and "watering" not in prompt

    def test_summary_gets_facts_with_ids(self):
        prompt = _captured_prompt(lambda c: dg._generate_summary(
            c, PROFILE, "Data Engineer", "Acme", "airflow pipelines postgres"))
        assert "[exp1.b1] Data Engineering Intern at Fictional Logistics AG: Built an Airflow" in prompt


# --- the verifier agent ----------------------------------------------------------

class TestVerifier:
    def test_supported_claim_citing_a_retrieved_fact(self, fb):
        client = Scripted([[search("airflow supplier feeds")],
                           [mark("Loads 12 supplier feeds with Airflow", True, ["exp1.b1"])],
                           [FINISH], "done"])
        r = cv.verify_draft(client, "I load 12 supplier feeds with Airflow.", fb)
        assert r["status"] == "checked"
        assert r["to_confirm"] == []
        assert r["claims"][0]["verdict"] == cv.SUPPORTED

    def test_citing_a_fact_never_retrieved_is_not_support(self, fb):
        client = Scripted([[mark("Holds a BSc", True, ["edu1"])], [FINISH], "done"])
        r = cv.verify_draft(client, "I hold a BSc.", fb)
        assert r["claims"][0]["verdict"] == cv.TO_CONFIRM
        assert "search_facts" in r["claims"][0]["rail"]

    def test_unknown_fact_id_is_not_support(self, fb):
        client = Scripted([[search("bsc")], [mark("Holds an MSc", True, ["edu9"])],
                           [FINISH], "done"])
        r = cv.verify_draft(client, "I hold an MSc.", fb)
        assert r["claims"][0]["verdict"] == cv.TO_CONFIRM

    def test_a_changed_number_is_caught_even_when_the_model_waves_it_by(self, fb):
        client = Scripted([[search("airflow supplier feeds")],
                           [mark("Loads 30 supplier feeds", True, ["exp1.b1"])],
                           [FINISH], "done"])
        r = cv.verify_draft(client, "I load 30 supplier feeds.", fb)
        assert r["claims"][0]["verdict"] == cv.TO_CONFIRM
        assert "30" in r["claims"][0]["rail"]

    def test_unsupported_claim_is_flagged_never_rewritten(self, fb):
        client = Scripted([[search("kubernetes")],
                           [mark("Deployed on Kubernetes", False, [], "no fact names Kubernetes")],
                           [FINISH], "done"])
        r = cv.verify_draft(client, "I deployed it on Kubernetes.", fb)
        (item,) = r["to_confirm"]
        assert item["claim"] == "Deployed on Kubernetes"
        assert item["reason"] == "no fact names Kubernetes"
        assert set(item) == {"claim", "verdict", "fact_ids", "reason", "rail"}, \
            "no field for a correction: the candidate decides"

    def test_a_number_the_agent_skipped_is_flagged(self, fb):
        client = Scripted([[FINISH], "done"])
        r = cv.verify_draft(client, "I cut costs by 70%. I like Python.", fb)
        (item,) = r["to_confirm"]
        assert item["claim"] == "I cut costs by 70%."
        assert "not covered" in item["rail"]

    def test_numbers_from_the_posting_are_not_claims(self, fb):
        client = Scripted([[FINISH], "done"])
        r = cv.verify_draft(client, "Your team of 200 builds logistics software.", fb,
                            job_text="We are 200 people in Basel.")
        assert r["to_confirm"] == []

    def test_api_failure_leaves_the_draft_unverified(self, fb):
        client = Scripted([RuntimeError("HTTP 429 exceeded_current_quota_error")])
        r = cv.verify_draft(client, "I hold a BSc.", fb)
        assert r["status"] == "incomplete"
        assert "429" in r["error"]

    def test_step_cap_without_finish_is_incomplete(self, fb):
        client = Scripted([[search("x")]] * 3)
        r = cv.verify_draft(client, "I hold a BSc.", fb, max_iterations=3)
        assert r["status"] == "incomplete"
        assert r["stopped_reason"] == "iteration_cap"
        assert client.calls == 3

    def test_final_answer_without_finish_is_incomplete(self, fb):
        r = cv.verify_draft(Scripted(["done"]), "I hold a BSc.", fb)
        assert r["status"] == "incomplete"

    def test_decision_log_records_every_step(self, fb):
        client = Scripted([[search("bsc business administration")],
                           [mark("Holds a BSc", True, ["edu1"])], [FINISH], "done"])
        r = cv.verify_draft(client, "I hold a BSc.", fb)
        assert [e["step"] for e in r["log"]] == ["search", "mark", "finish"]
        assert "edu1" in r["log"][0]["hits"]
        assert r["usage"]["prompt_tokens"] > 0


class TestLexicalBaseline:
    def test_stated_fact_is_supported(self, fb):
        assert cv.lexical_verify("Built an Airflow pipeline that loads 12 supplier feeds",
                                 fb) == (cv.SUPPORTED, "exp1.b1")

    def test_changed_number_is_flagged(self, fb):
        assert cv.lexical_verify("Built an Airflow pipeline that loads 30 supplier feeds",
                                 fb)[0] == cv.TO_CONFIRM

    def test_unknown_technology_is_flagged(self, fb):
        assert cv.lexical_verify("Deployed on Kubernetes", fb)[0] == cv.TO_CONFIRM


# --- evaluation --------------------------------------------------------------------

class TestEvaluation:
    def test_eval_set_is_fictional_and_labelled(self):
        _, cases = claim_eval.load_eval()
        profile = json.load(open(os.path.join(claim_eval.EVAL_DIR, "profile.json")))
        assert "FICTIONAL" in profile["_comment"]
        labels = [c["label"] for c in cases]
        assert set(labels) == {"true", "invented"}
        assert labels.count("true") == 20 and labels.count("invented") == 18
        assert all(c.get("why") for c in cases if c["label"] == "invented")

    def test_score_counts_caught_and_false_alarms(self):
        m = claim_eval.score([
            {"text": "a", "label": "invented", "flagged": True},
            {"text": "b", "label": "invented", "flagged": False},
            {"text": "c", "label": "true", "flagged": True},
            {"text": "d", "label": "true", "flagged": False}])
        assert (m["caught"], m["invented"], m["false_alarms"], m["true"]) == (1, 2, 1, 2)
        assert m["missed"] == ["b"] and m["false_alarm_cases"] == ["c"]

    def test_lexical_baseline_numbers(self):
        """The numbers quoted in the README. If the eval set or the baseline
        changes, this fails and the README gets the new numbers."""
        fb, cases = claim_eval.load_eval()
        m = claim_eval.score(claim_eval.run_lexical(fb, cases))
        assert (m["caught"], m["invented"]) == (17, 18)
        assert (m["false_alarms"], m["true"]) == (7, 20)

    def test_readme_agent_numbers_match_the_committed_run(self):
        """The README quotes a live run; the run is in the repo, so the
        quote can be checked instead of trusted."""
        run = json.load(open(os.path.join(claim_eval.EVAL_DIR,
                                          "agent_run_2026-12-08.json")))
        m, api = run["metrics"], run["api"]
        readme = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
        assert run["mode"] == "agent" and api["incomplete"] == 0
        assert f"caught {m['caught']} of {m['invented']}" in readme
        assert f"falsely flagged {m['false_alarms']} of {m['true']}" in readme
        assert f"in {api['calls']} calls" in readme
        tokens = api["prompt_tokens"] + api["completion_tokens"]
        assert f"about\n{round(tokens / 1000)}k tokens" in readme

    def test_agent_eval_counts_an_unfinished_check_as_flagged(self):
        fb, cases = claim_eval.load_eval()
        two = [next(c for c in cases if c["label"] == "true"),
               next(c for c in cases if c["label"] == "invented")]
        client = Scripted([RuntimeError("down"), RuntimeError("down")])
        results, totals = claim_eval.run_agent_eval(client, fb, two)
        assert totals["incomplete"] == 2
        assert all(r["flagged"] for r in results), "unverified is never passed as true"


# --- wiring into document generation -------------------------------------------

class TestDocumentReview:
    def test_review_is_off_when_disabled(self, fb, monkeypatch):
        monkeypatch.setattr(dg, "CLAIM_CHECK", False)
        assert dg._review_claims(Scripted([]), fb, "s", "l", "")["status"] == "off"

    def test_client_without_tool_calling_is_skipped(self, fb):
        class ChatOnly:
            def chat(self, *a, **k):
                return "x"
        assert dg._review_claims(ChatOnly(), fb, "s", "l", "")["status"] == "skipped"

    def test_review_keeps_flags_and_prints_only_counts(self, fb, capsys):
        client = Scripted([[search("kubernetes")],
                           [mark("Deployed on Kubernetes", False, [], "not in facts")],
                           [FINISH], "done"])
        review = dg._review_claims(client, fb, "Summary.", "I deployed on Kubernetes.", "")
        assert review["status"] == "checked"
        assert review["to_confirm"][0]["claim"] == "Deployed on Kubernetes"
        out = capsys.readouterr().out
        assert "1 to confirm" in out
        assert "Kubernetes" not in out, "CI logs are public: counts only"

    def test_generated_folder_carries_the_review(self, tmp_path, monkeypatch):
        class Both(Scripted):
            def chat(self, *a, **k):
                return "Generated text."
        client = Both([[FINISH], "done"])
        ev = {"score": 90, "decision": "APPLY",
              "job": {"title": "Data Engineer", "company": "Acme", "location": "Basel",
                      "description": "airflow " * 400}}
        monkeypatch.setattr(dg.time, "sleep", lambda s: None)
        profile = {**PROFILE, "address": "x", "phone": "x", "email": "x@example.com",
                   "linkedin": "x", "github": "x"}
        folder = dg.generate_docs_for_job(client, profile, ev, str(tmp_path), mail=False)
        saved = json.load(open(os.path.join(folder, "ai_summary.json")))
        assert saved["claims_review"]["status"] == "checked"
        assert "log" in saved["claims_review"]


class TestReviewInTheEmail:
    def _folder(self, tmp_path, review):
        (tmp_path / "ai_summary.json").write_text(json.dumps({"claims_review": review}))
        return str(tmp_path)

    def test_flags_are_listed_and_escaped(self, tmp_path):
        html = email_notifier.claims_review_html(self._folder(tmp_path, {
            "status": "checked", "claims": 4,
            "to_confirm": [{"claim": "Led <b>five</b> engineers", "rail": None,
                            "reason": "not in facts"}]}))
        assert "To confirm before sending" in html
        assert "&lt;b&gt;five&lt;/b&gt;" in html
        assert "nothing was changed" in html

    def test_clean_review_says_so(self, tmp_path):
        html = email_notifier.claims_review_html(self._folder(
            tmp_path, {"status": "checked", "claims": 6, "to_confirm": []}))
        assert "all 6 claims match" in html

    def test_unfinished_review_is_never_shown_as_clean(self, tmp_path):
        html = email_notifier.claims_review_html(self._folder(
            tmp_path, {"status": "incomplete", "to_confirm": []}))
        assert "did not finish" in html

    def test_no_review_no_block(self, tmp_path):
        assert email_notifier.claims_review_html(str(tmp_path)) == ""

    def test_public_manifest_carries_counts_not_claims(self):
        src = open(os.path.join(ROOT, "agents", "doc_generator.py"), encoding="utf-8").read()
        manifest = src[src.index("manifest.append({"):src.index("save_json(DOCS_MANIFEST")]
        assert '"questions":' in manifest
        assert '"approval_id":' in manifest
        # Counts and ids only: no claim or question text in the manifest.
        assert "blocked.get(\"questions\")" in manifest
        assert '"question":' not in manifest
