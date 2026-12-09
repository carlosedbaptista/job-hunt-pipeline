"""
fact_base.py -- the candidate's verified facts, retrievable per job.

Every sentence the pipeline writes about the candidate has to be one he can
defend in an interview. Until now the cover letter and CV summary prompts
received the whole profile as loose text and were TOLD not to invent; the
verifier (agents/claim_verifier.py) had nothing to check a draft against.

This module turns the approved data into a fact base: one short, citable
fact per line, each with a stable id ("exp1.b2", "edu1", "proj2.b1").

Where the facts come from (none of it lives in this public repo):
  * config/candidate_profile.json -- the profile the CV is rendered from,
    gitignored and restored in CI from the CANDIDATE_PROFILE_B64 secret.
    If it is in the profile, the candidate already approved it.
  * config/candidate_facts.json   -- OPTIONAL, gitignored: extra approved
    facts the profile has no field for (a confirmed number, an exact degree
    name). Same shape as config/candidate_facts.example.json, which is
    fictional and is the only copy in the repo.

Retrieval is the same BM25 as agents/history_rag.py: local, no new service,
no embeddings (the Moonshot API has none). A few facts are PINNED -- the
backbone every letter needs (who he is, where he worked, what he studied,
languages) -- and the rest are ranked against the job posting. The draft
prompt receives pinned + top-k, each with its id, and nothing else about
the candidate.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from history_rag import BM25  # noqa: E402  (same retriever, one implementation)

FACTS_PATH = "config/candidate_facts.json"
PROFILE_PATH = "config/candidate_profile.json"

# Facts handed to a draft beyond the pinned ones. A real profile has ~30-50
# facts; 12 keeps the prompt focused without starving it.
DEFAULT_K = 12


def _clean(text):
    return " ".join(str(text or "").split())


def _employer(company):
    """'Acme AG -- via agency' -> 'Acme AG' (the CV's double-dash notes)."""
    return _clean(str(company or "").split("--")[0])


def facts_from_profile(profile):
    """One fact per citable line of the profile. Ids are positional and
    stable for a given profile, so a review can say WHICH fact backs a
    sentence."""
    profile = profile or {}
    facts = []

    def add(fid, text, kind, pinned=False):
        text = _clean(text)
        if text:
            facts.append({"id": fid, "text": text, "kind": kind, "pinned": pinned})

    if profile.get("role"):
        add("role", f"Current role: {profile['role']}", "identity", pinned=True)
    if profile.get("summary"):
        add("summary", f"In his own words: {profile['summary']}", "identity", pinned=True)

    for i, exp in enumerate(profile.get("experience") or [], start=1):
        head = f"{exp.get('title', '')} at {_employer(exp.get('company'))}"
        extra = ", ".join(x for x in (_clean(exp.get("period")), _clean(exp.get("location"))) if x)
        add(f"exp{i}", head + (f" ({extra})" if extra else ""), "experience", pinned=True)
        for j, bullet in enumerate(exp.get("bullets") or [], start=1):
            add(f"exp{i}.b{j}", f"{head}: {bullet}", "experience")

    for i, pr in enumerate(profile.get("projects") or [], start=1):
        title = _clean(pr.get("title"))
        add(f"proj{i}", f"Project: {title}", "project")
        for j, bullet in enumerate(pr.get("bullets") or [], start=1):
            add(f"proj{i}.b{j}", f"Project {title}: {bullet}", "project")

    for i, ed in enumerate(profile.get("education") or [], start=1):
        parts = [ed.get("degree", ""), ed.get("institution", "")]
        text = " at ".join(_clean(p) for p in parts if _clean(p))
        if ed.get("period"):
            text += f" ({_clean(ed['period'])})"
        add(f"edu{i}", f"Education: {text}", "education", pinned=True)

    skills = profile.get("skills") or {}
    labels = {"technical_default": "Technical skills",
              "technical_data_focused": "Data skills",
              "technical_ai_focused": "AI skills",
              "communication": "Communication skills"}
    for key, label in labels.items():
        values = [_clean(s) for s in (skills.get(key) or []) if _clean(s)]
        if values:
            add(f"skills.{key}", f"{label}: {', '.join(values)}", "skill",
                pinned=(key == "technical_default"))
    for i, cert in enumerate(skills.get("certifications") or [], start=1):
        add(f"cert{i}", f"Certification: {cert}", "certification")

    if profile.get("languages"):
        add("languages", f"Languages: {profile['languages']}", "language", pinned=True)
    if profile.get("permit"):
        add("permit", f"Work permit: {profile['permit']}", "identity", pinned=True)
    if profile.get("relocation_date"):
        add("relocation", f"Relocated to Switzerland: {profile['relocation_date']}",
            "identity", pinned=True)
    return facts


def load_extra_facts(path=None):
    """Approved facts with no profile field. Missing or malformed -> []:
    the profile alone is a complete base, this file only adds to it."""
    try:
        with open(path or FACTS_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    rows = data.get("facts") if isinstance(data, dict) else data
    out = []
    for i, row in enumerate(rows or [], start=1):
        if not isinstance(row, dict) or not _clean(row.get("text")):
            continue
        out.append({"id": _clean(row.get("id")) or f"extra{i}",
                    "text": _clean(row["text"]),
                    "kind": _clean(row.get("kind")) or "extra",
                    "pinned": bool(row.get("pinned"))})
    return out


class FactBase:
    """The approved facts plus a BM25 index over them."""

    def __init__(self, facts):
        seen = set()
        self.facts = []
        for fact in facts:
            if fact["id"] in seen:  # first definition wins; ids must be unique
                continue
            seen.add(fact["id"])
            self.facts.append(fact)
        self.by_id = {f["id"]: f for f in self.facts}
        self._index = BM25(self.facts) if self.facts else None

    def __len__(self):
        return len(self.facts)

    def get(self, fact_id):
        return self.by_id.get(str(fact_id))

    def search(self, query, k=5):
        """[(bm25_score, fact)] best first; only facts sharing a term."""
        if not self._index:
            return []
        return self._index.search(query, k=k)

    def for_job(self, title, description, k=DEFAULT_K):
        """Pinned facts, then the k unpinned facts most relevant to the job.

        When fewer than k facts share a term with the posting, the rest of
        the slots go to the remaining facts in profile order: they are just
        as verified, and an empty slot helps nobody."""
        pinned = [f for f in self.facts if f["pinned"]]
        hits = [f for _, f in self.search(f"{title} {description}", k=len(self.facts))
                if not f["pinned"]]
        ranked = hits[:k]
        if len(ranked) < k:
            chosen = {f["id"] for f in ranked}
            ranked += [f for f in self.facts
                       if not f["pinned"] and f["id"] not in chosen][:k - len(ranked)]
        return pinned + ranked


def build(profile=None, facts_path=None, profile_path=None):
    """The fact base the pipeline uses: profile facts + optional extras.
    Paths resolve at call time, so tests can point them away from the real,
    gitignored files."""
    if profile is None:
        try:
            with open(profile_path or PROFILE_PATH, encoding="utf-8") as f:
                profile = json.load(f)
        except (OSError, ValueError):
            profile = {}
    return FactBase(facts_from_profile(profile) + load_extra_facts(facts_path or FACTS_PATH))


def format_facts(facts):
    """'[exp1.b2] text' lines: the ids the draft and the review share."""
    return "\n".join(f"[{f['id']}] {f['text']}" for f in facts)


_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


def numbers_in(text):
    """Every number in a text, normalised ('1,000' and '1000' match)."""
    return {n.replace(",", "").rstrip(".") for n in _NUMBER.findall(str(text or ""))}
