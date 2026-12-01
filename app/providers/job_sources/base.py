"""Common types for job sources (public company job boards and open job feeds)."""

from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

import httpx

from app.services.cover_letters.vacancy import html_to_text

USER_AGENT = "AIJobCopilot/1.0 (+job search assistant)"
MAX_DESCRIPTION = 20000


@dataclass(slots=True)
class SearchTerms:
    """What a source needs to know to search (built from the user's request)."""

    titles: list[str]                    # role keywords, lowercase ("content creator", "designer")
    locations: list[str] = field(default_factory=list)  # lowercase city / country names
    remote_only: bool = False
    home: list[str] = field(default_factory=list)  # candidate's city / country: limits region-locked remote jobs


@dataclass(slots=True)
class RawJob:
    source: str                 # source code, e.g. "karriere_at", "greenhouse:stripe"
    external_id: str
    title: str
    company: str
    url: str
    location: str | None = None
    description: str = ""       # plain text
    apply_url: str | None = None
    remote: bool | None = None
    employment_type: str | None = None
    salary_min: float | None = None
    salary_max: float | None = None
    salary_currency: str | None = None
    salary_period: str | None = None
    published_at: datetime | None = None
    tags: list[str] = field(default_factory=list)
    needs_details: bool = False  # description must be fetched separately (see JobSourceAdapter.details)

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.title, self.company)


_GENDER = re.compile(r"\((?:[mwfdxi]\s*[/|,*]\s*){1,3}[mwfdxi]\)|\b[mwfd]/[mwfd]/[mwfdx]\b|:in\b|\*in\b|/in\b|innen\b", re.I)
_LEGAL = re.compile(r"\b(gmbh|ag|kg|og|e\.?u\.?|se|ltd|inc|llc|co|& co|gesmbh|mbh|holding|austria|österreich|"
                    r"deutschland|group|gruppe)\b\.?", re.I)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9а-яёіїєґäöüß]+", " ", text.lower()).strip()


def fingerprint(title: str, company: str) -> str:
    """Same job on two portals → same fingerprint ("(m/w/d)", gendered endings, legal forms ignored)."""
    # "Title (m/w/d) - Standort Wien" and "Title" are one job; "ACME GmbH Standort Wien" and "ACME" one company.
    t = _norm(_GENDER.sub(" ", re.split(r"\s+[-–|]\s+", title, maxsplit=1)[0]))
    words = [w for w in _norm(_LEGAL.sub(" ", company)).split() if len(w) > 2]
    c = words[0] if words else ""
    return hashlib.sha256(f"{t}|{c}".encode()).hexdigest()


class JobSourceAdapter(Protocol):
    code: str
    name: str

    async def search(self, client: httpx.AsyncClient, terms: SearchTerms) -> list[RawJob]: ...

    async def details(self, client: httpx.AsyncClient, job: RawJob) -> RawJob: ...


class JobSourceError(Exception):
    pass


def clean_html(value: str | None) -> str:
    if not value:
        return ""
    text = html_to_text(html.unescape(value)) if "<" in value or "&lt;" in value else value
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:MAX_DESCRIPTION]


def parse_date(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)):
            ts = value / 1000 if value > 10**11 else value  # Lever uses milliseconds
            return datetime.fromtimestamp(ts, tz=UTC)
        text = str(value).strip().replace("Z", "+00:00")
        if " " in text and "T" not in text:
            text = text.replace(" ", "T", 1)
        parsed = datetime.fromisoformat(text)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except (ValueError, OverflowError, OSError):
        return None


_REMOTE_RE = re.compile(r"\bremote\b|\banywhere\b|homeoffice|home office|remote-first|удал[её]нн|віддален", re.IGNORECASE)


def looks_remote(*values: str | None) -> bool:
    return any(v and _REMOTE_RE.search(v) for v in values)


def _word_hit(token: str, words: set[str]) -> bool:
    # exact word, or a short inflection of it (designer -> designerin, manager -> managerin, entwickler -> entwicklerin)
    return token in words or (len(token) >= 6 and any(w.startswith(token) and len(w) - len(token) <= 2 for w in words))


def title_matches(title: str, terms: SearchTerms) -> bool:
    """A job is relevant when every word of one of the role keywords occurs in its title."""
    if not terms.titles:
        return True
    words = set(re.findall(r"[\w+#.]+", title.lower()))
    for phrase in terms.titles:
        tokens = re.findall(r"[\w+#.]+", phrase.lower())
        if tokens and all(_word_hit(t, words) for t in tokens):
            return True
    return False


_OPEN_REMOTE = re.compile(r"worldwide|anywhere|global|europe|emea|\beu\b|international", re.IGNORECASE)
_REMOTE_WORD = re.compile(r"\bremote\b|\(|\)|,|\s+", re.IGNORECASE)


def location_matches(job: RawJob, terms: SearchTerms) -> bool:
    remote = job.remote if job.remote is not None else looks_remote(job.location, job.title)
    loc = (job.location or "").lower()
    in_place = any(place in loc for place in terms.locations)
    allowed = terms.locations or terms.home
    if remote and allowed and not any(place in loc for place in allowed):
        # "Remote (United States)" is not open to someone in Berlin; "Remote", "Remote (Europe)" are.
        restriction = _REMOTE_WORD.sub("", loc)
        remote = not restriction or bool(_OPEN_REMOTE.search(loc))
    if terms.remote_only:
        return remote
    if not terms.locations:
        return True
    return remote or in_place
