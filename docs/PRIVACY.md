# Privacy: run this in a private repository

This pipeline works on **your** job search. It stores who you applied to,
how each posting scored, your drafted letters and your own facts. None of that
belongs in a public repository.

## The rule

**Use the template to get your own private copy. Never run the scheduled
workflows in a public repository or a public fork.**

1. Click **Use this template → Create a new repository** and choose **Private**.
   (A fork of a public repository is always public. Do not fork.)
2. Add your secrets in the private copy only (see `GITHUB_ACTIONS_SETUP.md`).

The three workflows that write data (`add-job`, `job-hunt-scheduler`,
`track-application`) check the repository visibility through the GitHub API
before doing anything and **stop with an error if the repository is public**.
The check fails closed: if visibility cannot be read, the run stops too.

## Where your data lives

| What | Where | Visible to |
|---|---|---|
| Postings, scores, evaluation history | Private storage (`PRIVATE_STORAGE_DIR`, outside any checkout); legacy `data/`/`digests/` in a private copy are gitignored and migratable | Anyone with access to that private storage |
| Shadow-mode records | Private storage `shadow/`; SHA-256 of the job key, decision labels, score and cap codes only, never posting text, titles or companies |
| Human feedback on evaluations | Private storage `shadow/feedback.jsonl`; SHA-256 job hash, predicted versus human decision, closed-list reason category, score, requirement-verdict counts and cap codes only. Explanation text, company, title and free-text notes are never accepted or stored, so exported eval cases carry no personal or posting content | Anyone with access to that private storage |
| Approvals and audit trail | Private storage `approvals/` + `audit/`; metadata only (ids, action, transitions, approver, document hash) | Anyone with access to that private storage |
| Document-gate trace | Private storage `trace/document_gate.jsonl`; metadata only (status, counts, rule codes, supported fact ids, draft/bundle hashes, approval id) | Anyone with access to that private storage |
| Blocked drafts | Gitignored generated folder `document_gate.json` with questions and violations; the draft text is not stored or delivered and no document is rendered | Anyone with access to the private copy |
| Applications tracker | Private storage; if kept in the private copy, `tracker/applications.db.enc`, encrypted with `TRACKER_KEY` | Holders of the key |
| Your profile and facts | GitHub secrets (`CANDIDATE_PROFILE_B64`, `CANDIDATE_FACTS_B64`) | Restored in CI only |
| Workflow logs | GitHub Actions | Anyone with repo access; public if the repo is public |
| MCP server (local stdio) | No storage of its own; `search_past_evaluations` reads `JOB_HUNT_HISTORY_DIR`, `shadow_report` reads private-storage `shadow/`, `claims_matrix` reads `docs/CLAIMS.md` | The local MCP client process you launch; results carry history company/title/score/decision metadata, so only point it at a private history from a trusted local client. No write, send, approve or profile tool exists, and no network port is opened |
| Kimi attempt trace | In-process metadata (model, latency, tokens, cost); no prompt or profile content | Wherever the private run logs it |

## Third-party data

Job postings are copyrighted by the employers and job boards that publish them,
and their terms of use apply. The MIT license of this code does **not** cover
them. Do not publish `data/raw_jobs/`.

Before ingesting from a job board, read its terms and keep within its API
limits. This project uses the Adzuna API through your own key, public
employer ATS board JSON, official employer posting and careers pages, and
job-alert e-mails you created manually. Full-text resolution before scoring
reads only those official routes; LinkedIn and other aggregator links are
identity only and are never fetched, including through redirects or a
manually supplied URL. Resolution provenance stored on a record is
metadata only (route, provider, host, outcome, reason, character count,
SHA-256, query-free source URL), never a second copy of the posting text.
It never automates browsing, saving, messaging or applying on LinkedIn or
any other social network; alert senders are allowlisted in
`src/job_sources.py` and only those e-mails are read.

## What gets sent to the language model

Posting text, your profile and your facts are sent to Kimi (Moonshot), the
only model provider integrated in this pipeline. Retries and the optional
fallback Kimi model resend the same request to the same provider; no other
model provider receives it. Read Moonshot's data policy before using real
personal data. Nothing is ever sent to employers: the system only prepares
drafts, and you send them yourself.

The Kimi attempt trace (`src/model_resilience.py`) records operational
metadata only: model, outcome, error class, latency, token counts and cost.
It never records prompts, completions, profile fields or keys. The
document-gate trace is the same shape: status, counts, rule codes,
supported fact ids and hashes, never claim or draft text. Blocked-draft
questions, which do quote the unsupported claim, stay in the gitignored
generated folder and the candidate's own digest e-mail. The notification
payload (job titles, blocked questions, pending approval ids) goes only
to the candidate's own configured channels and private storage; its
dispatch trace records urgency, counts and channel outcomes only. A
webhook, if configured, receives that payload at the candidate's own
https endpoint, so treat that endpoint as private infrastructure.

## Applications and GDPR-style rules

A job search tracker contains personal data about you and, through recruiter
names and e-mails, about other people. If you are covered by GDPR or similar
law, keep the repo private, keep recruiter data to what you need and delete it
when the search is over.

## Private storage and migration

`src/private_storage.py` is the door for operational state: approvals,
audit trail, run state, history and shadow-mode records. Set `PRIVATE_STORAGE_DIR` to a private
volume, encrypted folder or synced private directory. The default is a
per-user data directory. A root inside any git worktree is refused, even a
private repository: committed operational data lives in git history
forever, and deleting the file later does not delete the history.

Legacy operational directories (`data/`, `digests/`, `tracker/`,
`generated_docs/`) migrate with
`migrate_legacy_operational_data(source, storage)`: dry-run by default,
returning a metadata manifest (relative path, size, SHA-256) and copying
nothing. A real run copies into `history/legacy/` in private storage and
never deletes the source. Removing the old copies, and rewriting any git
history that already contains them, stays a deliberate human step.

## Public release boundary

The public repository is code, tests, fictional evals and documentation only.
`.gitignore` blocks `data/`, `digests/`, `tracker/` and `generated_docs/`, and
`tests/test_privacy_allowlist.py` fails if operational paths or secret-shaped
values become tracked. Force-adding operational data is a privacy incident,
not a shortcut.
