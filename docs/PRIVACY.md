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
| Postings, scores, evaluation history | `data/`, `digests/` in your private copy or private storage; gitignored by default | Anyone with access to that private copy/storage |
| Applications tracker | Private storage; if kept in the private copy, `tracker/applications.db.enc`, encrypted with `TRACKER_KEY` | Holders of the key |
| Your profile and facts | GitHub secrets (`CANDIDATE_PROFILE_B64`, `CANDIDATE_FACTS_B64`) | Restored in CI only |
| Workflow logs | GitHub Actions | Anyone with repo access; public if the repo is public |
| Kimi attempt trace | In-process metadata (model, latency, tokens, cost); no prompt or profile content | Wherever the private run logs it |

## Third-party data

Job postings are copyrighted by the employers and job boards that publish them,
and their terms of use apply. The MIT license of this code does **not** cover
them. Do not publish `data/raw_jobs/`.

Before ingesting from a job board, read its terms and keep within its API
limits. This project uses the Adzuna API through your own key, public
employer ATS board JSON for boards you configure, and job-alert e-mails
you created manually. It never automates browsing, saving, messaging or
applying on LinkedIn or any other social network; alert senders are
allowlisted in `src/job_sources.py` and only those e-mails are read.

## What gets sent to the language model

Posting text, your profile and your facts are sent to Kimi (Moonshot), the
only model provider integrated in this pipeline. Retries and the optional
fallback Kimi model resend the same request to the same provider; no other
model provider receives it. Read Moonshot's data policy before using real
personal data. Nothing is ever sent to employers: the system only prepares
drafts, and you send them yourself.

The Kimi attempt trace (`src/model_resilience.py`) records operational
metadata only: model, outcome, error class, latency, token counts and cost.
It never records prompts, completions, profile fields or keys.

## Applications and GDPR-style rules

A job search tracker contains personal data about you and, through recruiter
names and e-mails, about other people. If you are covered by GDPR or similar
law, keep the repo private, keep recruiter data to what you need and delete it
when the search is over.

## Public release boundary

The public repository is code, tests, fictional evals and documentation only.
`.gitignore` blocks `data/`, `digests/`, `tracker/` and `generated_docs/`, and
`tests/test_privacy_allowlist.py` fails if operational paths or secret-shaped
values become tracked. Force-adding operational data is a privacy incident,
not a shortcut.
