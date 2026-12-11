"""job_sources.py -- source registry and the one normalized job schema.

Phase 3 separates three things that used to be blurred together:

* a source being *registered* (we know how it would be ingested),
* a source being *configurable* (code exists, the private copy must opt in
  with its own alerts or board list), and
* a source being *integrated* (code runs it today with no extra setup
  beyond credentials the pipeline already needs).

docs/CLAIMS.md mirrors this registry. A source must never be described as
integrated when it is only registered or configurable.

Every ingestor emits the normalized schema from ``normalize_job`` so dedup,
confidence marking and downstream scoring see one shape regardless of
whether a posting arrived from an official API, a manually created e-mail
alert, or a configured employer ATS board. No source here automates
browsing, saving, messaging or applying on a social network: LinkedIn and
its peers enter only through alert e-mails the candidate created by hand.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

try:  # src/ on sys.path (scripts and tests)
    from deduplicator import companies_compatible, make_hash, normalize_title
except ImportError:  # pragma: no cover - package-style import fallback
    from src.deduplicator import companies_compatible, make_hash, normalize_title

# Ingestion methods. Explicit per source, never implied.
OFFICIAL_API = "official_api"
MANUAL_EMAIL_ALERT = "manual_email_alert"
OFFICIAL_ROUTE = "official_route"  # employer ATS board / official posting page

# Source states. Honest by construction; see module docstring.
INTEGRATED = "integrated"
CONFIGURABLE = "configurable"
PLANNED = "planned"


@dataclass(frozen=True)
class SourceSpec:
    id: str
    name: str
    countries: Tuple[str, ...]          # ISO codes this source can cover
    method: str                          # one of the method constants
    status: str                          # INTEGRATED / CONFIGURABLE / PLANNED
    alert_senders: Tuple[str, ...] = ()  # e-mail domains, for alert sources
    note: str = ""


# Switzerland: Adzuna (official API, country=ch) plus the alert senders the
# Gmail ingestor already allowlists. UAE: Adzuna has no UAE endpoint, so
# coverage is alert e-mails the candidate creates manually plus configured
# employer ATS boards. Bayt/GulfTalent/NaukriGulf senders are allowlisted in
# src/email_ingestor.py; the alerts themselves are manual setup, which is
# why those sources are CONFIGURABLE, not INTEGRATED.
SOURCE_REGISTRY: Tuple[SourceSpec, ...] = (
    SourceSpec("adzuna_ch", "Adzuna Switzerland", ("CH",), OFFICIAL_API,
               INTEGRATED,
               note="Official Adzuna API, country=ch. Locations and radius "
                    "are environment-configurable; default Zurich + 30 km. "
                    "Adzuna publishes no UAE endpoint."),
    SourceSpec("ats_boards", "Employer ATS boards", ("CH", "AE"),
               OFFICIAL_ROUTE, CONFIGURABLE,
               note="Greenhouse/Lever/Ashby public boards listed in "
                    "ATS_BOARDS by the private copy. Official posting "
                    "route and full text when a board is configured."),
    SourceSpec("linkedin_alerts", "LinkedIn job alerts", ("CH", "AE"),
               MANUAL_EMAIL_ALERT, CONFIGURABLE,
               alert_senders=("linkedin.com",),
               note="Alert e-mails created manually by the candidate and "
                    "read from Gmail. No LinkedIn browsing automation."),
    SourceSpec("indeed_alerts", "Indeed job alerts", ("CH", "AE"),
               MANUAL_EMAIL_ALERT, CONFIGURABLE,
               alert_senders=("indeed.com",),
               note="Manually created alert e-mails only."),
    SourceSpec("glassdoor_alerts", "Glassdoor job alerts", ("CH", "AE"),
               MANUAL_EMAIL_ALERT, CONFIGURABLE,
               alert_senders=("glassdoor.com",),
               note="Manually created alert e-mails only."),
    SourceSpec("jobs_ch_alerts", "jobs.ch alerts", ("CH",),
               MANUAL_EMAIL_ALERT, CONFIGURABLE,
               alert_senders=("jobs.ch",),
               note="Manually created alert e-mails only."),
    SourceSpec("jobup_alerts", "jobup.ch alerts", ("CH",),
               MANUAL_EMAIL_ALERT, CONFIGURABLE,
               alert_senders=("jobup.ch",),
               note="Manually created alert e-mails only."),
    SourceSpec("swissdevjobs_alerts", "SwissDevJobs alerts", ("CH",),
               MANUAL_EMAIL_ALERT, CONFIGURABLE,
               alert_senders=("swissdevjobs.ch",),
               note="Manually created alert e-mails only."),
    SourceSpec("job_room_alerts", "job-room.ch alerts", ("CH",),
               MANUAL_EMAIL_ALERT, CONFIGURABLE,
               alert_senders=("job-room.ch",),
               note="Manually created alert e-mails only."),
    SourceSpec("xing_alerts", "XING job alerts", ("CH",),
               MANUAL_EMAIL_ALERT, CONFIGURABLE,
               alert_senders=("xing.com",),
               note="Manually created alert e-mails only."),
    SourceSpec("bayt_alerts", "Bayt job alerts", ("AE",),
               MANUAL_EMAIL_ALERT, CONFIGURABLE,
               alert_senders=("bayt.com",),
               note="UAE coverage via manually created alert e-mails; "
                    "sender domain allowlisted, alert setup is manual."),
    SourceSpec("gulftalent_alerts", "GulfTalent job alerts", ("AE",),
               MANUAL_EMAIL_ALERT, CONFIGURABLE,
               alert_senders=("gulftalent.com",),
               note="UAE coverage via manually created alert e-mails; "
                    "sender domain allowlisted, alert setup is manual."),
    SourceSpec("naukrigulf_alerts", "NaukriGulf job alerts", ("AE",),
               MANUAL_EMAIL_ALERT, CONFIGURABLE,
               alert_senders=("naukrigulf.com",),
               note="UAE coverage via manually created alert e-mails; "
                    "sender domain allowlisted, alert setup is manual."),
    SourceSpec("official_route_check", "Official-route verification",
               ("CH", "AE"), OFFICIAL_ROUTE, INTEGRATED,
               note="posting_resolver validates a posting against the "
                    "employer's ATS board before its text is trusted; a "
                    "weak match is rejected, never guessed."),
)

_SOURCES_BY_ID = {s.id: s for s in SOURCE_REGISTRY}


def get_source(source_id: str) -> Optional[SourceSpec]:
    return _SOURCES_BY_ID.get(str(source_id or "").strip().lower())


def sources_for_country(country_code: str) -> List[SourceSpec]:
    code = str(country_code or "").strip().upper()
    return [s for s in SOURCE_REGISTRY if code in s.countries]


def alert_sender_domains() -> Tuple[str, ...]:
    """Every e-mail domain the alert ingestor may read, from the registry.

    One list, one place: adding a source updates ingestion and docs
    together instead of drifting apart.
    """
    seen: List[str] = []
    for spec in SOURCE_REGISTRY:
        for domain in spec.alert_senders:
            if domain not in seen:
                seen.append(domain)
    return tuple(seen)


def source_id_for_portal(portal: str) -> str:
    """Map a legacy portal string to a registry id (best effort)."""
    p = str(portal or "").strip().lower()
    if p in _SOURCES_BY_ID:
        return p
    if p.startswith("adzuna"):
        return "adzuna_ch"
    if p.startswith(("greenhouse", "lever", "ashby", "ats")):
        return "ats_boards"
    for spec in SOURCE_REGISTRY:
        if any(p == d or p.endswith("." + d) or d.split(".")[0] == p
               for d in spec.alert_senders):
            return spec.id
    return p or "unknown"


# ─── Country inference ────────────────────────────────────────────────────
# Deliberately a small, readable token list. Inference only labels a
# posting; it never invents a location that was not in the source text.
_CH_TOKENS = {
    "switzerland", "schweiz", "suisse", "svizzera", "zurich", "zürich",
    "zug", "bern", "basel", "geneva", "genève", "lausanne", "lucerne",
    "luzern", "winterthur", "lugano", "st gallen", "fribourg", "neuchatel",
    "schaffhausen", "aarau", "baden", "wallisellen", "rotkreuz", "baar",
    "cham", "hunenberg", "hünenberg",
}
_AE_TOKENS = {
    "united arab emirates", "uae", "dubai", "abu dhabi", "sharjah",
    "ajman", "ras al khaimah", "fujairah", "umm al quwain", "al ain",
}


def infer_country_code(location: str, source_id: str = "") -> str:
    """'CH', 'AE' or '' when the text does not say. Never guesses."""
    text = " " + re.sub(r"[^a-zà-ÿ ]", " ", str(location or "").lower()) + " "
    text = re.sub(r"\s+", " ", text)
    if any(f" {t} " in text or f" {t}," in str(location).lower()
           for t in _AE_TOKENS):
        return "AE"
    if any(f" {t} " in text for t in _CH_TOKENS):
        return "CH"
    spec = get_source(source_id)
    if spec and len(spec.countries) == 1:
        return spec.countries[0]
    return ""


# ─── Confidence marking ───────────────────────────────────────────────────
# Text confidence mirrors the pipeline's existing rule: a teaser is not
# evidence. Route confidence says whether the URL is the employer's own
# posting route or an aggregator's redirect.
TEXT_NONE = "none"        # no usable description
TEXT_TEASER = "teaser"    # present but too short to trust requirements
TEXT_FULL = "full"        # long enough to contain requirements

ROUTE_OFFICIAL = "official"      # employer ATS / official posting page
ROUTE_AGGREGATOR = "aggregator"  # job-board redirect or alert link
ROUTE_UNKNOWN = "unknown"

_OFFICIAL_HOSTS = (
    "boards.greenhouse.io", "job-boards.greenhouse.io",
    "job-boards.eu.greenhouse.io", "jobs.lever.co",
    "jobs.ashbyhq.com", "apply.workable.com", "recruitee.com",
    "smartrecruiters.com", "personio.de", "personio.com",
)
_AGGREGATOR_HOSTS = (
    "adzuna.", "linkedin.com", "indeed.", "glassdoor.", "jobs.ch",
    "jobup.ch", "swissdevjobs.ch", "job-room.ch", "xing.com",
    "bayt.com", "gulftalent.com", "naukrigulf.com",
)

FULL_TEXT_MIN_CHARS = 600


def text_confidence(description: str) -> str:
    n = len(str(description or "").strip())
    if n < 50:
        return TEXT_NONE
    if n < FULL_TEXT_MIN_CHARS:
        return TEXT_TEASER
    return TEXT_FULL


def route_confidence(url: str, source_id: str = "") -> str:
    host = (urlsplit(str(url or "")).hostname or "").lower()
    if host and any(host == h or host.endswith("." + h) or h in host
                    for h in _OFFICIAL_HOSTS):
        return ROUTE_OFFICIAL
    if host and any(h in host for h in _AGGREGATOR_HOSTS):
        return ROUTE_AGGREGATOR
    spec = get_source(source_id)
    if spec and spec.method == OFFICIAL_ROUTE:
        return ROUTE_OFFICIAL
    if spec and spec.method in (OFFICIAL_API, MANUAL_EMAIL_ALERT):
        return ROUTE_AGGREGATOR
    return ROUTE_UNKNOWN


# ─── The normalized schema ────────────────────────────────────────────────

@dataclass
class NormalizedJob:
    company: str
    title: str
    location: str
    country_code: str
    description: str
    url: str
    source_id: str
    portal: str
    posted_at: str
    text_confidence: str
    route_confidence: str
    sources: List[str] = field(default_factory=list)
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def dedup_key(self) -> str:
        return make_hash(self.company, self.title, self.location)

    def to_dict(self) -> Dict[str, Any]:
        out = dict(self.extra)
        out.update({
            "company": self.company,
            "title": self.title,
            "location": self.location,
            "country_code": self.country_code,
            "description": self.description,
            "url": self.url,
            "source_id": self.source_id,
            "portal": self.portal,
            "posted_at": self.posted_at,
            "text_confidence": self.text_confidence,
            "route_confidence": self.route_confidence,
            "sources": list(self.sources or [self.source_id]),
            "dedup_key": self.dedup_key,
        })
        return out


def normalize_job(job: Dict[str, Any], source_id: str = "") -> Dict[str, Any]:
    """One schema for every source, with confidence marked, never hidden."""
    portal = str(job.get("portal") or "unknown")
    sid = source_id or str(job.get("source_id") or "") or source_id_for_portal(portal)
    location = str(job.get("location") or "Unknown")
    description = str(job.get("description") or "")
    url = str(job.get("url") or "")
    known = {"company", "title", "location", "description", "url", "portal",
             "posted_at", "source_id", "country_code", "text_confidence",
             "route_confidence", "sources", "dedup_key"}
    extra = {k: v for k, v in job.items() if k not in known}
    normalized = NormalizedJob(
        company=str(job.get("company") or "Unknown"),
        title=str(job.get("title") or "Unknown"),
        location=location,
        country_code=str(job.get("country_code") or infer_country_code(location, sid)),
        description=description,
        url=url,
        source_id=sid,
        portal=portal,
        posted_at=str(job.get("posted_at") or datetime.now(timezone.utc).isoformat()),
        text_confidence=text_confidence(description),
        route_confidence=route_confidence(url, sid),
        sources=list(job.get("sources") or [sid]),
        extra=extra,
    )
    return normalized.to_dict()


_ROUTE_RANK = {ROUTE_OFFICIAL: 2, ROUTE_AGGREGATOR: 1, ROUTE_UNKNOWN: 0}
_TEXT_RANK = {TEXT_FULL: 2, TEXT_TEASER: 1, TEXT_NONE: 0}


def _richness(job: Dict[str, Any]) -> Tuple[int, int, int]:
    return (_TEXT_RANK.get(job.get("text_confidence", ""), 0),
            _ROUTE_RANK.get(job.get("route_confidence", ""), 0),
            len(str(job.get("description") or "")))


def dedupe_normalized(jobs: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Cross-source dedup within one batch.

    Same posting from Adzuna and an alert (or an ATS board) collapses to
    one record: the richest text and the most official route win, and
    every contributing source is kept in ``sources`` so provenance is
    never lost. Cross-run dedup stays in deduplicator.filter_new_jobs.
    """
    merged: List[Dict[str, Any]] = []
    for raw in jobs:
        job = normalize_job(raw)
        match = None
        for existing in merged:
            if existing["dedup_key"] == job["dedup_key"] or (
                companies_compatible(existing["company"], job["company"])
                and normalize_title(existing["title"]) == normalize_title(job["title"])
                and existing["country_code"] == job["country_code"]
            ):
                match = existing
                break
        if match is None:
            merged.append(job)
            continue
        winner, loser = (job, match) if _richness(job) > _richness(match) else (match, job)
        sources = list(dict.fromkeys(
            list(match.get("sources") or []) + list(job.get("sources") or [])))
        winner = dict(winner)
        winner["sources"] = sources
        if not winner.get("country_code"):
            winner["country_code"] = loser.get("country_code", "")
        merged[merged.index(match)] = winner
    return merged
