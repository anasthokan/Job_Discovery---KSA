"""Rank stored listings against a role title and a free-text description."""

from __future__ import annotations

import re

from jobscraper.jd_to_cv import SKILL_RELATED, STOPWORDS
from jobscraper.recommend import _TITLE_GENERIC, _TITLE_NOISE
from jobscraper.resume_parser import SKILL_CANONICAL

# Words that show up in almost every posting and should not pull a job in.
_FILLER = {
    "a",
    "an",
    "as",
    "at",
    "be",
    "by",
    "do",
    "if",
    "in",
    "is",
    "it",
    "its",
    "of",
    "on",
    "or",
    "so",
    "to",
    "we",
    "ability",
    "abilities",
    "based",
    "build",
    "building",
    "candidate",
    "candidates",
    "communication",
    "company",
    "develop",
    "developing",
    "environment",
    "ensure",
    "excellent",
    "knowledge",
    "looking",
    "opportunity",
    "position",
    "preferred",
    "provide",
    "requirements",
    "responsibilities",
    "responsible",
    "skill",
    "skills",
    "support",
    "working",
}
_STOP = STOPWORDS | _TITLE_NOISE | _FILLER
_TOKEN_RE = re.compile(r"[a-z0-9+#]+")
# One-word forms that should match the split title ("Full-Stack", "Front End").
_COMPOUNDS = {
    "fullstack": ("full", "stack"),
    "frontend": ("front", "end"),
    "backend": ("back", "end"),
}

_SKILL_PATTERNS: list[tuple[re.Pattern[str], str]] = []
for _key in sorted(SKILL_CANONICAL, key=len, reverse=True):
    _name = SKILL_CANONICAL[_key].lower()
    _SKILL_PATTERNS.append(
        (re.compile(rf"(?<![a-z0-9+#]){re.escape(_key.lower())}(?![a-z0-9+#])"), _name)
    )


def search_jobs(jobs: list[dict], *, title: str = "", description: str = "") -> list[dict]:
    """Return copies of jobs that overlap the title, the description, or both.

    Title words are compared with the listing title. Description words are
    compared with the listing title, skills, and description. Highest score
    comes first. Each row has ``match.score`` (1-100) and ``match.title_match``.
    """
    query_title = _terms(title, drop_generic=True)
    query_description = _terms(description, drop_generic=False)
    if not query_title and not query_description:
        return []
    ranked: list[dict] = []
    for job in jobs:
        match = _score_job(job, query_title, query_description)
        if match["score"] <= 0:
            continue
        ranked.append({**job, "match": match})
    ranked.sort(
        key=lambda row: (
            -row["match"]["score"],
            0 if row["match"]["title_match"] else 1,
            _age(row),
            row.get("title") or "",
        )
    )
    return ranked


def matched_on(title: str, description: str) -> str:
    """Which query fields were sent: title, description, or title_and_description."""
    has_title = bool((title or "").strip())
    has_description = bool((description or "").strip())
    if has_title and has_description:
        return "title_and_description"
    if has_title:
        return "title"
    return "description"


def _score_job(job: dict, query_title: list[str], query_description: list[str]) -> dict:
    title_terms = _terms(str(job.get("title") or ""), drop_generic=False)
    body_terms = _terms(_job_blob(job), drop_generic=False)
    title_ratio, title_hits = _coverage(query_title, title_terms)
    # A title query can still find the role when those words are only in the posting.
    title_in_body, title_body_hits = _coverage(query_title, body_terms)
    desc_ratio, desc_hits = _coverage(query_description, body_terms)
    title_match = bool(title_hits)
    desc_hit = _description_hit(desc_hits, len(query_description))

    if query_title and query_description:
        if not title_match and not desc_hit:
            covered = 0.0
        else:
            covered = 0.65 * title_ratio + 0.35 * (desc_ratio if desc_hit else 0.0)
    elif query_title:
        if title_match:
            covered = title_ratio
        elif title_body_hits:
            covered = 0.55 * title_in_body
        else:
            covered = 0.0
    elif desc_hit:
        covered = desc_ratio
    else:
        covered = 0.0

    if covered <= 0:
        score = 0
    else:
        score = max(1, min(100, int(round(100 * covered))))
    return {
        "score": score,
        "title_match": title_match,
        "matched_title_terms": title_hits,
        "matched_description_terms": desc_hits if desc_hit or title_match else [],
    }


def _description_hit(hits: list[str], query_len: int) -> bool:
    """A long description needs more than one accidental shared word."""
    count = len(hits)
    if count <= 0 or query_len <= 0:
        return False
    if query_len <= 3:
        return True
    if query_len <= 8:
        return count >= 2 or count / query_len >= 0.34
    return count >= 3 and count / query_len >= 0.15


def _coverage(query: list[str], found: list[str]) -> tuple[float, list[str]]:
    if not query:
        return 0.0, []
    haystack = set(found)
    hits: list[str] = []
    points = 0.0
    for term in query:
        if term in haystack:
            hits.append(term)
            points += 1.0
            continue
        related = SKILL_RELATED.get(term, ())
        if any(item in haystack for item in related):
            hits.append(term)
            points += 0.5
    return points / len(query), hits


def _job_blob(job: dict) -> str:
    skills = job.get("skills") or []
    if not isinstance(skills, list):
        skills = [skills]
    return " ".join(
        [
            str(job.get("title") or ""),
            " ".join(str(item) for item in skills),
            str(job.get("description") or ""),
        ]
    )


def _terms(text: str, *, drop_generic: bool) -> list[str]:
    raw = str(text or "").lower()
    if not raw.strip():
        return []
    found: list[str] = []
    seen: set[str] = set()

    def add(term: str) -> None:
        cleaned = term.strip().lower()
        if not cleaned or cleaned in seen:
            return
        if cleaned in _STOP:
            return
        if drop_generic and cleaned in _TITLE_GENERIC:
            return
        if len(cleaned) < 2:
            return
        seen.add(cleaned)
        found.append(cleaned)

    masked = raw
    for pattern, name in _SKILL_PATTERNS:
        if pattern.search(masked):
            add(name)
            masked = pattern.sub(" ", masked)
    tokens = _TOKEN_RE.findall(masked)
    expanded: list[str] = []
    for token in tokens:
        parts = _COMPOUNDS.get(token)
        if parts:
            expanded.extend(parts)
        else:
            expanded.append(SKILL_CANONICAL.get(token, token).lower())
    # "full stack" and "full-stack" meet "fullstack".
    for left, right in zip(expanded, expanded[1:]):
        joined = left + right
        if joined in _COMPOUNDS:
            expanded.extend(_COMPOUNDS[joined])
    for token in expanded:
        add(token)
    if found or not drop_generic:
        return found
    # "Senior Manager" has no specific word. Search those role words anyway.
    return _terms(text, drop_generic=False)


def _age(job: dict) -> int:
    raw = job.get("daysAgo")
    try:
        return max(int(raw), 0)
    except (TypeError, ValueError):
        return 10**9
