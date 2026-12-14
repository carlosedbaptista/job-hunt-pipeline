# GitHub Actions setup

Everything runs in GitHub Actions. There is no server, and nothing needs to
run on your machine.

The LLM is **Kimi (Moonshot)**, and only Kimi. Model calls go through a
resilience layer (`src/model_resilience.py`): bounded retries for transient
errors, an optional fallback Kimi model, a run budget and an attempt trace.
Nothing in this pipeline calls the Anthropic API, and there is no
`ANTHROPIC_API_KEY`; an earlier version of this document told you to create
one, which was wrong and has been removed.

## Secrets

*Settings → Secrets and variables → Actions*

| Secret | Required | What it is |
|---|---|---|
| `KIMI_API_KEY` | yes | platform.moonshot.ai. Must have balance: with none, every evaluation returns ERROR and the run fails loudly on purpose. Optional variables: `KIMI_MODEL`, `KIMI_MODEL_FALLBACK`, `MODEL_RUN_MAX_CALLS`, `MODEL_RUN_MAX_COST_USD` |
| `KIMI_BASE_URL` | optional | Only to force `.ai` vs `.cn` |
| `ADZUNA_APP_ID`, `ADZUNA_APP_KEY` | yes | Job search. Free tier is 100 calls/day |
| `GMAIL_SENDER`, `GMAIL_APP_PASSWORD`, `GMAIL_RECIPIENT` | yes | Digest, alerts and document delivery. The password is a 16-character App Password, not your Gmail password |
| `CANDIDATE_PROFILE_B64` | yes | `config/candidate_profile.json` in base64. Without it the evaluator exits 1 rather than scoring against a generic profile |
| `CANDIDATE_PHOTO_B64` | optional | CV photo |
| `CV_MODEL_B64`, `CL_MODEL_B64` | optional | Voice references for the generated documents |
| `OUTCOME_NOTES_B64` | optional | base64 of the local gitignored `tracker/outcome_notes.json` -- the private dismissal/motivation signals. Without it the run simply scores without them |
| `GDRIVE_REFRESH_TOKEN_B64` | optional | Drive upload. See `config/GDRIVE_SETUP.md` |
| `GDRIVE_PARENT_FOLDER_ID` | optional | Drive root folder id |
| `NOTIFY_CHANNELS`, `NOTIFY_WEBHOOK_URL` | optional | Actionable notification adapters beyond the digest e-mail: `file` (private storage, default), `console`, `webhook` (https URL you control). Pass as workflow variables in the private copy; no hosted channel is defaulted |

Generate the base64 values (Git Bash), and note `-w0`: a wrapped value breaks
the restore step.

```bash
base64 -w0 config/candidate_profile.json   # CANDIDATE_PROFILE_B64
base64 -w0 config/photo.jpg                # CANDIDATE_PHOTO_B64
base64 -w0 config/cv_model.txt             # CV_MODEL_B64
base64 -w0 config/cover_letter_model.txt   # CL_MODEL_B64
base64 -w0 tracker/outcome_notes.json      # OUTCOME_NOTES_B64 (optional)
```

These files are gitignored. The repository is **public**: nothing carrying
personal data belongs in it.

`OUTCOME_NOTES_B64` is how the private outcome signals (why jobs were
dismissed, why others were applied to) reach CI without ever being
committed: the file stays gitignored locally, the secret carries the
base64, and the restore step warns and continues when it is absent. Re-sync
it whenever the local file changes:

```bash
base64 -w0 tracker/outcome_notes.json | gh secret set OUTCOME_NOTES_B64
```

## Workflows

| Workflow | Trigger | What it does |
|---|---|---|
| `job-hunt-scheduler.yml` | Weekday slots 09:00/14:00/19:00 Europe/Zurich (private-copy wiring below), or manual | The daily pipeline |
| `tests.yml` | every push and PR | pytest and compileall. No secrets |
| `add-job.yml` | manual | Evaluate one posting you paste in, and generate CV/CL if it scores APPLY |
| `track-application.yml` | manual | Record that you applied, or a recruiter reply |

All three that write to the repository share the `job-hunt-repo-write`
concurrency group: `tracker/jobs.db` is a binary SQLite file and two
concurrent writers cannot be merged.

## Sources and schedule in the private copy

Source registry and honest status live in `src/job_sources.py` and
`docs/CLAIMS.md`. Integrated today: Adzuna for Switzerland
(`ADZUNA_COUNTRY=ch`; Adzuna publishes no UAE endpoint) and
official-route verification. Configurable, meaning code exists and your
private copy opts in: employer ATS boards and manually created alert
e-mails for Switzerland and the UAE. Nothing automates LinkedIn browsing,
saving, messaging or applying; alerts are created by you, by hand, and
only the resulting e-mails are read.

To enable ATS boards, set the repository variable (not a secret):

```text
ATS_BOARDS=greenhouse:<slug>,lever:<slug>,ashby:<slug>
```

and add one step before the unified ingestor in your private scheduler
workflow, passing `ATS_BOARDS` through `env:`:

```yaml
      - name: Fetch configured ATS boards
        env:
          ATS_BOARDS: ${{ vars.ATS_BOARDS }}
        run: python agents/ats_ingestor.py
```

