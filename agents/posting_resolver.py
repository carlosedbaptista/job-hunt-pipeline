#!/usr/bin/env python3
"""
posting_resolver.py -- Finds the FULL text of a posting before it is scored,
because the job boards only ship a teaser.

Why this exists
---------------
Measured on 2026-08-23 across every Adzuna record ever stored: 917 of 917
descriptions were exactly 500 characters, all cut mid-sentence. What survives
the cut is the opening pitch; what is lost is the requirements list, which is
where the disqualifiers are. A teaser can therefore look like a strong match
while the full posting demands five years, fluent German and a central stack
the candidate does not have. Insufficient text caps below REVIEW (69/SKIP);
resolution is how a posting earns a real evaluation instead of that cap.

The deterministic chain (resolve_job), in order, for every posting whose
stored text is absent, short or truncated:

  1. the record's own official, non-LinkedIn URL, when it is not an
     aggregator link;
  2. the employer's public ATS board, guessed from the company name
     (Greenhouse, Lever, Ashby, SmartRecruiters, Recruitee, Workable,
     Personio, Breezy, Teamtailor, BambooHR);
  3. the Adzuna API (already integrated; its text is itself truncated, so
     it can repair an absent description to a capped teaser but never
     counts as full text);
  4. the employer's official careers pages, when an official domain is
     known from the record (company website field or official URL host).

LinkedIn is identity only, never a fetch target: no route in this module
requests linkedin.com or any subdomain, directly or through a redirect.
The same holds for the other aggregators (Indeed, Glassdoor, Adzuna pages,
jobs.ch, XING): their links identify a posting, they are not read. No new
keyed or paid source is invented here; where the chain cannot reach a
posting (tenant ATS such as Workday/SuccessFactors/iCIMS/Taleo without an
official URL, no known official domain, bot protection), the failure is
recorded with its reason instead of being papered over.

The rules that keep this trustworthy
------------------------------------
1. A provider only counts if its response VALIDATES as a real job board.
   Personio answers HTTP 200 with an identical marketing page for any slug,
   invented ones included -- checking the status code alone would have
   "resolved" every company on earth.
2. Identity is matched, not assumed: title ratio at least 0.78, company
   confirmed from the payload when the payload names one (a different
   company is refused even on an exact title), and location must not
   contradict the record when both sides state one. A weak match is
   REJECTED, never used: feeding the evaluator the wrong posting's
   requirements is worse than feeding it nothing.
3. Every attempt leaves provenance metadata (route, provider, host,
   outcome, reason, character count, SHA-256 of accepted text) on the job
   record and in the digest. Fetched text stays untrusted data: callers
   fence it with the injection guard and a flagged posting caps at REVIEW.
4. Time and volume are bounded: per-request timeout, a per-job total
   budget, and in-process board/page caches so one employer is fetched
   once per run, not once per posting.
"""
import argparse
import difflib
import html as _html
import hashlib
import ipaddress
import json
import os
import re
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlsplit

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from utils import is_truncated_description  # noqa: E402

TIMEOUT = float(os.environ.get("RESOLVER_TIMEOUT", "12"))
# Total wall-clock budget for one posting's whole chain. The chain is
# sequential and each route is cheap; the budget exists so a slow host can
# never stall a run, and exhausting it is recorded, not silent.
TOTAL_TIMEOUT = float(os.environ.get("RESOLVER_TOTAL_TIMEOUT", "45"))
# A match below this is discarded. 0.78 keeps "AI Engineer Intern" vs
# "AI Engineer Internship" (same job, 0.95) and rejects "Machine Learning
# Intern, Autonomy" vs "Senior Reinforcement Learning Engineer" (0.48).
MIN_TITLE_RATIO = float(os.environ.get("RESOLVER_MIN_TITLE_RATIO", "0.78"))
# Below this the "full" text is no better than the teaser it replaces.
MIN_USEFUL_CHARS = int(os.environ.get("RESOLVER_MIN_CHARS", "600"))

_UA = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
    "Accept": "application/json, text/xml, text/html, */*",
}

_LEGAL_SUFFIXES = (" ag", " gmbh", " sa", " sarl", " s.a.", " inc", " ltd", " llc",
                   " bv", " nv", " plc", " holding", " group", " schweiz", " switzerland")

