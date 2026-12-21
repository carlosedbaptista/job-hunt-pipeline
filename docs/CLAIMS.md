# Claims matrix

This file maps the public claims made about this project in a CV or cover
letter to the evidence in this repository. A claim belongs here only when a
reader can verify it from code, tests, or a clearly labelled private-history
measurement. If a claim stops being true, change the claim or the code in the
same pull request.

| Claim | Evidence in this repo | Test or eval | Limit |
|---|---|---|---|
| Python pipeline on GitHub Actions finds and scores engineering roles in Switzerland and the UAE | `src/job_sources.py` registry, `agents/adzuna_ingestor.py`, `agents/ats_ingestor.py`, `src/email_ingestor.py`, `src/unified_ingestor.py`, `agents/decision_agent.py` | `tests/test_sources_schedule.py`, ingestion and relevance-gate tests | Adzuna is integrated for CH only (no UAE endpoint exists). UAE and Swiss alert sources and ATS boards are configurable: code and sender allowlists exist, alerts/boards are private-copy setup. The registry separates integrated, configurable and planned; nothing configurable is claimed as live. |
| Nothing is sent automatically to employers | Document and notification code sends only to the candidate; applying stays manual; external actions additionally require a recorded human approval (next row) | `tests/test_nothing_sent_to_employers.py`, `tests/test_approval_gate_storage.py` | The public release does not run data workflows. Real operation belongs in a private copy. |
| External actions require recorded human approval | `src/approval_gate.py`: pending/approved/rejected/revoked/expired/consumed state machine binding job, action and document SHA-256; single-use guarded executor; metadata-only audit trail; orchestrator tool is read-only | `tests/test_approval_gate_storage.py` blocking, expiry, revocation, hash-mismatch and single-use tests | No submission channel is wired behind the gate yet; the gate proves refusal and one-shot execution, not a live apply integration. |
| Operational state lives in private storage outside git | `src/private_storage.py`: configurable root, git-worktree roots refused, atomic owner-only writes, dry-run-first legacy migration with metadata manifest | `tests/test_approval_gate_storage.py` storage and migration tests; `tests/test_privacy_allowlist.py` | The destination is a local path the private copy provides (private volume or synced private directory); no hosted storage service is integrated. |
| Three tool-calling LLM agents on a small custom runtime, no framework | `src/agent_runtime.py`, `agents/decision_agent.py`, `agents/orchestrator_agent.py`, `agents/claim_verifier.py` | `tests/test_agent_runtime.py`, `tests/test_decision_agent.py`, `tests/test_orchestrator_agent.py` | Agents call Kimi only through the resilience layer below. |
| Kimi calls retry safely and fail closed | `src/model_resilience.py` classifies Kimi errors: transient errors (rate limit, 5xx, network) retry the same model with bounded backoff, permanent errors (auth, quota/billing, unknown model) are never retried and move to the optional fallback Kimi model on the same account, a run budget caps calls and priced spend, and every attempt leaves a metadata-only trace with latency, tokens and cost | `tests/test_model_resilience.py` | Kimi is the only model provider integrated. With no fallback model configured, a permanent Kimi error fails the call loudly instead of fabricating a score. |
| Deterministic rules in code have the final say | Language scan, mandatory-degree scan, truncated-text cap, intermediate-language cap and central-stack calibration in `agents/job_evaluator.py`; decision derivation in `src/utils.py` | `tests/test_calibration_guardrails.py`, scoring-consistency tests | Rules bound model mistakes; they do not make every score correct. |
| Full posting text is resolved on official routes before scoring, or the cap explains itself | `agents/posting_resolver.py` deterministic chain (official non-LinkedIn URL, ten public ATS boards, Adzuna API, official careers pages when a domain is known), `agents/description_enricher.py` mandatory stage plus evaluator gate, closed `fetch_full_posting_text` decision-agent tool with no arguments and no model-supplied URL, provenance (route, provider, host, outcome, reason, chars, SHA-256) on the record and digest, budget exhaustion recorded per job | `tests/test_full_text_resolution.py` fictional mocks: resolved hard-gate posting caps SKIP with blockers at model score 91, unresolved teaser caps 69/SKIP with attempts in record and digest, wrong-company and contradicting-location candidates refused, no linkedin.com fetch on any route including redirects and manual URLs, hostile fetched text caps at REVIEW, tool trace, budget reason recorded; decision eval 90/90 exact, 0 dangerous APPLY | Only official employer pages, public ATS boards and the already-integrated Adzuna API are claimed; LinkedIn and other aggregators are identity only and never fetched. Tenant ATS platforms without an official URL, unknown official domains and bot protection remain recorded failures capped at 69/SKIP. No new keyed or paid source is integrated. |
| Very good German and a missing central stack cannot inflate a score | `detect_language_requirement_tier` treats very good, excellent or verhandlungssicher German as hard and caps the displayed score below REVIEW, while German as an advantage (von Vorteil) does not cap; `detect_mandatory_degree_gap` caps a mandatory Master/Bachelor with no equivalent-experience route below REVIEW, while degree-or-equivalent wording does not cap; `apply_calibration_caps` caps one missing central stack at REVIEW and two or more below REVIEW; catalogue covers specialist platforms and mandatory languages/frameworks (Rust, Go, C++, Java and equivalents), extends via profile `central_stacks`, and optional mentions never cap | Fictional MTF-like regression in `tests/test_calibration_guardrails.py`; eligibility hardening in `tests/test_calibration_hardening.py` (fliessend/fließend/muttersprachlich hard German anywhere in the full text, client-facing German caps at REVIEW, explicit years, title seniority, mandatory certifications, citizenship/residence and disclosed salary cap against profile-declared facts and fail closed at REVIEW naming the missing profile fact when the compared fact is undeclared; insufficient posting text caps below REVIEW; advantage wording and equivalent-experience routes never cap) | The catalogue is readable and configurable, not a universal skills ontology; a stack outside it and the profile config does not cap. |
| RAG over past evaluations with BM25 refuses weak evidence | `agents/history_rag.py` (`retrieve`, `retrieve_grounded`, evidence floor); the decision agent exposes it as `search_past_evaluations` | `tests/test_history_rag.py`, decision-agent tests | Sparse BM25 by design. In the public release there is no private history corpus, so the tool refuses instead of inventing. |
| An audit found a 96/100 match hiding fluent German, fixed with a deterministic pre-scan | README audit section; full-text language scan in `agents/job_evaluator.py` | Language-tier and calibration tests | The 96/100 case and the wider audit numbers were measured on private operational history, not reproduced from public data. |
| Candidate facts in drafts come only from a verified fact base retrieved per job | `agents/fact_base.py` retrieves approved facts per posting; `agents/doc_generator.py` builds drafts from those facts plus non-factual addressing and voice context | `tests/test_fact_rag_claims.py` | "Candidate facts" is the precise scope. Name, target role, contact fields and voice reference are addressing or style context, not candidate achievements. |
| Claim verifier blocks unsupported claims end to end | `agents/claim_verifier.py` marks claims supported with fact ids or to confirm and never rewrites; `src/document_gate.py` blocks rendering, upload, delivery and approval requests on any to-confirm claim, unfinished check, deterministic rule violation (dash, Bachelor/Master wording, German above the configured level, availability outside the configured wording, photo on the cover letter) or open human question; verified bundles are hash-bound to a pending approval and any edit invalidates both | `tests/test_document_gate.py`, claim-verifier and fact-RAG tests | The gate proves refusal and hash binding with fictional data; no submission channel is wired behind the approval yet, and a verified draft still needs the human approval decision. |
| First eval caught 18 invented claims with no false alarms; keyword baseline had 7 of 20 false alarms | `evals/claims/cases.json`, `evals/claims/agent_run_2026-12-08.json`, `agents/claim_eval.py` | Test suite re-derives the keyword baseline | One live agent run on single labelled sentences with a fictional candidate. |
| Longer fictional drafts: keyword baseline catches 8 of 8 buried inventions, falsely flags 3 of 8 clean drafts | `evals/claims/drafts.json`, `agents/claim_eval.py --drafts` | `tests/test_document_gate.py` draft-eval tests re-derive both numbers | Lexical baseline only; no live agent run on the drafts is claimed, and 16 fictional drafts are a regression set, not a quality guarantee. |
| 700+ tests and CI (836 measured) | Test suite under `tests/`; `.github/workflows/tests.yml` | `tests/test_readme_claims.py` checks the README count against collection | The exact README count must be re-measured whenever tests are added or removed. |

