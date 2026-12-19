"""
deduplicator.py  —  Filters already-seen jobs using SQLite
Hash = sha256(company | title | location), retained for 21 days.
"""

import hashlib
import json
import os
import re
import sqlite3
import unicodedata
from datetime import datetime, timedelta, timezone

DB_PATH = os.environ.get("JOBS_DB_PATH", "tracker/jobs.db")
# The applications tracker (agents/tracker_updater.py owns its schema).
# Ingestion consults it so a job the candidate already applied to, or was
# rejected from, never comes back as a fresh REVIEW/APPLY decision.
APPLICATIONS_DB_PATH = os.environ.get(
    "APPLICATIONS_DB_PATH", "tracker/applications.db")


# ─── Normalisation ────────────────────────────────────────────────────────────

# Legal suffixes that vary between sources for the same company
# (e.g. "Orbit Digital AG" on Adzuna vs "Orbit Digital" in an email alert).
LEGAL_SUFFIXES = {"ag", "gmbh", "sa", "sarl", "sagl", "ltd", "llc", "inc", "plc", "co", "kg", "se", "holding"}


def normalize(text: str) -> str:
    """Transliterates accents, removes punctuation and extra spaces."""
    if not text:
        return ""
    # NFKD + strip combining marks: "Zürich" -> "zurich" (not "z rich")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.lower().strip()
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def normalize_company(text: str) -> str:
    """Company normalisation: also drops trailing legal suffixes."""
    tokens = normalize(text).split()
    while len(tokens) > 1 and tokens[-1] in LEGAL_SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


_LOCATION_PAREN_RE = re.compile(r"\([^)]*\)")


def normalize_location(text: str) -> str:
    """Location normalisation: keeps only the first locality token so
    'Zurich', 'Zurich, Zurich' and 'Zurich, Switzerland' all match.
    LinkedIn alert cards hand over the 'Company · City, Country (Type)'
    blob instead ('Meridian Digital · Zurich, Switzerland (Hybrid)'): strip
    parentheticals and take the part after the middle dot, or the keyed
    locality becomes the COMPANY and the same posting dedups twice
    (measured 2026-08-26: one job, two cards, two agent evaluations)."""
    t = _LOCATION_PAREN_RE.sub(" ", str(text or ""))
    if "·" in t:
        t = t.split("·", 1)[1]
    normalized = normalize(t)
    return normalized.split()[0] if normalized else ""


# ─── Identity strengthening (2026-08-25) ─────────────────────────────────────
# The exact hash split ONE posting into two seen/evaluated jobs when a board
# padded the title ('AI Engineer (80%-100%) - Zurich') or the company arrived
# under an alias ('iudexnc' vs 'Iudex Non Calculat'). The dashboard got the
# same rule first, as a view-layer prototype; these are the same definitions,
# promoted to the shared kernel so ingestion, alerts, orchestrator, rescoring
# and the dashboard all mean the SAME thing by 'same job'.

_LOCATION_TAIL_RE = re.compile(
    r"\s*[-–]\s*(zurich|zürich|zug|switzerland|swiss|remote|geneva|genève|"
    r"bern|berne|basel|lausanne|winterthur|lucerne|lugano)\b.*$",
    re.IGNORECASE)
_PAREN_RE = re.compile(r"\([^)]*\)")
_WORKLOAD_RE = re.compile(r"\b\d{1,3}\s*%\s*(?:[-–]\s*\d{1,3}\s*%)?\b")


def normalize_title(title: str) -> str:
    """Title identity: boards pad titles with workload ('(80%-100%)') and the
    location (' - Zurich'); the same posting typed by hand carries neither.
    Strip both before the base normalisation."""
    t = _PAREN_RE.sub(" ", str(title or ""))
    t = _WORKLOAD_RE.sub(" ", t)
    t = _LOCATION_TAIL_RE.sub("", t)
    return normalize(t)