# Aggregator hosts: links from these identify a posting, they are never
# fetched. LinkedIn first and absolute, per the owner's rule: never fetch,
# scrape or log in to LinkedIn; alerts arrive by e-mail only.
_AGGREGATOR_HOSTS = (
    "linkedin.com", "indeed.", "glassdoor.", "adzuna.", "jobs.ch",
    "xing.com", "jobscout24.", "monster.", "stepstone.", "job-room.ch",
    "jobroom.ch",
)


def _host(url):
    try:
        return (urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def is_linkedin_url(url):
    host = _host(url)
    return host == "linkedin.com" or host.endswith(".linkedin.com")


def _is_aggregator_host(host):
    return any(host == h or host.endswith("." + h) or h in host
               for h in _AGGREGATOR_HOSTS)


def _is_private_host(host):
    """SSRF guard for record-supplied URLs: no loopback/private/link-local
    targets, no localhost names. Public employer pages only."""
    if not host or host == "localhost" or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved


def fetchable_url(url):
    """(ok, reason): may this record URL be fetched at all?"""
    link = str(url or "").strip()
    if not link:
        return False, "no_url_on_record"
    parts = urlsplit(link)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False, "url_not_http"
    if parts.username or parts.password:
        return False, "url_carries_credentials"
    host = parts.hostname.lower()
    if is_linkedin_url(link):
        return False, "linkedin_identity_only_never_fetched"
    if _is_aggregator_host(host):
        return False, "aggregator_link_identity_only"
    if _is_private_host(host):
        return False, "private_host_refused"
    return True, ""


def company_slugs(company: str):
    """Candidate board slugs for a company name, best guess first.

    ATS slugs are almost always the brand name with the legal suffix dropped:
    "Orbit Digital AG" -> "orbitdigital". Both the joined and hyphenated forms are
    tried because providers differ.
    """
    name = unicodedata.normalize("NFKD", str(company or "")).encode(
        "ascii", "ignore").decode().strip().lower()
    for suffix in _LEGAL_SUFFIXES:
        if name.endswith(suffix):
            name = name[: -len(suffix)].strip()
    words = re.findall(r"[a-z0-9]+", name)
    if not words:
        return []
    out = ["".join(words)]
    if len(words) > 1:
        out.append("-".join(words))
        out.append(words[0])  # many boards use just the first word
    seen, uniq = set(), []
    for s in out:
        if s and s not in seen:
            seen.add(s)
            uniq.append(s)
    return uniq


# One run sees the same employer many times. Fetching its board once instead
# of once per posting is the difference between this being affordable in CI
# and not. Pages are cached the same way, keyed by URL hash.
_BOARD_CACHE = {}
_PAGE_CACHE = {}
_PAGE_CACHE_MAX = 200


def _cached(provider_name, slug, fetch):
    key = (provider_name, slug)
    if key not in _BOARD_CACHE:
        _BOARD_CACHE[key] = fetch(slug)
    return _BOARD_CACHE[key]


def _get(url, deadline=None):
    """GET a public page, or None. Never linkedin.com, never a private host,
    redirects followed manually (max 3) so a redirect cannot smuggle the
    chain onto a refused host."""
    current = str(url or "")
    for _hop in range(4):
        ok, _reason = fetchable_url(current)
        if not ok:
            return None
        timeout = TIMEOUT
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            timeout = min(timeout, remaining)
        try:
            with httpx.Client(timeout=timeout, follow_redirects=False,
                              headers=_UA) as client:
                r = client.get(current)
        except Exception:
            return None
        if r.status_code in (301, 302, 303, 307, 308):
            location = r.headers.get("location") or ""
            if not location:
                return None
            current = urljoin(current, location)
            continue
        return r if r.status_code == 200 else None
    return None


def _strip_html(raw):
    # Greenhouse ships content as escaped HTML (&lt;p&gt;...); unescape
    # first or tags survive as text and the ending looks truncated.
    raw = _html.unescape(str(raw or ""))
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", str(raw or ""), flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>|</p>|</li>|</div>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = (text.replace("&nbsp;", " ").replace("&amp;", "&")
                .replace("&lt;", "<").replace("&gt;", ">").replace("&#39;", "'")
                .replace("&quot;", '"'))
    return re.sub(r"[ \t]{2,}", " ", re.sub(r"\n{3,}", "\n\n", text)).strip()


def _candidate(title, text, company="", location="", url=""):
    return {"title": str(title or ""), "text": str(text or ""),
            "company": str(company or ""), "location": str(location or ""),
            "url": str(url or "")}