| Read-only MCP server exposes pipeline evidence to agent clients | `src/mcp_server.py`: stdio JSON-RPC 2.0, protocol 2025-03-26/2024-11-05, closed set of four read-only tools (`search_past_evaluations` with BM25 weak-evidence refusal, `calibration_caps`, `shadow_report` metadata, `claims_matrix`), strict argument validation, structured errors, no write/send/approve/apply/profile tool | `tests/test_mcp_server.py` protocol, validation, refusal and subprocess stdio end-to-end tests with fictional data | Local stdio only: no network port, not wired into GitHub Actions, and search returns history metadata only when the operator points `JOB_HUNT_HISTORY_DIR` at a private history from a trusted client; in the public release it refuses. |
| Actionable notification with approval pendencies | `src/notification.py` builds one urgency-ordered payload (decisions, blocked documents with questions, pending approvals with expiry, visible failures); digest e-mail subject/top section carry it; file (private storage, default), console, email and candidate-configured https webhook adapters; metadata-only dispatch trace | `tests/test_notification_evals.py` urgency, adapter-failure and trace tests | No hosted channel is integrated or defaulted; webhook URL and channel selection are private-copy configuration, and delivery to a real inbox/webhook is not claimed from public tests. |
| Decision and prompt-injection evals are reproducible | `evals/decision/cases.json` (90 fictional cases, simulated model scores), `evals/injection/cases.json` (24 hostile including paraphrases, 16 clean), `agents/decision_eval.py`, `src/injection_guard.py` fencing plus REVIEW cap | Decision 90/90 exact with 0 dangerous APPLY; injection 24/24 flagged, 0/16 false alarms, 0 hostile reaching APPLY at score 100; re-derived in `tests/test_notification_evals.py` | Small labelled fictional sets; deterministic guard (strong patterns plus weak-signal combinations per sentence) can still be evaded by sufficiently novel phrasing; live model scoring quality is not measured by these evals. |
| Decision agent explains requirement by requirement; human feedback becomes anonymized eval cases | `src/evaluation_explanation.py` strict structured-output validation (summary, met/partial/missing/unknown verdicts with posting evidence and candidate evidence for met/partial, risks, angle); `agents/decision_agent.py` requires it in `record_decision` and caps invalid/missing explanations at REVIEW; digest renders why/verdicts/risks/angle; `record_feedback`/`export_eval_cases` store SHA-256 job hash, predicted versus human, closed-list reason category, score and verdict counts in private storage | `tests/test_evaluation_explanation.py` validation, APPLY cap, digest rendering and metadata-only feedback tests with fictional data | The explanation is model-proposed and code-validated for shape and evidence presence, not for truth; feedback cases are anonymized labels, and no precision number is claimed until a private run labels enough postings (shadow readiness bar). |
| Shadow-mode precision harness records prediction versus human decision without sending | `src/shadow_mode.py` joins latest prediction and human label per SHA-256 job hash in the private-storage `shadow` namespace; `agents/shadow_report.py` CLI for the private copy | `tests/test_shadow_mode.py` accuracy, false/missed APPLY, coverage, latest-wins and readiness tests | Harness only: no shadow precision number exists until a private run labels 30+ postings spanning 14+ days; posting text, titles and companies are never stored. |
| Weekday runs at 09:00, 14:00 and 19:00 Europe/Zurich | `src/schedule_logic.py`: pure slot logic, DST-correct, holidays included, idempotent slot keys, bounded grace for delayed triggers | `tests/test_sources_schedule.py` DST, weekend, holiday and idempotency tests | GitHub cron is UTC-only and this public release cannot write workflow files, so the private copy must wire the documented seasonal crons or tick-and-gate; the logic is proven, the private trigger is setup. |
| Source, dedup and confidence are auditable per run | Normalized schema with text/route confidence and source provenance in `src/job_sources.py`; counts-only run state from `src/unified_ingestor.py` | `tests/test_sources_schedule.py` run-state test | Counts and provenance only; posting and profile content never enter the run-state record. |
| Already applied or rejected jobs never return as a new decision | Ingestion consults the applications tracker in `src/deduplicator.py` (`filter_known_applications`) before scoring: company and title identity with location ignored, or the same posting URL; `recommended` alone does not block; known jobs are counted by tracker status in run state and the heartbeat; an unreadable tracker fails closed | `tests/test_known_applications_dedup.py` fictional multi-city rejected/sent, recommended, URL, missing and unreadable tracker tests | Only as complete as the tracker: an application never recorded there cannot be matched by company and title, and an aggregator naming itself instead of the employer matches only through the posting URL. |