Run slots are 09:00, 14:00 and 19:00 Europe/Zurich, Monday to Friday,
including public holidays and travel. `src/schedule_logic.py` is the
pure, DST-tested source of truth. GitHub cron is UTC-only, and the
automation maintaining this public release cannot write workflow files,
so wire one of these in the private copy:

1. **Preferred, tick and gate.** Trigger hourly (or every 30 minutes) on
   weekdays, persist completed slot keys in private storage, and run the
   pipeline only when `schedule_logic.should_run(now, completed_keys)`
   returns a slot; record its key on success. Delayed or duplicated
   triggers then run nothing twice, and DST needs no seasonal edits.
2. **Seasonal UTC crons.** Winter (CET): `0 8 * * 1-5`, `0 13 * * 1-5`,
   `0 18 * * 1-5`. Summer (CEST): `0 7 * * 1-5`, `0 12 * * 1-5`,
   `0 17 * * 1-5`. Swap them at each DST change, or keep both sets and
   gate on `should_run` so the off-season triggers no-op.


## Approval gate and private storage in the private copy

Operational state (approvals, audit trail, run state, history, shadow-mode records) belongs in
private storage outside git: set `PRIVATE_STORAGE_DIR` to a path on a
private volume or synced private directory that the private copy can
reach, and pass it (plus optional `APPROVAL_TTL_HOURS`, default 72)
through the workflow `env:` blocks. A root inside any git worktree is
refused by `src/private_storage.py`, so pointing it at the checkout fails
loudly instead of committing operational data. The public release cannot
write workflow files, so this wiring is private-copy setup, like the
schedule and budget variables above.

External actions require a recorded human approval bound to the job, the
action and the document hash. Agents may request; only you approve:

```bash
python src/approval_gate.py list --state pending
python src/approval_gate.py approve <approval_id> --approver <you>
python src/approval_gate.py revoke <approval_id> --approver <you>
```

Approvals expire, are single-use, and a document edited after approval no
longer matches its hash, so execution blocks. Verified document bundles
request their pending approval automatically from the document gate
(`src/document_gate.py`), bound to the bundle hash of the exact draft and
rendered files; blocked drafts request nothing and deliver nothing. Pass
`DOCUMENT_GERMAN_LEVEL` / `DOCUMENT_AVAILABILITY_PHRASE` through the
workflow `env:` blocks only when they should override the profile values. Legacy `data/`, `digests/`,
`tracker/` and `generated_docs/` migrate dry-run-first with
`migrate_legacy_operational_data` in `src/private_storage.py`; see
`docs/PRIVACY.md`.

## Running it by hand

*Actions → Job Hunt Daily Pipeline → Run workflow*, with three inputs, all
off by default and never set by the scheduled runs:

| Input | Use |
|---|---|
| `skip_ingestion` | Reuse the batch already fetched. Calls no external API |
| `reevaluate` | Re-score jobs already marked as seen |
| `max_evaluations` | Cap LLM calls for this run. Use 3-5 when testing |

The first two exist because Adzuna's free tier is 100 calls a day and one run
spends 21, so on a day of testing there is no budget for a second fetch; and
because cross-run deduplication otherwise leaves a second run with nothing to
score. Together they make the whole pipeline runnable any number of times for
the cost of the LLM calls alone.

## Checking a run

Four lines in the log tell you whether it worked:

```
Relevance gate: N clearly off-target ... dropped before scoring
Description enricher: N/M descriptions are TRUNCATED
  Recovered the full posting for N/M from the employers' own job boards
DONE: N jobs | APPLY: n | REVIEW: n | SKIP: n | ERROR: n
```

`ERROR` above zero usually means the Kimi key has no balance. Quota and
auth errors are not retried; rate-limit and 5xx errors retry a bounded
number of times. If every evaluation fails the run exits 1 deliberately, so
a silent billing lapse cannot quietly destroy three weeks of job
discovery.

## Cost

GitHub Actions is free for public repositories. The pipeline spends about
four minutes per run.

Adzuna: 21 search calls per run, 63 per weekday at three runs, against a free tier of 100 (plus at most 36 enrichment lookups). The
posting resolver costs no Adzuna quota at all -- it reads the employers' own
ATS boards, which are different hosts.

Kimi: evaluations are capped by `MAX_EVALUATIONS_PER_RUN` (30) jobs per
run, plus re-scores near a decision threshold and the orchestrator's bounded
slice. Transient Kimi errors (rate limit, 5xx) retry the same model at most
three attempts; permanent errors (auth, quota, unknown model) are not
retried and move to the optional `KIMI_MODEL_FALLBACK` model. In the
private copy, pass `KIMI_MODEL_FALLBACK`, `MODEL_RUN_MAX_CALLS` and
`MODEL_RUN_MAX_COST_USD` through the workflow `env:` blocks (the public
release workflows pass `KIMI_MODEL` only, because the automation that
maintains this release cannot write workflow files). Set the budget
variables for a hard
per-run ceiling on Kimi attempts and priced spend; a cost cap refuses
unpriced models instead of guessing. Every attempt is traced with model,
latency, tokens and cost, never prompt or profile content.
