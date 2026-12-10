# Claims matrix

This file maps the public claims made about this project in a CV or cover
letter to the evidence in this repository. A claim belongs here only when a
reader can verify it from code, tests, or a clearly labelled private-history
measurement. If a claim stops being true, change the claim or the code in the
same pull request.

| Claim | Evidence in this repo | Test or eval | Limit |
|---|---|---|---|
| Python pipeline on GitHub Actions finds and scores engineering roles | `agents/adzuna_ingestor.py`, `agents/unified_ingestor.py`, `agents/decision_agent.py`, `.github/workflows/job-hunt-scheduler.yml` | Ingestion, relevance-gate and decision-agent tests | Default scope is the Zurich area and one job board plus e-mail alerts. Switzerland-wide and UAE sources are a later phase, not a current claim. |
| Nothing is sent automatically to employers | Document and notification code sends only to the candidate; applying stays manual | `tests/test_nothing_sent_to_employers.py` | The public release does not run data workflows. Real operation belongs in a private copy. |
| Three tool-calling LLM agents on a small custom runtime, no framework | `src/agent_runtime.py`, `agents/decision_agent.py`, `agents/orchestrator_agent.py`, `agents/claim_verifier.py` | `tests/test_agent_runtime.py`, `tests/test_decision_agent.py`, `tests/test_orchestrator_agent.py` | Agents call Kimi only through the resilience layer below. |
| Kimi calls retry safely and fail closed | `src/model_resilience.py` classifies Kimi errors: transient errors (rate limit, 5xx, network) retry the same model with bounded backoff, permanent errors (auth, quota/billing, unknown model) are never retried and move to the optional fallback Kimi model on the same account, a run budget caps calls and priced spend, and every attempt leaves a metadata-only trace with latency, tokens and cost | `tests/test_model_resilience.py` | Kimi is the only model provider integrated. With no fallback model configured, a permanent Kimi error fails the call loudly instead of fabricating a score. |
| Deterministic rules in code have the final say | Language scan, truncated-text cap, intermediate-language cap and central-stack calibration in `agents/job_evaluator.py`; decision derivation in `src/utils.py` | `tests/test_calibration_guardrails.py`, scoring-consistency tests | Rules bound model mistakes; they do not make every score correct. |
| Very good German and a missing central stack cannot inflate a score | `detect_language_requirement_tier` treats very good or excellent German as hard; `apply_calibration_caps` caps one missing specialist stack at REVIEW and two or more below REVIEW | Fictional MTF-like regression in `tests/test_calibration_guardrails.py` | The specialist-stack list is deliberately small and readable, not a universal skills ontology. |
| RAG over past evaluations with BM25 refuses weak evidence | `agents/history_rag.py` (`retrieve`, `retrieve_grounded`, evidence floor); the decision agent exposes it as `search_past_evaluations` | `tests/test_history_rag.py`, decision-agent tests | Sparse BM25 by design. In the public release there is no private history corpus, so the tool refuses instead of inventing. |
| An audit found a 96/100 match hiding fluent German, fixed with a deterministic pre-scan | README audit section; full-text language scan in `agents/job_evaluator.py` | Language-tier and calibration tests | The 96/100 case and the wider audit numbers were measured on private operational history, not reproduced from public data. |
| Candidate facts in drafts come only from a verified fact base retrieved per job | `agents/fact_base.py` retrieves approved facts per posting; `agents/doc_generator.py` builds drafts from those facts plus non-factual addressing and voice context | `tests/test_fact_rag_claims.py` | "Candidate facts" is the precise scope. Name, target role, contact fields and voice reference are addressing or style context, not candidate achievements. |
| Claim verifier flags unsupported claims | `agents/claim_verifier.py` marks claims supported with fact ids or to confirm and never rewrites | Claim-verifier and fact-RAG tests | A check that does not finish is reported as unfinished, never as clean. |
| First eval caught 18 invented claims with no false alarms; keyword baseline had 7 of 20 false alarms | `evals/claims/cases.json`, `evals/claims/agent_run_2026-12-08.json`, `agents/claim_eval.py` | Test suite re-derives the keyword baseline | One live agent run on single labelled sentences with a fictional candidate. Real drafts are longer and messier. |
| 600+ tests and CI (639 measured in phase 2) | Test suite under `tests/`; `.github/workflows/tests.yml` | `tests/test_readme_claims.py` checks the README count against collection | The exact README count must be re-measured whenever tests are added or removed. |

## Public release versus private operation

This repository is the public release of the code, tests, fictional evals and
documentation. Operational history, profiles, approved facts, scores,
digests, trackers and generated documents belong in a private copy or private
storage and are blocked by `.gitignore` and
`tests/test_privacy_allowlist.py`. Numbers described as measured on private
history are reports from that operation, not artefacts a public reader can
recompute from this repository alone.