## Final audit, 2026-12-12

Every row above was re-checked against the code, tests and evals at the
phase 9 merge `825bb52` (phases 7 to 9 included: final claim audit,
paraphrase-resistant injection guard with the generalized central-stack
cap, and the calibration fix that caps hard German and a mandatory
degree without an equivalent-experience route below REVIEW). Measured
at that merge: 733 tests, decision eval 23/23 exact with 0 dangerous
APPLY, injection eval 16/16 hostile flagged with 0/8 clean false alarms.
Phase 10 (2026-12-13) superseded those eval numbers: decision eval
65/65 exact, injection 24/24 hostile flagged with 0/16 clean false
alarms, draft baseline 8/8 caught with 3/8 clean false alarms, 752
tests, plus a shadow-mode harness whose precision is not claimed until
a private run labels 30+ postings over 14+ days.
Verdicts: agents, deterministic final say, calibration, German and
degree pre-scans, RAG refusal, fact base, blocking document gate,
approval gate, private storage, Kimi resilience, notification payload
and the eval numbers are supported as written, with the limits in the
table. Source coverage, weekday schedule and notification delivery are
supported as code plus private-copy setup, not as live public
operation, and must be worded that way. The test count is re-measured
in the same pull request that changes it. Phase 11 added the read-only
MCP server and the structured explanation/feedback contract below, and
re-measured the suite at 796 tests; the MCP claim is bounded to local
stdio evidence tools. The teaser-calibration fix (2026-12-17) caps
insufficient posting text below REVIEW, fails closed at REVIEW when a
stated hard requirement cannot be compared against an undeclared
profile fact, and re-measured the suite at 806 tests with the decision
eval at 80/80 exact. The full-text resolution change (2026-12-17) made
resolution mandatory before scoring on official routes only, removed the
LinkedIn guest fetch route entirely, and re-measured the suite at 822
tests with the decision eval at 82/82 exact, 0 dangerous APPLY.
The seniority calibration fix (2026-12-21) caps Staff-or-above title/body seniority below REVIEW against a documented mid-level default when max_seniority is undeclared, after a Staff role scored 72/REVIEW through the missing-field REVIEW cap; suite re-measured at 836 tests, decision eval 90/90 exact, 0 dangerous APPLY.

