"""
email_ingestor.py  —  Fetches job alert emails from Gmail via IMAP (App Password)
"""

import email
import imaplib
import json
import os
from datetime import datetime, timedelta, timezone
from email.header import decode_header

from dotenv import load_dotenv

load_dotenv()

GMAIL_SENDER = os.environ.get("GMAIL_SENDER", "")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "")

PROCESSED_EMAILS_FILE = "digests/processed_email_ids.json"

# One registry (src/job_sources.py) owns the alert sources for both
# Switzerland and the UAE; this allowlist is derived from it so ingestion
# and documentation cannot drift. Alerts are created manually by the
# candidate; this code only reads the resulting e-mails from Gmail.
try:
    from job_sources import alert_sender_domains
except ImportError:  # pragma: no cover
    from src.job_sources import alert_sender_domains

JOB_ALERT_SENDERS = list(alert_sender_domains())


def decode_header_value(value: str) -> str:
    parts = decode_header(value)
    decoded = []
    for part, charset in parts:
        if isinstance(part, bytes):
            decoded.append(part.decode(charset or "utf-8", errors="ignore"))
        else:
            decoded.append(part)
    return " ".join(decoded)


def extract_body(msg) -> tuple[str, str]:
    html_body = ""
    text_body = ""

    if msg.is_multipart():
        for part in msg.walk():
            content_type = part.get_content_type()
            if content_type == "text/html" and not html_body:
                payload = part.get_payload(decode=True)
                if payload:
                    html_body = payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
            elif content_type == "text/plain" and not text_body:
                payload = part.get_payload(decode=True)
                if payload:
                    text_body = payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            content_type = msg.get_content_type()
            charset = msg.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="ignore")
            if content_type == "text/html":
                html_body = decoded
            else:
                text_body = decoded

    return html_body, text_body


def load_processed_ids() -> set:
    if os.path.exists(PROCESSED_EMAILS_FILE):
        try:
            with open(PROCESSED_EMAILS_FILE, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except (json.JSONDecodeError, IOError):
            return set()
    return set()


def save_processed_ids(ids: set):
    os.makedirs("digests", exist_ok=True)
    with open(PROCESSED_EMAILS_FILE, "w", encoding="utf-8") as f:
        json.dump(list(ids), f)


def fetch_job_alert_emails(hours_back: int = 24, max_results: int = 50) -> list[dict]:
    if not GMAIL_SENDER or not GMAIL_APP_PASSWORD:
        print("GMAIL_SENDER or GMAIL_APP_PASSWORD not set.")
        return []

    print("Connecting to Gmail IMAP...")

    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com")
        mail.login(GMAIL_SENDER, GMAIL_APP_PASSWORD)
    except Exception as e:
        print(f"IMAP login failed: {e}")
        return []

    processed_ids = load_processed_ids()
    emails = []

    try:
        mail.select("inbox")

        since_date = (datetime.now(timezone.utc) - timedelta(hours=hours_back)).strftime("%d-%b-%Y")

        # UID search/fetch: sequence numbers shift whenever the mailbox
        # changes, so tracking them can skip new emails or reprocess old
        # ones. UIDs are stable within the mailbox.
        all_message_ids = set()
        for sender in JOB_ALERT_SENDERS:
            _, data = mail.uid("search", None, f'(FROM "{sender}" SINCE "{since_date}")')
            ids = data[0].split()
            all_message_ids.update(ids)

        if not all_message_ids:
            print(f"No alert emails found in the last {hours_back}h.")
            return []

        # "uid-" prefix invalidates legacy entries that stored sequence numbers
        new_message_ids = [mid for mid in all_message_ids
                           if f"uid-{mid.decode()}" not in processed_ids]
        if not new_message_ids:
            print(f"No new emails (all {len(all_message_ids)} already processed).")
            return []

        message_ids = new_message_ids[:max_results]
        skipped = len(new_message_ids) - len(message_ids)
        print(f"Found {len(message_ids)} new emails" + (f" ({skipped} skipped)" if skipped else ""))

        for i, msg_id in enumerate(message_ids):
            try:
                _, msg_data = mail.uid("fetch", msg_id, "(RFC822)")
                raw = msg_data[0][1]
                msg = email.message_from_bytes(raw)

                subject = decode_header_value(msg.get("Subject", ""))
                from_addr = decode_header_value(msg.get("From", ""))
                date_str = msg.get("Date", "")

                html_body, text_body = extract_body(msg)
                snippet = (text_body or html_body)[:200].replace("\n", " ").strip()

                emails.append({
                    "id": f"uid-{msg_id.decode()}",
                    "subject": subject,
                    "from": from_addr,
                    "date": date_str,
                    "snippet": snippet,
                    "html_body": html_body,
                    "text_body": text_body,
                })

                # NOT marked processed here. The IDs are committed to git,
                # so marking at fetch time meant that if the parser step
                # crashed afterwards the run failed WITH those UIDs already
                # recorded -- the same alert e-mails were never fetched
                # again and their jobs were lost silently. Marking now
                # happens only once the bodies are safely written to disk.

                if (i + 1) % 10 == 0:
                    print(f"  {i + 1}/{len(message_ids)} emails processed...")

            except Exception as e:
                print(f"  Error processing email {msg_id}: {e}")
                continue

    finally:
        try:
            mail.logout()
        except Exception:
            pass

    print(f"Total: {len(emails)} new emails extracted.")
    return emails


def commit_processed(emails, processed_ids=None):
    """Records the fetched e-mails as processed. Call this only after their
    bodies are durably written, so a later crash re-fetches them instead of
    losing them."""
    processed_ids = load_processed_ids() if processed_ids is None else processed_ids
    for e in emails:
        processed_ids.add(e["id"])
    save_processed_ids(processed_ids)
    return processed_ids


if __name__ == "__main__":
    os.makedirs("digests", exist_ok=True)

    emails = fetch_job_alert_emails(hours_back=24)

    preview = [
        {k: v for k, v in e.items() if k not in ("html_body", "text_body")}
        for e in emails
    ]
    with open("digests/raw_emails_latest.json", "w", encoding="utf-8") as f:
        json.dump(preview, f, ensure_ascii=False, indent=2)

    with open("digests/raw_emails_full.json", "w", encoding="utf-8") as f:
        json.dump(emails, f, ensure_ascii=False, indent=2)

    # Only now are the bodies durable, so only now is it safe to say these
    # UIDs have been handled.
    commit_processed(emails)

    print(f"\n{len(emails)} emails saved to digests/")