def company_abbreviation(company: str) -> str:
    """first-token-plus-initials form: 'Iudex Non Calculat' -> 'iudexnc'."""
    parts = normalize_company(company).split()
    if len(parts) < 2:
        return ""
    return parts[0] + "".join(p[0] for p in parts[1:] if p)


def companies_compatible(a: str, b: str) -> bool:
    """Same employer through formatting or an alias: equal after
    normalisation, or one side is exactly the first-token-plus-initials
    abbreviation of the other. Deliberately NOT a similarity threshold --
    'Swiss International Air Lines' and 'Swiss Re' must never merge, and
    'Unknown' companies merge nothing (different alert cards with a generic
    title would collapse distinct postings)."""
    ka, kb = normalize_company(a or ""), normalize_company(b or "")
    if not ka or not kb or ka == "unknown" or kb == "unknown":
        return False
    if ka == kb:
        return True
    return ((len(ka) >= 4 and ka == company_abbreviation(b)) or
            (len(kb) >= 4 and kb == company_abbreviation(a)))


def make_hash(company: str, title: str, location: str) -> str:
    """Generates a 16-char deduplication hash. NOTE: the title component was
    strengthened to normalize_title on 2026-08-25 -- rows stored before that
    need `rehash_seen_jobs` (a padded title hashes differently now)."""
    key = f"{normalize_company(company)}|{normalize_title(title)}|{normalize_location(location)}"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


# ─── Database ─────────────────────────────────────────────────────────────────

