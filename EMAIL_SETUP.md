# Email notification setup (private copy, optional)

Email is one optional notification channel for a private copy of this
pipeline. This public release runs no data workflow and sends no email:
nothing here is wired automatically, and no inbox or webhook is
defaulted. The safe default channel is `file`, which writes the
actionable run payload to private storage (see `docs/PRIVACY.md`).

What the email carries, when you wire it in your private copy, is the
payload built by `src/notification.py` and rendered by
`agents/email_notifier.py`:

- Subject: the actionable summary, for example
  `Job Hunt: Decisions waiting - 2 to decide, 1 approval(s) pending, 1 blocked`.
  Quiet runs keep a heartbeat subject, so a missing email means the
  private run is down, not that the market was quiet.
- Body, decision first: jobs worth deciding, documents blocked at the
  claim gate with their open questions, approvals pending with time to
  expiry, and visible failures. Urgency is deterministic: `urgent`,
  `attention` or `quiet`.
- Verified document files may be attached for the candidate. Blocked
  drafts are announced with their questions and no files.
- The recipient is always the candidate. Nothing is sent to employers,
  and no notification adapter can approve or submit anything.

## Secrets (private copy only)

Set these in your private repository under
*Settings, Secrets and variables, Actions*, or in your local
environment. Never commit them, and never set them in this public
repository.

| Secret | Required for email | What it is |
|---|---|---|
| `GMAIL_SENDER` | yes | The Gmail address that sends the digest |
| `GMAIL_APP_PASSWORD` | yes | A 16-character Gmail App Password (requires 2-Step Verification), not your Gmail password. Create one at https://myaccount.google.com/apppasswords |
| `GMAIL_RECIPIENT` | yes | The candidate inbox that receives the digest |

The same three values also let the private copy read manually created
job-alert e-mails over IMAP. Alerts are created by you on each board;
nothing automates browsing, saving, messaging or applying.

Optional side channels, selected with `NOTIFY_CHANNELS` (comma list of
`file`, `console`, `webhook`; email itself is sent by the notifier, not
by the side-channel dispatcher):

| Variable | What it is |
|---|---|
| `NOTIFY_CHANNELS` | Default `file` (private storage). Unknown names and adapter failures are reported, never swallowed |
| `NOTIFY_WEBHOOK_URL` | An https URL you control, required only when `webhook` is selected |

Pass these as workflow variables or environment in the private copy.
The dispatch trace is metadata only: urgency, counts, channel names
and ok/error type.

## Wiring in the private copy

The private workflow must pass the secrets to the notifier step
explicitly. Shape of the step, to adapt in your private copy only:

```yaml
      - name: Send email notification
        if: always()
        env:
          GMAIL_SENDER: ${{ secrets.GMAIL_SENDER }}
          GMAIL_APP_PASSWORD: ${{ secrets.GMAIL_APP_PASSWORD }}
          GMAIL_RECIPIENT: ${{ secrets.GMAIL_RECIPIENT }}
          NOTIFY_CHANNELS: ${{ vars.NOTIFY_CHANNELS }}
          NOTIFY_WEBHOOK_URL: ${{ vars.NOTIFY_WEBHOOK_URL }}
        run: python agents/email_notifier.py
```

Schedule wiring (weekday slots 09:00, 14:00 and 19:00 Europe/Zurich)
is documented in `GITHUB_ACTIONS_SETUP.md`. This public release cannot
write workflow files, so the trigger, the secrets and the channel
selection are private-copy setup, not live public operation.

## Test locally (optional)

With a digest already generated in your private copy:

```bash
export GMAIL_SENDER="you@gmail.com"
export GMAIL_RECIPIENT="you@gmail.com"
export GMAIL_APP_PASSWORD="<16-character app password>"
python agents/email_notifier.py
```

The notifier refuses to re-send a stale digest, and reports missing
configuration instead of pretending to send.

## Troubleshooting

- `GMAIL_SENDER and/or GMAIL_RECIPIENT not set`, or
  `GMAIL_APP_PASSWORD not set`: the step did not receive the secrets.
  Check the private repository secrets and the step `env:` block.
- Authentication failure: regenerate the App Password, confirm
  2-Step Verification is on, and paste the 16 characters without
  spaces.
- Email in spam: mark the sender as a trusted contact in the
  recipient inbox.
- No email on a quiet day: the heartbeat should still arrive. Its
  absence means the private run failed before the notifier; check the
  Actions tab of the private copy.
