#!/usr/bin/env python3
"""
ats_ingestor.py -- configured employer ATS boards as a job source.

Greenhouse, Lever and Ashby publish each employer's board as public JSON
with the full posting text and the official application route. The
private copy lists the boards it cares about in ATS_BOARDS
("greenhouse:acme,lever:acme,ashby:acme"); this ingestor fetches those
boards, keeps Switzerland/UAE postings with an engineering-shaped title,
and emits the normalized schema from src/job_sources.py.

Honest scope: with no ATS_BOARDS configured this source ingests nothing,
which is why docs/CLAIMS.md calls it configurable, not integrated. No
scraping, no login, no applying: read-only public board APIs only.
Output: data/raw_jobs/ats_{date}.json
"""
import json
import os
import re
import sys
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from job_sources import dedupe_normalized, infer_country_code, normalize_job  # noqa: E402
from utils import ensure_dir  # noqa: E402

TIMEOUT = float(os.environ.get("ATS_TIMEOUT", "15"))
# Title shape filter: a whole company board would flood the evaluation
# cap with sales and support roles. The downstream relevance gate still
# applies; this only keeps obviously off-shape titles out of ingestion.
_TITLE_KEEP = re.compile(
    r"\b(ai|ml|llm|machine learning|software|data|platform|automation|"
    r"engineer|engineering|developer|devops|backend|full[- ]?stack|"
    r"forward deployed|applied|agentic|integration|solutions)\b",
    re.IGNORECASE,
)

_BOARD_URLS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/{slug}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=false",
}


def parse_boards(raw: str) -> List[Tuple[str, str]]:
    """'greenhouse:acme, lever:acme' -> [('greenhouse','acme'), ...].

    Unknown providers and malformed entries are dropped, never guessed.
    """
    boards = []
    for entry in str(raw or "").split(","):
        entry = entry.strip().lower()
        if not entry or ":" not in entry:
            continue
        provider, slug = entry.split(":", 1)
        provider, slug = provider.strip(), slug.strip()
        if provider in _BOARD_URLS and re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug):
            boards.append((provider, slug))
    return boards


def configured_boards() -> List[Tuple[str, str]]:
    return parse_boards(os.environ.get("ATS_BOARDS", ""))


def _strip_html(raw: Any) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", str(raw or ""),
                  flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>|</p>|</li>|</div>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = (text.replace("&nbsp;", " ").replace("&amp;", "&")
            .replace("&lt;", "<").replace("&gt;", ">")
            .replace("&#39;", "'").replace("&quot;", '"'))
    return re.sub(r"[ \t]{2,}", " ", re.sub(r"\n{3,}", "\n\n", text)).strip()


def _keep(job: Dict[str, Any]) -> bool:
    if not _TITLE_KEEP.search(str(job.get("title") or "")):
        return False
    # Switzerland/UAE only: a global board must not flood a two-market
    # search. Unknown-country postings are dropped here rather than
    # guessed into a market.
    return infer_country_code(str(job.get("location") or "")) in ("CH", "AE")


def parse_greenhouse(payload: Any, slug: str) -> List[Dict[str, Any]]:
    jobs = payload.get("jobs", []) if isinstance(payload, dict) else []
    out = []
    for j in jobs if isinstance(jobs, list) else []:
        location = (j.get("location") or {}).get("name", "") \
            if isinstance(j.get("location"), dict) else str(j.get("location") or "")
        out.append({
            "company": slug, "title": j.get("title", "Unknown"),
            "location": location or "Unknown",
            "description": _strip_html(j.get("content", ""))[:12000],
            "url": j.get("absolute_url", ""), "portal": "greenhouse",
            "posted_at": j.get("updated_at", ""),
        })
    return out


def parse_lever(payload: Any, slug: str) -> List[Dict[str, Any]]:
    out = []
    for j in payload if isinstance(payload, list) else []:
        categories = j.get("categories") or {}
        text = j.get("descriptionPlain") or _strip_html(j.get("description", ""))
        extra = " ".join(
            _strip_html(s.get("text", "")) + " " + _strip_html(s.get("content", ""))
            for s in (j.get("lists") or []) if isinstance(s, dict))
        out.append({
            "company": slug, "title": j.get("text", "Unknown"),
            "location": categories.get("location", "Unknown"),
            "description": (text + "\n" + extra).strip()[:12000],
            "url": j.get("hostedUrl") or j.get("applyUrl", ""),
            "portal": "lever", "posted_at": "",
        })
    return out


def parse_ashby(payload: Any, slug: str) -> List[Dict[str, Any]]:
    jobs = payload.get("jobs", []) if isinstance(payload, dict) else []
    out = []
    for j in jobs if isinstance(jobs, list) else []:
        if j.get("isListed") is False:
            continue
        out.append({
            "company": slug, "title": j.get("title", "Unknown"),
            "location": j.get("location", "Unknown"),
            "description": _strip_html(j.get("descriptionHtml", ""))[:12000],
            "url": j.get("jobUrl") or j.get("applyUrl", ""),
            "portal": "ashby", "posted_at": j.get("publishedAt", ""),
        })
    return out


_PARSERS = {"greenhouse": parse_greenhouse, "lever": parse_lever,
            "ashby": parse_ashby}


def fetch_board(provider: str, slug: str,
                getter: Optional[Callable[[str], Any]] = None) -> List[Dict[str, Any]]:
    """One board, normalized. Any failure is an empty list, never a crash
    and never a fabricated posting. ``getter`` is injectable for tests."""
    url = _BOARD_URLS[provider].format(slug=slug)
    try:
        if getter is not None:
            payload = getter(url)
        else:
            with httpx.Client(timeout=TIMEOUT, follow_redirects=True) as client:
                response = client.get(url, headers={"Accept": "application/json"})
                response.raise_for_status()
                payload = response.json()
    except Exception as exc:
        print(f"  ⚠️  ATS {provider}:{slug} failed: {exc}")
        return []
    jobs = [normalize_job(j, source_id="ats_boards")
            for j in _PARSERS[provider](payload, slug) if _keep(j)]
    print(f"  🔍 ATS {provider}:{slug} → {len(jobs)} CH/UAE engineering jobs")
    return jobs


def fetch_configured_boards(
        boards: Optional[List[Tuple[str, str]]] = None,
        getter: Optional[Callable[[str], Any]] = None) -> List[Dict[str, Any]]:
    boards = configured_boards() if boards is None else boards
    if not boards:
        print("  ℹ️  ATS_BOARDS not configured; ATS source ingests nothing.")
        return []
    all_jobs: List[Dict[str, Any]] = []
    for provider, slug in boards:
        all_jobs.extend(fetch_board(provider, slug, getter=getter))
    return dedupe_normalized(all_jobs)


def save(jobs: List[Dict[str, Any]]) -> str:
    ensure_dir("data/raw_jobs")
    filepath = f"data/raw_jobs/ats_{datetime.now().strftime('%Y%m%d')}.json"
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(jobs, f, ensure_ascii=False, indent=2)
    return filepath


def main():
    print("=" * 70)
    print("🔍 ATS BOARDS — configured employer boards (CH/UAE)")
    print("=" * 70)
    jobs = fetch_configured_boards()
    if not jobs:
        print("\n⚠️  No ATS jobs. Configure ATS_BOARDS in the private copy.")
        return None
    filepath = save(jobs)
    print(f"\n📊 Unique: {len(jobs)}")
    print(f"💾 Saved: {filepath}")
    print("✅ ATS done")
    return filepath


if __name__ == "__main__":
    main()