def _loc(value):
    if isinstance(value, dict):
        parts = [value.get(k) for k in ("name", "city", "state", "country",
                                        "display_name")]
        return ", ".join(str(p) for p in parts if p)
    return str(value or "")


# ─── Providers ───────────────────────────────────────────────────────────────
# Each returns candidate dicts (title/text/company/location/url) or [] -- and
# returns [] rather than raising whenever the payload is not unmistakably a
# job board.

def _greenhouse(slug):
    r = _get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true")
    if not r:
        return []
    try:
        jobs = r.json().get("jobs", [])
    except ValueError:
        return []
    return [_candidate(j.get("title"), _strip_html(j.get("content", "")),
                       company=j.get("company_name", ""),
                       location=_loc(j.get("location")),
                       url=j.get("absolute_url", "")) for j in jobs]


def _lever(slug):
    r = _get(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    if not r:
        return []
    try:
        jobs = r.json()
    except ValueError:
        return []
    if not isinstance(jobs, list):
        return []
    out = []
    for j in jobs:
        text = j.get("descriptionPlain") or _strip_html(j.get("description", ""))
        extra = " ".join(_strip_html(s.get("text", "")) + " " + _strip_html(s.get("content", ""))
                         for s in (j.get("lists") or []))
        categories = j.get("categories") or {}
        out.append(_candidate(j.get("text"), (text + "\n" + extra).strip(),
                              location=categories.get("location", ""),
                              url=j.get("hostedUrl", "")))
    return out


def _smartrecruiters(slug):
    r = _get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100")
    if not r:
        return []
    try:
        postings = r.json().get("content", [])
    except ValueError:
        return []
    out = []
    for p in postings:
        # The listing carries no body; the detail call does.
        detail = _get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{p.get('id')}")
        body = ""
        if detail:
            try:
                sections = detail.json().get("jobAd", {}).get("sections", {})
                body = " ".join(_strip_html((sections.get(k) or {}).get("text", ""))
                                for k in ("jobDescription", "qualifications", "additionalInformation"))
            except ValueError:
                body = ""
        out.append(_candidate(p.get("name"), body.strip(),
                              company=(p.get("company") or {}).get("name", ""),
                              location=_loc(p.get("location")),
                              url=p.get("ref", "")))
    return out


def _recruitee(slug):
    r = _get(f"https://{slug}.recruitee.com/api/offers/")
    if not r:
        return []
    try:
        offers = r.json().get("offers", [])
    except ValueError:
        return []
    return [_candidate(o.get("title"),
                       _strip_html(str(o.get("description", "")) + " " + str(o.get("requirements", ""))),
                       company=o.get("company_name", ""),
                       location=", ".join(str(o.get(k)) for k in ("city", "country") if o.get(k)),
                       url=o.get("careers_url", "")) for o in offers]


def _workable(slug):
    r = _get(f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true")
    if not r:
        return []
    try:
        payload = r.json()
        jobs = payload.get("jobs", [])
    except ValueError:
        return []
    return [_candidate(j.get("title"),
                       _strip_html(str(j.get("description", "")) + " " + str(j.get("requirements", ""))),
                       company=payload.get("name", ""),
                       location=_loc(j.get("location")),
                       url=j.get("url") or j.get("shortlink", "")) for j in jobs]


def _ashby(slug):
    r = _get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=false")
    if not r:
        return []
    try:
        jobs = r.json().get("jobs", [])
    except ValueError:
        return []
    return [_candidate(j.get("title"), _strip_html(j.get("descriptionHtml", "")),
                       location=_loc(j.get("location")),
                       url=j.get("jobUrl") or j.get("applyUrl", "")) for j in jobs]


def _personio(slug):
    """Personio answers 200 with the SAME marketing HTML for any slug,
    invented ones included. Only a parseable XML feed with <position> entries
    counts as a board."""
    r = _get(f"https://{slug}.jobs.personio.de/xml")
    if not r or "<position" not in r.text[:200000]:
        return []
    try:
        root = ET.fromstring(r.text)
    except ET.ParseError:
        return []
    out = []
    for pos in root.iter("position"):
        title = (pos.findtext("name") or "").strip()
        body = " ".join(_strip_html(el.findtext("value") or "")
                        for el in pos.iter("jobDescription"))
        out.append(_candidate(title, body.strip(),
                              company=(pos.findtext("subcompany") or "").strip(),
                              location=(pos.findtext("office") or "").strip()))
    return out


def _breezy(slug):
    r = _get(f"https://{slug}.breezy.hr/json")
    if not r:
        return []
    try:
        jobs = r.json()
    except ValueError:
        return []
    if not isinstance(jobs, list):
        return []
    out = []
    for j in jobs:
        if not isinstance(j, dict) or not j.get("title"):
            continue
        location = j.get("location") or {}
        out.append(_candidate(j.get("title"), _strip_html(j.get("description", "")),
                              company=(j.get("company") or {}).get("name", "")
                              if isinstance(j.get("company"), dict) else "",
                              location=_loc(location),
                              url=j.get("url", "")))
    return out


def _teamtailor(slug):
    r = _get(f"https://{slug}.teamtailor.com/jobs.json")
    if not r:
        return []
    try:
        payload = r.json()
    except ValueError:
        return []
    jobs = payload.get("jobs") if isinstance(payload, dict) else payload
    if not isinstance(jobs, list):
        return []
    out = []
    for j in jobs:
        if not isinstance(j, dict) or not (j.get("title") or j.get("name")):
            continue
        body = j.get("body") or j.get("description") or j.get("pitch") or ""
        out.append(_candidate(j.get("title") or j.get("name"), _strip_html(body),
                              location=_loc(j.get("location")),
                              url=j.get("url") or j.get("careersite_job_url", "")))
    return out


def _bamboohr(slug):
    r = _get(f"https://{slug}.bamboohr.com/careers/list")
    if not r:
        return []
    try:
        payload = r.json()
    except ValueError:
        return []
    jobs = payload.get("result") if isinstance(payload, dict) else payload
    if not isinstance(jobs, list):
        return []
    out = []
    for j in jobs:
        if not isinstance(j, dict) or not j.get("jobOpeningName"):
            continue
        body = ""
        detail = _get(f"https://{slug}.bamboohr.com/careers/{j.get('id')}/detail")
        if detail:
            try:
                body = _strip_html(
                    (detail.json().get("result") or {}).get("description", ""))
            except ValueError:
                body = ""
        out.append(_candidate(j.get("jobOpeningName"), body,
                              location=_loc(j.get("location")),
                              url=f"https://{slug}.bamboohr.com/careers/{j.get('id')}"))
    return out


PROVIDERS = {
    "greenhouse": _greenhouse,
    "lever": _lever,
    "ashby": _ashby,
    "smartrecruiters": _smartrecruiters,
    "recruitee": _recruitee,
    "workable": _workable,
    "personio": _personio,
    "breezy": _breezy,
    "teamtailor": _teamtailor,
    "bamboohr": _bamboohr,
}

_PROVIDER_HOSTS = {
    "greenhouse": "boards-api.greenhouse.io", "lever": "api.lever.co",
    "ashby": "api.ashbyhq.com", "smartrecruiters": "api.smartrecruiters.com",
    "recruitee": "recruitee.com", "workable": "apply.workable.com",
    "personio": "jobs.personio.de", "breezy": "breezy.hr",
    "teamtailor": "teamtailor.com", "bamboohr": "bamboohr.com",
}


# ─── Identity matching ───────────────────────────────────────────────────────

def _fold(text):
    folded = unicodedata.normalize("NFKD", str(text or "")).encode(
        "ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9 ]", " ", folded)


def _norm_title(t):
    t = _fold(t)
    t = re.sub(r"\b\d{1,3}\s*[- ]\s*\d{1,3}\s*%|\b\d{1,3}\s*%", " ", t)
    t = re.sub(r"\b(m|w|d|f|all genders|all)\b[/\s]*", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _norm_company(name):
    folded = _fold(name)
    for suffix in (" ag", " gmbh", " sa", " sarl", " inc", " ltd", " llc",
                   " bv", " nv", " plc", " holding", " group", " schweiz",
                   " switzerland"):
        if folded.strip().endswith(suffix):
            folded = folded.strip()[: -len(suffix)]
    return re.sub(r"\s+", " ", folded).strip()


def company_match(want, candidate_company):
    """True/False when the payload names a company, None when it does not.
    A named different company is a refusal, however exact the title is."""
    cand = _norm_company(candidate_company)
    if not cand:
        return None
    target = _norm_company(want)
    if not target:
        return None
    if target == cand or target in cand or cand in target:
        return True
    ratio = difflib.SequenceMatcher(None, target, cand).ratio()
    return ratio >= 0.85


_LOCATION_STOP = {"switzerland", "schweiz", "suisse", "uae", "united", "arab",
                  "emirates", "hybrid", "remote", "onsite", "on", "site",
                  "area", "greater", "canton", "the", "and"}
_LOCATION_ALIASES = {"zuerich": "zurich", "geneve": "geneva", "genf": "geneva",
                     "basle": "basel", "bale": "basel", "berne": "bern",
                     "lucerne": "luzern", "st": "saint"}


def _location_tokens(value):
    tokens = set()
    for token in _fold(value).split():
        token = _LOCATION_ALIASES.get(token, token)
        if token not in _LOCATION_STOP and len(token) > 2:
            tokens.add(token)
    return tokens


def location_match(want, candidate_location):
    """True when a locality token is shared, False when both sides state a
    locality and none is shared, None when either side is silent or the
    candidate is explicitly remote."""
    cand_raw = str(candidate_location or "").lower()
    if "remote" in cand_raw:
        return True
    want_tokens = _location_tokens(want)
    cand_tokens = _location_tokens(candidate_location)
    if not want_tokens or not cand_tokens:
        return None
    return bool(want_tokens & cand_tokens)


def _as_candidate(item):
    if isinstance(item, dict):
        return _candidate(item.get("title"), item.get("text"),
                          item.get("company", ""), item.get("location", ""),
                          item.get("url", ""))
    title, text = item  # legacy (title, text) provider shape
    return _candidate(title, text)


def best_match(title, candidates, company="", location=""):
    """The closest posting that also matches identity, or None.

    Title ratio alone used to decide; a same-titled posting from another
    company, or the same title in a contradicting city, is a different job
    and is refused here."""
    want = _norm_title(title)
    best, best_ratio = None, 0.0
    for item in candidates or []:
        cand = _as_candidate(item)
        ratio = difflib.SequenceMatcher(None, want, _norm_title(cand["title"])).ratio()
        if ratio < MIN_TITLE_RATIO or ratio <= best_ratio:
            continue
        if company_match(company, cand["company"]) is False:
            continue
        if location_match(location, cand["location"]) is False:
            continue
        best, best_ratio = cand, ratio
    if not best:
        return None
    return {"matched_title": best["title"], "text": best["text"],
            "ratio": round(best_ratio, 2), "company": best["company"],
            "location": best["location"], "url": best["url"],
            "company_match": company_match(company, best["company"]),
            "location_match": location_match(location, best["location"])}


def _usable_text(text):
    text = str(text or "").strip()
    return len(text) >= MIN_USEFUL_CHARS and not is_truncated_description(text)


def _sha(text):
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def _attempt(route, provider, host, outcome, reason="", chars=None):
    row = {"route": route, "provider": provider, "host": host or "",
           "outcome": outcome, "reason": reason}
    if chars is not None:
        row["chars"] = int(chars)
    return row


def _hit(provider, text, matched_title, ratio, url, company="", location="",
         company_ok=None, location_ok=None, slug=""):
    return {"provider": provider, "slug": slug, "url": url or "",
            "matched_title": matched_title or "", "company": company or "",
            "location": location or "", "ratio": ratio,
            "company_match": company_ok, "location_match": location_ok,
            "text": text, "chars": len(text), "sha256": _sha(text),
            "source_host": _host(url) or _PROVIDER_HOSTS.get(provider, "")}


# ─── Official pages ──────────────────────────────────────────────────────────

_DESCRIPTION_NODES = (".show-more-less-html__markup", ".description__text",
                      ".jobs-description__content", "[class*='description']",
                      "[class*='job']", "main", "article")


def _page(url, deadline=None):
    """(text, links) of an official page, cached per run. Links are
    (href, anchor text) pairs for the careers-page route."""
    key = _sha(url)
    if key in _PAGE_CACHE:
        return _PAGE_CACHE[key]
    result = ("", [])
    r = _get(url, deadline=deadline)
    if r:
        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(r.text, "html.parser")
            links = [(urljoin(url, a.get("href")), a.get_text(" ", strip=True))
                     for a in soup.find_all("a", href=True)]
            for tag in soup(["script", "style", "nav", "header", "footer"]):
                tag.decompose()
            node = None
            for selector in _DESCRIPTION_NODES:
                node = soup.select_one(selector)
                if node and len(node.get_text(" ", strip=True)) >= 400:
                    break
                node = None
            text = (node or soup).get_text("\n", strip=True)
            result = (re.sub(r"\n{3,}", "\n\n", text).strip(), links)
        except ImportError:
            result = (_strip_html(r.text), [])
    if len(_PAGE_CACHE) >= _PAGE_CACHE_MAX:
        _PAGE_CACHE.clear()
    _PAGE_CACHE[key] = result
    return result


def _page_identity_ok(job, page_text):
    """An official page counts only when it names the company or the title.
    A careers index that merely loads is not the posting."""
    folded = _fold(page_text)
    company = _norm_company(job.get("company"))
    title_tokens = [t for t in _norm_title(job.get("title")).split()
                    if len(t) > 2]
    company_seen = bool(company) and company in folded
    title_seen = bool(title_tokens) and all(t in folded for t in title_tokens)
    return company_seen, title_seen


def _resolve_official_url(job, attempts, deadline):
    url = str(job.get("url") or "").strip()
    ok, reason = fetchable_url(url)
    if not ok:
        attempts.append(_attempt("official_url", "official_url", _host(url),
                                 "skipped", reason))
        return None
    if time.monotonic() > deadline:
        attempts.append(_attempt("official_url", "official_url", _host(url),
                                 "skipped", "resolver_budget_exceeded"))
        return None
    text, _links = _page(url, deadline=deadline)
    if not _usable_text(text):
        attempts.append(_attempt("official_url", "official_url", _host(url),
                                 "miss", "page_text_missing_short_or_truncated",
                                 chars=len(text)))
        return None
    company_seen, title_seen = _page_identity_ok(job, text)
    if not (company_seen or title_seen):
        attempts.append(_attempt("official_url", "official_url", _host(url),
                                 "refused", "identity_not_on_page",
                                 chars=len(text)))
        return None
    attempts.append(_attempt("official_url", "official_url", _host(url),
                             "resolved", "", chars=len(text)))
    return _hit("official_url", text, job.get("title", ""), 1.0, url,
                company=job.get("company", ""), location=job.get("location", ""),
                company_ok=company_seen or None, location_ok=None)


def _resolve_ats(job, attempts, deadline, providers=None):
    company, title = job.get("company", ""), job.get("title", "")
    slugs = company_slugs(company)
    if not slugs or not title:
        attempts.append(_attempt("ats", "ats", "", "skipped",
                                 "company_or_title_missing"))
        return None
    providers = PROVIDERS if providers is None else providers
    boards_seen = 0
    for slug in slugs:
        for provider_name, fetch in providers.items():
            if time.monotonic() > deadline:
                attempts.append(_attempt("ats", provider_name,
                                         _PROVIDER_HOSTS.get(provider_name, ""),
                                         "skipped", "resolver_budget_exceeded"))
                return None
            try:
                postings = _cached(provider_name, slug, fetch)
            except Exception as exc:  # a provider crash is a miss, recorded
                attempts.append(_attempt("ats", provider_name,
                                         _PROVIDER_HOSTS.get(provider_name, ""),
                                         "error", type(exc).__name__))
                continue
            if not postings:
                continue
            boards_seen += 1
            hit = best_match(title, postings, company=company,
                             location=job.get("location", ""))
            if not hit:
                attempts.append(_attempt(
                    "ats", provider_name, _PROVIDER_HOSTS.get(provider_name, ""),
                    "refused", "no_title_company_location_match"))
                continue
            if not _usable_text(hit["text"]):
                attempts.append(_attempt(
                    "ats", provider_name, _PROVIDER_HOSTS.get(provider_name, ""),
                    "miss", "matched_text_short_or_truncated",
                    chars=len(hit["text"])))
                continue
            attempts.append(_attempt(
                "ats", provider_name, _PROVIDER_HOSTS.get(provider_name, ""),
                "resolved", "", chars=len(hit["text"])))
            return _hit(provider_name, hit["text"], hit["matched_title"],
                        hit["ratio"], hit.get("url", ""),
                        company=hit.get("company", ""),
                        location=hit.get("location", ""),
                        company_ok=hit.get("company_match"),
                        location_ok=hit.get("location_match"), slug=slug)
    attempts.append(_attempt("ats", "ats", "", "miss",
                             "no_matching_board" if boards_seen
                             else "no_public_board_found"))
    return None


_CAREERS_PATHS = ("/careers", "/jobs", "/karriere", "/stellenangebote",
                  "/career", "/open-positions", "/vacancies", "/join-us")


def _official_domain(job):
    for field in ("company_url", "company_website", "website", "employer_url"):
        value = str(job.get(field) or "").strip()
        if value:
            if not value.startswith(("http://", "https://")):
                value = "https://" + value
            ok, _reason = fetchable_url(value)
            if ok:
                return value
    ok, _reason = fetchable_url(job.get("url"))
    if ok:
        parts = urlsplit(str(job.get("url")))
        return f"{parts.scheme}://{parts.netloc}"
    return ""


def _resolve_careers(job, attempts, deadline):
    base = _official_domain(job)
    if not base:
        attempts.append(_attempt("official_careers", "official_careers", "",
                                 "skipped", "no_official_domain_known"))
        return None
    host = _host(base)
    for path in _CAREERS_PATHS:
        if time.monotonic() > deadline:
            attempts.append(_attempt("official_careers", "official_careers",
                                     host, "skipped",
                                     "resolver_budget_exceeded"))
            return None
        page_url = urljoin(base.rstrip("/") + "/", path.lstrip("/"))
        text, links = _page(page_url, deadline=deadline)
        if not text and not links:
            continue
        # The careers index itself is rarely the posting; follow same-host
        # links whose anchor matches the title, strongest first.
        scored = []
        for href, anchor in links:
            if _host(href) != host:
                continue
            ok, _reason = fetchable_url(href)
            if not ok:
                continue
            ratio = difflib.SequenceMatcher(
                None, _norm_title(job.get("title")), _norm_title(anchor)).ratio()
            if ratio >= MIN_TITLE_RATIO:
                scored.append((ratio, href))
        for ratio, href in sorted(scored, reverse=True)[:3]:
            if time.monotonic() > deadline:
                break
            posting_text, _links = _page(href, deadline=deadline)
            if not _usable_text(posting_text):
                continue
            company_seen, title_seen = _page_identity_ok(job, posting_text)
            if not (company_seen or title_seen):
                attempts.append(_attempt("official_careers", "official_careers",
                                         host, "refused",
                                         "identity_not_on_page",
                                         chars=len(posting_text)))
                continue
            attempts.append(_attempt("official_careers", "official_careers",
                                     host, "resolved", "",
                                     chars=len(posting_text)))
            return _hit("official_careers", posting_text, job.get("title", ""),
                        round(ratio, 2), href,
                        company=job.get("company", ""),
                        location=job.get("location", ""),
                        company_ok=company_seen or None, location_ok=None)
    attempts.append(_attempt("official_careers", "official_careers", host,
                             "miss", "no_matching_careers_posting"))
    return None


# ─── The chain ───────────────────────────────────────────────────────────────

def resolve_job(job, adzuna_lookup=None, providers=None, total_timeout=None):
    """Run the full deterministic chain for one posting record.

    Returns a provenance dict, always: status resolved|unresolved, the hit
    fields when resolved, every attempt with its outcome and reason, and a
    failure_reason when unresolved. `adzuna_lookup(job)` is injected by the
    enricher (it owns the Adzuna quota); it returns a matched candidate dict
    or None, and its text is accepted as full only when it is not truncated,
    which Adzuna text normally is.
    """
    attempts = []
    budget = TOTAL_TIMEOUT if total_timeout is None else total_timeout
    deadline = time.monotonic() + max(0.0, budget)

    hit = _resolve_official_url(job, attempts, deadline)
    if hit is None:
        hit = _resolve_ats(job, attempts, deadline, providers=providers)
    teaser = None
    if hit is None:
        if adzuna_lookup is None:
            attempts.append(_attempt("adzuna", "adzuna", "api.adzuna.com",
                                     "skipped", "adzuna_not_configured"))
        elif time.monotonic() > deadline:
            attempts.append(_attempt("adzuna", "adzuna", "api.adzuna.com",
                                     "skipped", "resolver_budget_exceeded"))
        else:
            try:
                candidate = adzuna_lookup(job)
            except Exception as exc:
                candidate = None
                attempts.append(_attempt("adzuna", "adzuna", "api.adzuna.com",
                                         "error", type(exc).__name__))
            if candidate and candidate.get("budget_exhausted"):
                attempts.append(_attempt("adzuna", "adzuna", "api.adzuna.com",
                                         "skipped", "adzuna_budget_exhausted"))
                candidate = None
            if candidate:
                text = str(candidate.get("description") or "").strip()
                if _usable_text(text):
                    attempts.append(_attempt("adzuna", "adzuna",
                                             "api.adzuna.com", "resolved", "",
                                             chars=len(text)))
                    hit = _hit("adzuna", text, candidate.get("title", ""),
                               candidate.get("match_ratio"), candidate.get("url", ""),
                               company=candidate.get("company", ""),
                               location=candidate.get("location", ""),
                               company_ok=True, location_ok=None)
                else:
                    # The normal Adzuna case: a 500-character teaser. It can
                    # repair an absent description to a capped lead, but it
                    # is not full text and never lifts the cap.
                    teaser = candidate
                    attempts.append(_attempt(
                        "adzuna", "adzuna", "api.adzuna.com", "miss",
                        "adzuna_text_truncated_not_full", chars=len(text)))
            elif not attempts or attempts[-1]["route"] != "adzuna":
                attempts.append(_attempt("adzuna", "adzuna", "api.adzuna.com",
                                         "miss", "no_identity_match"))
    if hit is None:
        hit = _resolve_careers(job, attempts, deadline)

    if hit is not None:
        return {"status": "resolved", "provider": hit["provider"],
                "source_host": hit["source_host"],
                "source_url": _clean_url(hit["url"]),
                "matched_title": hit["matched_title"], "ratio": hit["ratio"],
                "company_match": hit["company_match"],
                "location_match": hit["location_match"],
                "chars": hit["chars"], "sha256": hit["sha256"],
                "text": hit["text"], "attempts": attempts,
                "failure_reason": ""}
    reasons = [a["reason"] for a in attempts if a["reason"]]
    return {"status": "unresolved", "provider": "", "source_host": "",
            "source_url": "", "matched_title": "", "ratio": None,
            "company_match": None, "location_match": None, "chars": 0,
            "sha256": "", "text": "", "attempts": attempts,
            "teaser_candidate": teaser,
            "failure_reason": "; ".join(dict.fromkeys(reasons))
            or "full_text_not_found"}


def _clean_url(url):
    """Provenance URL without query or fragment: tracking parameters and
    credential-shaped values never enter a record or digest."""
    link = str(url or "").strip()
    if not link:
        return ""
    parts = urlsplit(link)
    if not parts.hostname:
        return ""
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def provenance_of(result):
    """Metadata-only view of a resolve_job result, safe for records and
    digests: no posting text, no query strings."""
    return {k: result.get(k) for k in (
        "status", "provider", "source_host", "source_url", "matched_title",
        "ratio", "company_match", "location_match", "chars", "sha256",
        "attempts", "failure_reason")}


def resolve(company, title, verbose=False):
    """Legacy ATS-only lookup: full posting text for company+title, or None.

    Kept for callers that only have a company and title. The pipeline path
    is resolve_job, which runs the whole chain and records provenance."""
    attempts = []
    job = {"company": company, "title": title, "location": "", "url": ""}
    hit = _resolve_ats(job, attempts, time.monotonic() + TOTAL_TIMEOUT)
    if verbose:
        for row in attempts:
            print(f"    {row['route']}/{row['provider']}: {row['outcome']} "
                  f"{row['reason']}")
    if not hit:
        return None
    return {"provider": hit["provider"], "slug": hit["slug"],
            "url": hit["url"] or None, "matched_title": hit["matched_title"],
            "company": hit["company"], "location": hit["location"],
            "ratio": hit["ratio"], "text": hit["text"]}


def main():
    ap = argparse.ArgumentParser(description="Find a posting's full text on official routes.")
    ap.add_argument("--company", required=True)
    ap.add_argument("--title", required=True)
    ap.add_argument("--location", default="")
    ap.add_argument("--url", default="")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    job = {"company": args.company, "title": args.title,
           "location": args.location, "url": args.url}
    result = resolve_job(job)
    if args.verbose or result["status"] != "resolved":
        print(json.dumps(provenance_of(result), indent=2))
    if result["status"] != "resolved":
        print(f"Not found: {args.title} @ {args.company}")
        return 1
    print(f"Found via {result['provider']} on {result['source_host']} "
          f"(title match {result['ratio']})")
    print(f"Matched title: {result['matched_title']}")
    print(f"{result['chars']} chars, sha256 {result['sha256'][:12]}\n")
    print(result["text"][:1200])
    return 0


if __name__ == "__main__":
    sys.exit(main())