def init_db(db_path: str = DB_PATH):
    """Creates tables if they don't exist."""
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS seen_jobs (
            hash        TEXT PRIMARY KEY,
            company     TEXT,
            title       TEXT,
            location    TEXT,
            url         TEXT,
            portal      TEXT,
            first_seen  TEXT,
            last_seen   TEXT,
            status      TEXT DEFAULT 'new'
        )
    """)

    # Migration: the data contract used to be PT-BR (empresa/titulo/
    # localizacao). Rename in place so existing rows survive.
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(seen_jobs)")}
    if "empresa" in existing_cols and "company" not in existing_cols:
        conn.execute("ALTER TABLE seen_jobs RENAME COLUMN empresa TO company")
    if "titulo" in existing_cols and "title" not in existing_cols:
        conn.execute("ALTER TABLE seen_jobs RENAME COLUMN titulo TO title")
    if "localizacao" in existing_cols and "location" not in existing_cols:
        conn.execute("ALTER TABLE seen_jobs RENAME COLUMN localizacao TO location")

    # The `applications` table is owned by agents/tracker_updater.py (see
    # its init_applications_table()) -- it used to also be defined here
    # with an incompatible, never-populated job_hash-based schema. Since
    # this init_db() runs on every CI execution (via unified_ingestor)
    # and tracker_updater's init only on the manual track-application
    # workflow, on a fresh DB this file's CREATE TABLE would have won the
    # race and silently broken every applications-table read/write
    # downstream (followup_sender, tracker_updater). Do not redefine it
    # here; call agents.tracker_updater.init_applications_table() if a
    # caller in this module ever needs the table to exist.

    conn.commit()
    conn.close()


def purge_old_records(conn: sqlite3.Connection, days: int = 21):
    """Removes records older than N days (applications are preserved)."""
    # UTC-aware. Legacy rows stored naive local timestamps; comparing those
    # against an aware ISO cutoff is off by a couple of hours at most on the
    # boundary day -- harmless for a 21-day retention window.
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    conn.execute(
        "DELETE FROM seen_jobs WHERE last_seen < ? AND status = 'new'",
        (cutoff,)
    )


# ─── Deduplication ────────────────────────────────────────────────────────────

# Statuses that mean the candidate has NOT applied yet. Anything else in
# the tracker (sent, rejected, responded, interview_scheduled, ...) is a
# job already acted on and must never be presented as a new decision.
_NOT_APPLIED_STATUSES = {"", "recommended", "new"}


def _normalize_url(url: str) -> str:
    """URL identity: scheme/host/path only. Tracking query strings differ
    between the alert that first carried a posting and a later repost."""
    u = str(url or "").strip().lower()
    u = u.split("#", 1)[0].split("?", 1)[0]
    return u.rstrip("/")


def _load_known_applications(applications_db_path: str) -> list[dict]:
    """Applied/rejected rows from the tracker, or [] when there is no
    tracker yet (fresh public checkout). A tracker that exists but cannot
    be read fails closed: silently re-presenting jobs already applied to
    is the failure this check exists to prevent, so the run stops with a
    visible error instead."""
    if not applications_db_path or not os.path.exists(applications_db_path):
        return []
    try:
        conn = sqlite3.connect(f"file:{applications_db_path}?mode=ro",
                               uri=True)
        try:
            cols = {row[1] for row in
                    conn.execute("PRAGMA table_info(applications)")}
            if not cols:
                return []
            company_col = "company" if "company" in cols else "empresa"
            title_col = "title" if "title" in cols else "titulo"
            url_expr = "url" if "url" in cols else "''"
            status_expr = "status" if "status" in cols else "''"
            response_expr = ("response_type" if "response_type" in cols
                             else "''")
            rows = conn.execute(
                f"SELECT {company_col}, {title_col}, {url_expr}, "
                f"{status_expr}, {response_expr} FROM applications"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise RuntimeError(
            f"applications tracker at {applications_db_path} exists but "
            f"cannot be read ({exc}); refusing to ingest without the "
            "already-applied check") from exc
    known = []
    for company, title, url, status, response_type in rows:
        status = str(status or "").strip().lower()
        if str(response_type or "").strip().lower() == "rejection":
            status = "rejected"
        if status in _NOT_APPLIED_STATUSES:
            continue
        known.append({"company": company or "", "title": title or "",
                      "url": url or "", "status": status})
    return known


def _known_match(job: dict, known: list[dict]):
    """The tracker row this job already is, or None. Location is ignored
    on purpose: a multi-city posting reappears under each city in turn
    (one city from an aggregator, another from an alert), and applying
    once covers every city variant. Company must be compatible under the
    same exact rules as the seen-jobs layer, and the title identity must
    match; a shared posting URL also matches on its own."""
    job_url = _normalize_url(job.get("url", ""))
    title_key = normalize_title(job.get("title", ""))
    for row in known:
        if job_url and job_url == _normalize_url(row["url"]):
            return {**row, "matched_by": "url"}
        if (title_key
                and normalize_title(row["title"]) == title_key
                and companies_compatible(job.get("company", ""),
                                         row["company"])):
            return {**row, "matched_by": "company_title"}
    return None


def filter_known_applications(
    jobs: list[dict],
    applications_db_path: str = None,
) -> tuple[list[dict], list[dict]]:
    """Split jobs into (still candidates, already applied/rejected).

    Each known entry carries the tracker status, so the caller can record
    why the job left the funnel instead of it vanishing silently."""
    known = _load_known_applications(
        applications_db_path or APPLICATIONS_DB_PATH)
    if not known:
        return list(jobs), []
    fresh, already = [], []
    for job in jobs:
        match = _known_match(job, known)
        if match is None:
            fresh.append(job)
        else:
            already.append({
                "company": job.get("company", ""),
                "title": job.get("title", ""),
                "location": job.get("location", ""),
                "status": match["status"],
                "matched_by": match["matched_by"],
            })
    return fresh, already


def filter_new_jobs(
    jobs: list[dict],
    db_path: str = DB_PATH,
    retention_days: int = 21,
    mark_seen: bool = True,
    applications_db_path: str = None,
    known_out: list = None,
) -> list[dict]:
    """
    Filters jobs already seen in the last N days.
    With mark_seen=True (default), inserts new jobs into the DB and updates
    last_seen for duplicates. With mark_seen=False it only filters -- used
    by unified_ingestor so jobs beyond the per-run evaluation cap stay
    unseen and resurface next run instead of being silently swallowed.
    Returns only new jobs.

    Jobs already in the applications tracker (applied, rejected, ...)
    are filtered before the seen check, whatever city variant they
    arrive under, and appended to known_out with their tracker status
    when the caller provides it. They are not marked seen: the tracker
    stays the record, and each run reports them as known again.
    """
    jobs, already_known = filter_known_applications(
        jobs, applications_db_path=applications_db_path)
    if known_out is not None:
        known_out.extend(already_known)
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    purge_old_records(conn, retention_days)

    new_jobs = []
    now = datetime.now(timezone.utc).isoformat()

    for job in jobs:
        h = make_hash(
            job.get("company", ""),
            job.get("title", ""),
            job.get("location", ""),
        )

        row = conn.execute(
            "SELECT hash FROM seen_jobs WHERE hash = ?", (h,)
        ).fetchone()

        if row is None:
            # Second dedup layer: the exact hash misses postings that differ
            # only by title padding or a company alias, so the same job used
            # to enter (and cost an evaluation) twice. A cheap scan over the
            # retention window catches those -- seen_jobs holds hundreds of
            # rows at most, and compatibility is exact rules, not similarity.
            compat_hash = _find_compat_hash(conn, job, retention_days)
            if compat_hash is not None:
                if mark_seen:
                    conn.execute(
                        "UPDATE seen_jobs SET last_seen = ? WHERE hash = ?",
                        (now, compat_hash),
                    )
                continue
            if mark_seen:
                conn.execute(
                    """INSERT INTO seen_jobs
                       (hash, company, title, location, url, portal, first_seen, last_seen)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        h,
                        job.get("company", ""),
                        job.get("title", ""),
                        job.get("location", ""),
                        job.get("url", ""),
                        job.get("portal", ""),
                        now,
                        now,
                    ),
                )
            job["hash"] = h
            new_jobs.append(job)
        elif mark_seen:
            conn.execute(
                "UPDATE seen_jobs SET last_seen = ? WHERE hash = ?",
                (now, h),
            )

    conn.commit()
    conn.close()
    return new_jobs