One market per application: the public claim that the source registry
covers Switzerland and the UAE stays true for the system, but a CV or
cover letter sent to one market must name only that market, so the
other market never reads as a plan B. Use the matching variant below;
do not merge them.

Recommended CV wording, Switzerland-only variant (safe for a recruiter
to verify here):

> Job-Matching Pipeline with LLM Agents, RAG and Guardrails (personal),
> github.com/carlosedbaptista/job-hunt-pipeline. Python pipeline that
> finds and scores engineering roles in Switzerland and prepares
> evidence for human review; nothing is sent automatically.
> Three tool-calling LLM agents on a small custom runtime, no framework:
> a decision agent investigates and scores each posting, an orchestrator
> runs the rest, and a claim verifier checks generated claims against
> verified facts. Deterministic rules in code have the final say. RAG
> over past evaluations (BM25) that refuses to answer when the evidence
> is weak. An audit found a 96/100 match that hid a fluent-German
> requirement; fixed with a deterministic pre-scan. Candidate facts in
> CV and cover-letter drafts come only from a verified fact base
> retrieved per job, unsupported claims block the draft before human
> review, external actions require recorded human approval, and a
> read-only MCP server exposes the pipeline evidence (past-evaluation
> search with refusal, calibration caps, claims matrix) to agent
> clients with no write or send tool. 700+
> tests and CI.

Recommended CV wording, UAE-only variant (safe for a recruiter to
verify here):

> Job-Matching Pipeline with LLM Agents, RAG and Guardrails (personal),
> github.com/carlosedbaptista/job-hunt-pipeline. Python pipeline that
> finds and scores engineering roles in the UAE and prepares
> evidence for human review; nothing is sent automatically.
> Three tool-calling LLM agents on a small custom runtime, no framework:
> a decision agent investigates and scores each posting, an orchestrator
> runs the rest, and a claim verifier checks generated claims against
> verified facts. Deterministic rules in code have the final say. RAG
> over past evaluations (BM25) that refuses to answer when the evidence
> is weak. An audit found a 96/100 match that hid a fluent-German
> requirement; fixed with a deterministic pre-scan. Candidate facts in
> CV and cover-letter drafts come only from a verified fact base
> retrieved per job, unsupported claims block the draft before human
> review, external actions require recorded human approval, and a
> read-only MCP server exposes the pipeline evidence (past-evaluation
> search with refusal, calibration caps, claims matrix) to agent
> clients with no write or send tool. 700+
> tests and CI.

Recommended cover-letter sentence (names no market, safe in either):

> My public job-matching pipeline applies the same discipline: LLM
> agents investigate and score, deterministic rules have the final say,
> a claim verifier blocks unsupported claims against verified facts,
> a read-only MCP server exposes that evidence to agent clients, and
> nothing is sent without recorded human approval.

Do not say: that UAE sources or the weekday trigger are live in this
public repo, that a submission channel exists behind the approval gate,
that notification reaches a real inbox or webhook by default, that the
MCP server is hosted, network-facing or able to write/send/approve, that the
eval numbers measure live model quality, or a test count above the
measured suite. Do not name both markets in one application. Older
wording that only said unsupported claims are
"flagged for human review" understates the current blocking gate.

## Public release versus private operation

This repository is the public release of the code, tests, fictional evals and
documentation. Operational history, profiles, approved facts, scores,
digests, trackers and generated documents belong in a private copy or private
storage and are blocked by `.gitignore` and
`tests/test_privacy_allowlist.py`. Numbers described as measured on private
history are reports from that operation, not artefacts a public reader can
recompute from this repository alone.
