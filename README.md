# Job Hunt Pipeline

[![Tests](https://github.com/carlosedbaptista/job-hunt-pipeline/actions/workflows/tests.yml/badge.svg)](https://github.com/carlosedbaptista/job-hunt-pipeline/actions/workflows/tests.yml)

A pipeline that finds engineering roles in Switzerland and the UAE, has
tool-using LLM agents investigate and score them against a candidate profile
with structured JSON output, and drafts a tailored CV and cover letter for the
ones worth applying to. This public release ships the code, tests and
fictional evals, and runs no data workflow. Running it on a weekday
schedule requires private-copy wiring: your own private repository,
secrets, profile, sources, storage and notification channels, set up as
documented in `GITHUB_ACTIONS_SETUP.md` and `EMAIL_SETUP.md`. Nothing
here runs unattended out of the box. No server.

**It drafts; it never applies.** No application, e-mail or form ever goes to
an employer: every message the pipeline sends goes to the candidate's own
inbox, and applying stays a manual step. External actions are not merely
absent, they are gated: `src/approval_gate.py` records a human approval
bound to one job, one action and one document hash, and the guarded
executor refuses to run without a live one.
[`tests/test_nothing_sent_to_employers.py`](tests/test_nothing_sent_to_employers.py)
fails the build if that stops being true.

The interesting part is not that it works. It is what happened when I audited
it after three months.

This repository is the **public release** of the code, tests, fictional evals
and documentation. The operation that produced the audit numbers below runs
in a private copy: profiles, approved facts, scores, digests, trackers and
generated documents are never tracked here. Numbers measured on that private
history are labelled as such; everything else can be checked from this repo.
The claim-by-claim evidence map is [`docs/CLAIMS.md`](docs/CLAIMS.md).

---

## The audit

The pipeline had been running for months and looked healthy: jobs in, scores
out, a digest every morning (the schedule at the time; the current private
setup is three weekday runs). Then I measured what the model was actually
being shown.

**917 of 917 job descriptions were exactly 500 characters long, every one cut
mid-sentence** (measured on the private operational history). The job board's API truncates them. What survives is the
opening pitch; what is lost is the requirements list, which is where the
disqualifiers live.

One posting made the cost concrete. An "AI Software Engineer" role scored
**82/100 — APPLY** on its 500-character teaser. On the full text it scored
**58 — SKIP**, because the posting demands five years of full-stack
development, three years of applied ML and a B.Sc.

The model was never wrong. It was handed 12% of the posting.

Across the whole history, **every score above the APPLY threshold had been
given on truncated or absent text**. Ten out of ten.

---

## What the fix required

The obvious repair — scrape the employer's careers page — does not work, and
proving that mattered more than guessing. The aggregator's detail page is
JavaScript-rendered with no outbound link in its HTML; its apply URLs answer
403; the employer's own site answers 403 to a CI runner; the Swiss public job
API returns its SPA shell for every path.

But employers mostly do not host their own postings. They use an applicant
tracking system, and every major ATS publishes a public JSON board carrying
the complete text with no bot protection.

Resolution is mandatory before scoring, not best effort after it. For every
posting whose stored text is absent, short or truncated,
[`agents/posting_resolver.py`](agents/posting_resolver.py) runs a
deterministic chain in order: the record's official non-LinkedIn URL, the
employer's public ATS board guessed from its name (Greenhouse, Lever, Ashby,
SmartRecruiters, Recruitee, Workable, Personio, Breezy, Teamtailor,
BambooHR), the Adzuna API (its own text is truncated, so it can repair an
absent description to a capped teaser but never counts as full text), and
the employer's official careers pages when an official domain is known from
the record. LinkedIn links are identity only and are never fetched, on any
route, including redirects and manually supplied URLs; the same holds for
the other aggregators. No new keyed or paid source is invented: tenant ATS
platforms (Workday, SuccessFactors, iCIMS, Taleo) without an official URL,
an unknown official domain, or bot protection end as a recorded failure,
not a guess. The decision agent also has a closed remedy tool,
`fetch_full_posting_text`, which takes no arguments and no URL and re-runs
the same chain for that posting record only.

**Measured hit rate: 40%** over 40 real postings (private-history
measurement). Two rules keep the other
60% from becoming a subtler version of the same bug:

- a provider counts only if its payload **validates as a job board**. Personio
  answers HTTP 200 with an identical 1.6 MB marketing page for *any* slug,
  invented ones included, so trusting status codes would have "resolved"
  every company on earth;
- identity is matched, not assumed: a title match below 0.78 is
  **rejected**, a payload naming a different company is refused even on an
  exact title, and a contradicting location refuses the candidate. Handing
  the evaluator a different job's requirements would be confidently,
  invisibly wrong;
- every attempt leaves provenance (route, provider, host, outcome, reason,
  character count, SHA-256 of accepted text) on the record and in the
  digest, including jobs the per-run budget never reached, which record
  `resolve_budget_exhausted` instead of vanishing. Fetched text stays
  untrusted data: it is fenced for the model and a posting flagged by the
  injection guard caps at REVIEW.

A miss is the ordinary case, and it is not a failure: the job keeps its
teaser, stays flagged as low-confidence, and caps below REVIEW with the
reason recorded, so it can never sit in the REVIEW band as if evaluated,
reach APPLY or trigger document generation. Half-knowledge that announces
itself is trustworthy. Confident half-knowledge is what produced the 82,
and a later 72/REVIEW on a teaser whose full text demanded five years and
fluent German is what moved the cap from REVIEW to below it.

---

## Guardrails, because the model is not the authority

The LLM scores jobs, writes the CV summary and the cover letter, and drafts
follow-ups — and it now also deliberates, through the agents below. Its
output is never trusted as-is.

The evaluator itself is now an agent, and the run around the jobs has one
too — both described in *The agent layer* below. What has not changed is
this section: the guardrails below remain enforced in code around whatever
the agents propose. One of them, the borderline re-sampling, is now the
rules-mode mechanism, since the agent investigates instead of re-sampling.

**The decision is derived in code, not read from the model.** A mandatory
German requirement is detected by a deterministic scan of the full posting.
In agent mode, which the scheduled runs use, that scan alone locks the
decision at SKIP regardless of the score; in the `rules` fallback its evidence
is injected into the prompt and the model must list it as a hard blocker.
Before that scan existed, a C1-German clause sitting past the excerpt window
let a disqualifying job score 96/100.

**Score noise is real and is bought off only where it matters.** Five
identical calls on one posting returned 55, 55, 55, 35 and 45 — twenty points
of drift on byte-identical input. It cannot be tuned away: the model rejects
every temperature setting but 1. It also mostly does not matter, since all
five still agreed on SKIP. It matters on a threshold, where the same job
becomes APPLY or REVIEW depending on which sample arrived. So a score landing
within one standard deviation of a boundary is scored three times and the
median kept — about 14% of jobs, at two extra calls each.

**A failed API call is an ERROR with a null score, never a number.** If every
evaluation that reached the API fails, the run exits non-zero rather than
committing a database that would mark three weeks of jobs as "already seen".
That guard once counted postings with no text (never sent to the API) as
successes, and a ten-week Kimi outage (HTTP 429, September to December 2026)
ran green because of it. It now counts only real attempts, the provider's
error message is kept in the record, and a job whose call failed is released
from the seen list so the next run tries it again.

**Nothing in a generated document is invented.** When the cover letter
described "a guardrail firing too late in the sequence" — a plausible detail
that never happened — the fix was not a sterner prompt. It was noticing that
the generator passed the model a project *title* and no facts. Forbidding
invention cannot work while the facts are withheld.

So the facts are no longer handed over as loose profile text. They are a
fact base ([`agents/fact_base.py`](agents/fact_base.py)): one short line per
approved fact, each with an id (`exp1.b2`, `edu1`), built from the gitignored
profile plus an optional gitignored file of extra approved facts. For each
job, BM25 retrieval ranks them against the posting, and the CV summary and
cover letter prompts receive a pinned backbone plus the top 12, and nothing
else about the candidate. Then the draft is checked claim by claim, by the
third agent below.

---

## The agent layer

Three of the stages are not scripts but agents — an LLM in a loop with tools,
built on a small custom runtime ([`src/agent_runtime.py`](src/agent_runtime.py))
with no framework.

The **decision agent** investigates every posting before scoring it: the full
text, a deterministic scan for mandatory languages over that full text, the
candidate profile, how past applications turned out, and how similar jobs
scored before through BM25 RAG over past evaluations
([`agents/history_rag.py`](agents/history_rag.py)), which refuses to return
weak evidence instead of letting the model over-read it. Deterministic
calibration caps also fence the score itself: very good German is a hard
language requirement, one missing central stack (specialist platform or mandatory language such
as Rust or Go, configurable per profile; optional mentions never cap)
caps the job at REVIEW, and two or more cap it below REVIEW. It commits through a mandatory decision tool, and the record
keeps its rationale and every tool call it made. What it cannot do is defined
in code: the guardrails above fence whatever it proposes.

Its conversation is capped, and a capped investigation earns one reserved
call to commit with what it has. The cap is measured, not guessed: on the
first agent-mode run, three evaluations filled every iteration with the five
informational tools and starved the decision — identical traces, a design
bug, fixed the same morning.

The **orchestrator** makes the run-level calls a fixed YAML chain cannot:
whether to generate documents, fire alerts, draft follow-ups, or spend
leftover budget re-scoring last week's borderline jobs. Its floor is code —
any failure runs the legacy stage chain, so a bad orchestrator day is
indistinguishable from the pipeline before it existed. Every private run writes an orchestrator log in its private storage: what it
looked at, what it did, why. Those logs are operational data and are not
tracked in this public release. Its toolbox is closed and least-privilege:
it can read how many approvals are waiting on the human, but no tool can
approve, reject or submit anything.

The **claim verifier** ([`agents/claim_verifier.py`](agents/claim_verifier.py))
reads every generated CV summary and cover letter before the candidate does.
It splits the draft into claims, searches the fact base for each, and marks
it supported (citing fact ids) or *to confirm*. It never rewrites anything.
Since phase 5 it is a blocking gate, not advice
([`src/document_gate.py`](src/document_gate.py)): a draft with an
unsupported claim, an unfinished check, a deterministic rule violation
(em/en dash in the candidate's texts, Bachelor/Master degree wording,
German above the configured real level, availability outside the
configured exact wording, a photo on the cover letter) or an open
question for the human is not rendered, uploaded or delivered at all.
The human gets the questions, never a silently rewritten draft, and
stale files from an earlier verified run are removed so they cannot be
delivered by accident. Code holds three rails the model cannot talk
past: a "supported" verdict must cite a fact that the search actually
returned, every number in it must appear in that fact, and any number in
the draft that no claim covers is flagged anyway. A verified bundle is
bound by hash to the approval gate: the pending approval names the
bundle hash of the exact draft and rendered files, and any later edit
invalidates verification and approval together. Gate trace is metadata
only: counts, rule codes, supported fact ids and hashes.

It is measured, not assumed. [`evals/claims/`](evals/claims/) holds a
fictional candidate and 38 labelled sentences, 20 true (5 of them
paraphrased) and 18 invented: changed numbers, upgraded titles and language
levels, swapped facts, a technology the facts never name.
[`agents/claim_eval.py`](agents/claim_eval.py) reports invented sentences
caught and true sentences falsely flagged. The keyword baseline, with no
model at all, catches 17 of 18 inventions but falsely flags 7 of 20 true
sentences, every paraphrase among them; the test suite re-derives those
numbers on every push. The agent, in one live run on Kimi (2026-12-08,
[kept in the repo](evals/claims/agent_run_2026-12-08.json)), caught 18 of 18
and falsely flagged 0 of 20, paraphrases included, in 165 calls and about
111k tokens. That is one run on single sentences written by the same hand
as the verifier, so phase 5 added longer, messier fictional drafts
([`evals/claims/drafts.json`](evals/claims/drafts.json)): 8 clean drafts
and 8 with one buried invented claim each. The keyword baseline catches
8 of 8 invented drafts and falsely flags 3 of 8 clean ones, re-derived
by the test suite on every push; no live agent run on the drafts is
claimed. The number to watch remains the one from the candidate's own
reviews.

Evaluation and orchestration are switches, not bets:
`EVALUATION_MODE=rules` and `ORCHESTRATION_MODE=rules` restore the
deterministic pipeline. The claim check is not a switch any more:
`CLAIM_CHECK=0` blocks document generation at the gate instead of
delivering unchecked documents.

The candidate's own signals stay his. Jobs he dismisses (with a reason) and
his reasons for applying live in a gitignored file, reach CI through a base64
secret, and enter the scorer's prompt only as aggregates. They are never
committed, never in the tracker database, never on the dashboard — the
repository is public, and job-hunt strategy is not public data.

---

## Measuring before fixing

Broad search queries multiplied intake by 7.7 and brought the noise with it:
consulting, marketing and M&A roles, each costing an LLM call before being
correctly rejected. The obvious fix was a keyword blacklist built from the
lowest-scoring titles.

Ranked by mean score, the two worst keywords in the entire history were
`praktikum` and `werkstudent` — German for *internship* and *working
student*, the exact roles the search targeted at the time (it has since moved
to AI software engineering roles). They scored low because those
particular postings did not fit, not because the words signal noise. The
blacklist would have deleted the entire German-language funnel, silently.

The gate that shipped is a conjunction instead: a non-technical *function*
with no technical term anywhere in the title. Validated against all 278
scored titles, it drops 13%, and the highest score among everything it drops
is 35, half the REVIEW threshold (private-history measurement). The public
test suite pins the gate behaviour on fictional titles; the 278-title
measurement itself is not recomputable from this public release.

---

## Sources and schedule

Every posting enters through one normalized schema
([`src/job_sources.py`](src/job_sources.py)): company, title, location,
inferred country (`CH`/`AE`, never guessed), description, URL, source,
and two confidence marks. Text confidence separates no text, teaser and
full text; route confidence separates the employer's official posting
route from an aggregator redirect. Cross-source dedup keeps the richest
text, prefers the official route, and records every contributing source,
so a later audit can trace source, dedup, confidence and decision. The
unified ingestor writes those as counts-only run state, never posting or
profile content. Before scoring, ingestion also consults the applications
tracker: a job already applied to or rejected from is filtered out in any
city variant (company and title identity, location ignored, or the same
posting URL) and counted by tracker status in the run state, so it never
comes back as a fresh REVIEW or APPLY decision. A tracker that exists but
cannot be read stops the run instead of silently re-presenting history.

| Source | Markets | Method | Status |
|---|---|---|---|
| Adzuna | CH | Official API (`country=ch`) | Integrated |
| Employer ATS boards (Greenhouse/Lever/Ashby) | CH, AE | Official route, public board JSON | Configurable via `ATS_BOARDS` |
| LinkedIn / Indeed / Glassdoor alerts | CH, AE | Manually created alert e-mails | Configurable |
| jobs.ch / jobup.ch / SwissDevJobs / job-room.ch / XING alerts | CH | Manually created alert e-mails | Configurable |
| Bayt / GulfTalent / NaukriGulf alerts | AE | Manually created alert e-mails | Configurable |
| Official-route verification | CH, AE | Employer ATS validation | Integrated |

Run slots are 09:00, 14:00 and 19:00 Europe/Zurich, Monday to Friday,
including public holidays and travel. [`src/schedule_logic.py`](src/schedule_logic.py)
is the pure, DST-tested source of truth with idempotent slot keys;
`GITHUB_ACTIONS_SETUP.md` documents exactly how the private copy wires
it, because GitHub cron is UTC-only and this public release cannot write
workflow files.

---

## Approval gate and private storage

Human approval is recorded state, not a promise. An agent may request
approval for one external action (`submit_application`,
`send_email_to_employer`, `send_followup_to_employer`, `upload_document`,
`external_contact`); only the human approves, through the gate CLI in the
private copy:

```bash
python src/approval_gate.py request --job-id <id> \
  --action submit_application --document path/to/CV.pdf
python src/approval_gate.py approve <approval_id> --approver <you>
python src/approval_gate.py list --state pending
```

The approval binds the job, the action and the SHA-256 of the exact
document bytes. Edit the document after approving and the hash no longer
matches: execution is blocked. Approvals expire (72 hours by default,
`APPROVAL_TTL_HOURS`), can be rejected or revoked, and are single-use: the
guarded executor consumes the approval before running, so a crash halfway
through an external action can never silently retry it. The audit trail
records metadata only: ids, action, transitions, timestamps, approver and
document hash, never document or posting content.

Approvals, audit trail, run state and history live in private storage
([`src/private_storage.py`](src/private_storage.py)), outside git by
construction. `PRIVATE_STORAGE_DIR` points at a private volume or synced
private directory; the default is a per-user data directory. A root inside
any git worktree is refused, public or private, because operational data
committed to a private repository still lives in git history forever.
Writes are atomic with owner-only permissions. Legacy `data/`, `digests/`,
`tracker/` and `generated_docs/` directories migrate with a dry-run-first,
metadata-manifest copy that never deletes the source; see
[`docs/PRIVACY.md`](docs/PRIVACY.md).

---

## Notification and evals

Each run builds one short, actionable notification
([`src/notification.py`](src/notification.py)) instead of only a digest
wall: jobs worth a decision first, documents blocked at the claim gate
with their open questions, approvals pending with time to expiry, and
visible failures. Urgency is deterministic: `urgent` when an approval
expires within 24 hours or something failed, `attention` when a decision
is waiting, `quiet` as proof of life. The digest e-mail subject and top
section carry this payload; adapters also write it to private storage
(the safe default), console, or a candidate-configured https webhook
(`NOTIFY_CHANNELS`, `NOTIFY_WEBHOOK_URL`). No hosted channel is invented
or defaulted, unknown channels and adapter failures are reported, and
the dispatch trace is metadata only. Nothing is sent to employers and no
adapter can approve or submit.

Two fictional, reproducible evals guard the decision layer
(`python agents/decision_eval.py`, no model or network): 90 labelled
decision cases where a simulated model score, including inflated ones,
must still land on the labelled APPLY/REVIEW/SKIP after calibration caps
(hard German such as verhandlungssicher or very good, and a mandatory
Master/Bachelor with no equivalent-experience route, cap the displayed
score below REVIEW; German as an advantage and degree-or-equivalent do
not cap), the hard-language lock, blocker filtering and the low-confidence cap
(90/90 exact, 0 dangerous APPLY), and 40 prompt-injection cases where
hostile posting text tries to move the score, decision, rules, tools,
approval or profile disclosure (24/24 hostile flagged, including paraphrased steering, 0/16 clean false
alarms, 0 hostile reaching APPLY at a simulated score of 100). Posting
text is fenced as untrusted data in prompts and tool results, and a
flagged posting is capped at REVIEW for the human. Limits: small
labelled sets, deterministic guard (strong patterns plus weak-signal
combinations) that novel phrasing can still evade, no live model scoring
measured here. Eligibility hardening pins the misses behind those cases:
title or body seniority above the candidate ceiling (Staff, Principal,
Lead, Head, Distinguished, Fellow cap below REVIEW; Senior caps at
REVIEW) never depends on the private max_seniority field being filled:
undeclared, a documented mid-level default applies and the cap reason
names it, after a Staff role with a fitting stack scored 72/REVIEW
through the missing-field REVIEW cap. Hard German includes fliessend,
fließend and muttersprachlich anywhere in
the full text, including a final line; client-facing German with no stated
level caps at REVIEW; explicit required years (minimum/at least/
mindestens phrasing in English and German, ranges at their lower bound),
title seniority, mandatory certifications, citizenship or residence
requirements and disclosed salary below a floor cap against the facts the
profile declares, and a stated requirement whose compared fact is not
declared fails closed at REVIEW naming the missing profile fact, so an
undeclared field neither invents a candidate fact nor passes silently.
Insufficient posting text caps below REVIEW. German as an advantage and a degree
with an equivalent-experience route never cap. The expanded decision set also caught a real bug: a
degree stated as "preferred but not required" capped the score, because
the word required survived the negation; the detector now strips negated
mandatory phrases before deciding, and the case stays in the eval.

The decision agent's explanation is structured, not a paragraph to trust:
`record_decision` must carry a summary, per-requirement verdicts
(met/partial/missing/unknown) with posting evidence and, for met/partial,
candidate evidence, plus risks and the application angle
(`src/evaluation_explanation.py`). Validation is strict and in code:
unknown fields, evidence-free met claims or a missing explanation cap the
job at REVIEW with the errors recorded, so an unauditable recommendation
never reaches APPLY. The digest prints the why, the requirement verdicts,
the risks and the angle. The human's verdict on an evaluation feeds back
as anonymized metadata only (`agents/shadow_report.py feedback` /
`export-cases`): predicted versus human, a closed-list reason category,
score and verdict counts under a SHA-256 job hash, never company, title,
posting text or a free-text note. Exported disagreements are labelled
eval cases for the next calibration change.

Shadow mode measures the next thing the fictional evals cannot: whether
predictions match the human's own decisions over real weeks, without
sending anything. The private copy records each prediction and, later,
the human decision for the same posting (`src/shadow_mode.py`,
`agents/shadow_report.py`); only a SHA-256 of the job key, the labels,
score and cap codes enter private storage, never posting text, titles or
companies. The report gives accuracy, false APPLY, missed APPLY,
per-class precision/recall and labelling coverage, and only calls itself
ready for review at 30+ labelled postings spanning 14+ days. Until a
private run reaches that bar, no shadow precision number is claimed.

## MCP server: read-only evidence for agent clients

[`src/mcp_server.py`](src/mcp_server.py) is a Model Context Protocol
server on stdio (newline-delimited JSON-RPC 2.0, protocol 2025-03-26 /
2024-11-05, no new dependency) so an MCP client such as Claude Code or an
IDE can query the pipeline's own evidence from an agent session. The tool
set is closed and read-only, annotated as such, with strict argument
validation (unknown keys and wrong types are rejected, never coerced) and
structured errors:

- `search_past_evaluations`: BM25 RAG over past evaluations, refusing with
  `insufficient evidence` below the same evidence floor as the decision
  agent. History comes from `JOB_HUNT_HISTORY_DIR` (default
  `data/history`); in this public release there is no corpus, so it
  refuses instead of inventing.
- `calibration_caps`: the deterministic score ceilings for a posting text,
  as a pure function of score, text and caller-declared skills/years/
  seniority. It reads no candidate profile.
- `shadow_report`: shadow-mode prediction-versus-human metadata from
  private storage; counts and labels only.
- `claims_matrix`: the rows of [`docs/CLAIMS.md`](docs/CLAIMS.md), so a
  client can check what may be claimed before repeating it.

There is deliberately no tool that writes, sends, approves, applies or
reads the candidate profile and facts: least privilege is the feature,
not a missing endpoint. Run it locally with `python3 src/mcp_server.py`
and point your MCP client at that command. Only run it against a private
copy's history from a trusted local client, because search results carry
company, title, score and decision metadata from that history; see
[`docs/PRIVACY.md`](docs/PRIVACY.md). It is not wired into GitHub Actions
and opens no network port.

---
## Architecture

```
Private copy on GitHub Actions (wiring required, see
  GITHUB_ACTIONS_SETUP.md; weekday slots 09:00/14:00/19:00
  Europe/Zurich, slot logic in src/schedule_logic.py, DST-correct;
  this public release runs no data workflow)
  |
  |-- Adzuna ingestor        official API, country=ch, 21 queries,
  |                          one default location, 30 km radius
  |-- Gmail IMAP             manually created job-alert e-mails (CH + UAE)
  |-- ATS ingestor           configured Greenhouse/Lever/Ashby boards
  |-- Local parser           regex + BeautifulSoup, no API
  |
  |-- Unified ingestor       one normalized schema, text/route confidence,
  |                          cross-source dedup with provenance, run-state
  |                          counts, dedup (SQLite, 21-day window), gate,
  |                          cost cap applied BEFORE marking jobs as seen
  |-- Posting resolver       mandatory full-text chain before scoring:
  |                          official URL, ATS boards, Adzuna, official
  |                          careers; LinkedIn identity only, never fetched
  |-- Decision agent         tool-using; APPLY/REVIEW/SKIP with rationale,
  |                          safety rails enforced in code
  |-- Orchestrator           run-level judgement: docs, alerts, follow-ups, re-scores
  |
  |-- Digest + dashboard
  |-- Document generator     tailored CV and cover letter, PDF and .docx,
  |                          written from facts retrieved per job (BM25)
  |-- Claim verifier         tool-using; blocking document gate with
  |                          deterministic rules and open questions
  |-- Approval gate          recorded human approval, single-use,
  |                          bound to job + action + document hash
  |-- Private storage        approvals/audit/state/history/shadow outside git;
  |                          git-worktree roots refused
  |-- Kimi resilience        bounded retries, optional fallback Kimi
  |                          model, run budget, attempt trace
  |-- MCP server (local stdio, read-only evidence tools;
  |                          not in Actions, no network port)
  |-- Google Drive (OAuth2, drive.file scope)
  '-- Gmail SMTP
```

| | |
|---|---|
| Language | Python 3.11 |
| LLM | Kimi (Moonshot), `kimi-k2.6`, optional fallback Kimi model |
| Storage | SQLite, JSON artefacts, private storage outside git for approvals/audit/state |
| Documents | fpdf2, python-docx |
| CI | GitHub Actions; pytest on every code push and pull request |
| Tests | 836, LLM mocked, no network |

---

## Cost control

The job API's free tier is 100 calls a day. At three weekday runs the
search spends 63 of them (21 queries, one location, three runs) and
description enrichment at most 36 more. The arithmetic is asserted by a test, not left in a comment, because it
is exactly the kind of thing one innocent extra query breaks.

The LLM cap is applied *before* jobs are marked as seen. An earlier version
marked everything seen and then evaluated the first 30, so jobs 31 and beyond
were silently swallowed forever.

Kimi is the only model provider integrated. Its calls go through a
resilience layer (`src/model_resilience.py`): transient errors (rate limit,
5xx, network) retry the same model a bounded number of times, permanent
errors (auth, quota, unknown model) are never retried and move to the
optional fallback Kimi model on the same account, and if Kimi does not
answer at all the call raises with Kimi's own explanation rather than
fabricating a score. An optional run budget caps model calls and, when
prices are configured in `config/model_pricing.json`, known spend. Every
attempt leaves a trace row with model, latency, tokens and cost, never
prompt or profile content.

Agent mode spends more model calls by design: an investigated job costs
typically five to six calls instead of one (nine at the hard cap plus the
reserved finalization call), and the orchestrator adds a bounded slice on
top. The brakes are in code, not in prompts: a 30-job evaluation cap, a hard
iteration limit per conversation, and a re-score budget the orchestrator
cannot exceed no matter what it asks for.

Identity is a cost too. Until 2026-08-25 an alias (`iudexnc` vs `Iudex Non
Calculat`) or a board-padded title (`AI Engineer (80%-100%) - Zurich`) let
one posting enter twice and pay two evaluations. Dedup is now two-layer — a
strengthened hash, then a compatibility scan — and the migration proved the
point, finding and merging three hidden duplicate pairs in the seen-jobs
table.

---

## Setup

Full instructions: [`GITHUB_ACTIONS_SETUP.md`](GITHUB_ACTIONS_SETUP.md) ·
Drive: [`config/GDRIVE_SETUP.md`](config/GDRIVE_SETUP.md)

```bash
git clone https://github.com/carlosedbaptista/job-hunt-pipeline.git
cd job-hunt-pipeline
pip install -r requirements-dev.txt
python -m pytest tests/ -q
```

The candidate profile, photo and document voice references are kept out of
this repository and restored in CI from base64 secrets. Model configuration
is environment-only: `KIMI_API_KEY`, optional `KIMI_MODEL` and
`KIMI_MODEL_FALLBACK`, and the optional run budget
`MODEL_RUN_MAX_CALLS` / `MODEL_RUN_MAX_COST_USD` (see `.env.example`).
Operational state goes to `PRIVATE_STORAGE_DIR` (outside any checkout;
approval lifetime is `APPROVAL_TTL_HOURS`, default 72). Document rules
read the real German level from the profile `language_levels` (or
`DOCUMENT_GERMAN_LEVEL`) and the exact availability wording from the
profile `availability_phrase` (or `DOCUMENT_AVAILABILITY_PHRASE`); a
draft stating either without that configuration blocks with a question
instead of guessing.

**Run your own copy in a private repository.** Use *Use this template → Private*;
never fork it, because forks of public repositories are public. The workflows
that write data refuse to run in a public repository. Details:
[`docs/PRIVACY.md`](docs/PRIVACY.md).

---

## Running it by hand

The manual workflow takes three inputs, all off by default and never set by
the scheduled runs: `skip_ingestion` reuses the batch already fetched,
`reevaluate` re-scores jobs already seen, and `max_evaluations` caps the LLM
calls. Together they make the whole pipeline runnable any number of times
without spending job-board quota — which is the difference between a system
you can test and one you can only hope about.

Two switches round it out: `EVALUATION_MODE` and `ORCHESTRATION_MODE`
(`agent` or `rules`) decide who evaluates and who orchestrates.

And [`agents/history_rag.py`](agents/history_rag.py) makes the private
evaluation history interrogable, both as a manual command and as the decision
agent's `search_past_evaluations` tool: BM25 retrieval over the records, then
an answer grounded only in the sources it found, with a refusal below the
evidence floor, because the no-invention rule applies to RAG too. In this
public release there is no history corpus, so it refuses rather than
inventing one. The
Moonshot API has no embeddings endpoint (verified via `/v1/models`), so the
retriever is sparse by design and sits behind one function for a future
dense swap.

---

## Limitations

Read these before you adopt it.

- **It drafts, it never sends.** Nothing goes to an employer or a form. That is
  a design rule, not a missing feature. The approval gate records the human
  decision an external action would need; wiring a real submission channel
  behind it remains a deliberate, separate step.
- **Source coverage is explicit, not magic.** Adzuna covers Switzerland
  through its official API and publishes no UAE endpoint. UAE coverage
  comes from manually created alert e-mails (LinkedIn, Indeed, Glassdoor,
  Bayt, GulfTalent, NaukriGulf) and employer ATS boards the private copy
  configures in `ATS_BOARDS`. `src/job_sources.py` registers every source
  with its method and honest status (integrated, configurable or planned);
  an unconfigured source ingests nothing and is never claimed as live.
  No source automates browsing, saving, messaging or applying on a social
  network.
- **Tuned for one search.** The defaults come from a software and AI search in
  German-speaking Switzerland: German-level rules, Swiss permit handling,
  commuting distance in km. They are reference values to adapt, not neutral
  truths.
- **One model provider: Kimi.** A fallback Kimi model can be configured on
  the same account, but an account-level failure (no balance, suspension)
  still stops evaluations, loudly. Scoring quality depends on the Kimi
  model you configure; the guardrails bound its mistakes, they do not
  remove them.
- **Scores are a triage aid.** A score ranks postings for your attention. It is
  not a prediction of an interview.
- **Cost and quotas.** Each run spends LLM tokens and Adzuna quota. See
  *Cost control* above and set the per-run caps.
- **GitHub Actions only.** There is no hosted version and no UI beyond the
  generated dashboard and the local read-only MCP server above. Notification channels beyond e-mail and private
  storage are adapters the private copy configures; none is live by default.
- **Injection guard is deterministic, not a model.** It combines strong
  patterns with weak semantic signal families that flag only in
  combination within a sentence, after unicode and spacing
  normalization. Sufficiently novel hostile phrasing can still evade
  it. The
  eligibility caps, document gate and approval gate do not depend on it,
  and a flagged posting still reaches the human capped at REVIEW.

## License

Code: [MIT](LICENSE). Job postings you ingest belong to their publishers and are
not covered by this license.

---

*Built by [Carlos Baptista](https://linkedin.com/in/carlosedbaptista).*