def forget_jobs(jobs: list[dict], db_path: str = DB_PATH) -> int:
    """Removes jobs from seen_jobs so the next run picks them up again.

    unified_ingestor marks jobs seen BEFORE they are scored. When the scoring
    call itself fails (no credits, rate limit, network), the job would stay
    seen for the whole 21-day retention window and never get a score -- which
    is how the Hirewell posting of 2026-11-25 was lost. Only rows still in
    status 'new' are removed; a row the candidate acted on is never touched.
    Returns the number of rows removed. A missing DB means nothing to forget.
    """
    if not jobs or not os.path.exists(db_path):
        return 0
    hashes = [
        job.get("hash") or make_hash(
            job.get("company", ""), job.get("title", ""), job.get("location", ""))
        for job in jobs
    ]
    conn = sqlite3.connect(db_path)
    try:
        removed = 0
        for h in hashes:
            removed += conn.execute(
                "DELETE FROM seen_jobs WHERE hash = ? AND status = 'new'", (h,)
            ).rowcount
        conn.commit()
    finally:
        conn.close()
    return removed


# ─── Utilities ────────────────────────────────────────────────────────────────

def _find_compat_hash(conn: sqlite3.Connection, job: dict, retention_days: int = 21):
    """The hash of a seen_jobs row that is the same posting under an alias /
    padded title, or None. Requires ALL of: equal title identity, equal
    normalised location, compatible companies -- 'Swiss International Air
    Lines' vs 'Swiss Re' and 'Unknown' cards never merge."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
    rows = conn.execute(
        "SELECT hash, company, title, location FROM seen_jobs WHERE last_seen >= ?",
        (cutoff,),
    ).fetchall()
    title_key = normalize_title(job.get("title", ""))
    loc_key = normalize_location(job.get("location", ""))
    if not title_key:
        return None
    for h, company, title, location in rows:
        if normalize_title(title or "") != title_key:
            continue
        if normalize_location(location or "") != loc_key:
            continue
        if companies_compatible(job.get("company", ""), company or ""):
            return h
    return None


def rehash_seen_jobs(db_path: str = DB_PATH) -> dict:
    """One-time migration after the 2026-08-25 hash strengthening: recomputes
    stored hashes from the raw fields. Collisions (two old rows now hashing
    equal) merge: earliest first_seen, latest last_seen, and a non-'new'
    status survives over 'new' (applications are never demoted)."""
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT hash, company, title, location, first_seen, last_seen, status "
        "FROM seen_jobs"
    ).fetchall()
    rehashed = merged = 0
    for old_h, company, title, location, first_seen, last_seen, status in rows:
        new_h = make_hash(company or "", title or "", location or "")
        if new_h == old_h:
            continue
        existing = conn.execute(
            "SELECT first_seen, last_seen, status FROM seen_jobs WHERE hash = ?",
            (new_h,),
        ).fetchone()
        if existing is None:
            conn.execute("UPDATE seen_jobs SET hash = ? WHERE hash = ?",
                         (new_h, old_h))
            rehashed += 1
        else:
            e_first, e_last, e_status = existing
            conn.execute(
                "UPDATE seen_jobs SET first_seen = ?, last_seen = ?, status = ? "
                "WHERE hash = ?",
                (min(first_seen, e_first), max(last_seen, e_last),
                 e_status if e_status != "new" else status, new_h),
            )
            conn.execute("DELETE FROM seen_jobs WHERE hash = ?", (old_h,))
            merged += 1
    conn.commit()
    conn.close()
    return {"rows": len(rows), "rehashed": rehashed, "merged": merged}

def get_stats(db_path: str = DB_PATH) -> dict:
    """Returns database statistics."""
    if not os.path.exists(db_path):
        return {"error": "Database not found"}

    conn = sqlite3.connect(db_path)

    total_seen = conn.execute("SELECT COUNT(*) FROM seen_jobs").fetchone()[0]
    conn.close()
    # Applications moved to their own private DB (agents/tracker_updater.py);
    # this file is public and no longer carries them.
    return {"total_jobs_seen": total_seen}


# ─── CLI ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "stats":
        stats = get_stats()
        print(json.dumps(stats, indent=2, ensure_ascii=False))
        sys.exit(0)

    if len(sys.argv) > 1 and sys.argv[1] == "rehash-seen":
        # One-time migration after the 2026-08-25 hash strengthening.
        result = rehash_seen_jobs()
        print(f"rehash-seen: {result['rehashed']} rows re-hashed, "
              f"{result['merged']} collisions merged "
              f"(of {result['rows']} rows)")
        sys.exit(0)

    input_file = "digests/parsed_jobs_latest.json"
    if not os.path.exists(input_file):
        print(f"File not found: {input_file}")
        print("Run first: python agents/email_parser.py")
        sys.exit(1)

    with open(input_file, "r", encoding="utf-8") as f:
        jobs = json.load(f)

    print(f"Jobs parsed: {len(jobs)}")
    new_jobs = filter_new_jobs(jobs)

    duplicates = len(jobs) - len(new_jobs)
    print(f"New: {len(new_jobs)}  |  Duplicates filtered: {duplicates}")

    output = "digests/new_jobs_latest.json"
    with open(output, "w", encoding="utf-8") as f:
        json.dump(new_jobs, f, ensure_ascii=False, indent=2)

    print(f"\n[OK] {len(new_jobs)} new jobs -> {output}")
