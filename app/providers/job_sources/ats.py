"""Company career sites via the public job-board APIs of their ATS: Greenhouse, Lever, Ashby, SmartRecruiters.

These are the same postings a company shows on its own careers page, read from the official public endpoints.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app.providers.job_sources.base import (
    RawJob,
    SearchTerms,
    clean_html,
    location_matches,
    looks_remote,
    parse_date,
    title_matches,
)

logger = logging.getLogger(__name__)

BOARD_CACHE_TTL = 30 * 60
MAX_PARALLEL_BOARDS = 12

# kind:slug:Company name — checked against the live APIs; extend with JOB_COMPANY_BOARDS.
DEFAULT_BOARDS: tuple[str, ...] = (
    "greenhouse:gitlab:GitLab", "greenhouse:hellofresh:HelloFresh", "greenhouse:contentful:Contentful",
    "greenhouse:n26:N26", "greenhouse:celonis:Celonis", "greenhouse:trivago:trivago", "greenhouse:sumup:SumUp",
    "greenhouse:adyen:Adyen", "greenhouse:monzo:Monzo", "greenhouse:duolingo:Duolingo", "greenhouse:airbnb:Airbnb",
    "greenhouse:stripe:Stripe", "greenhouse:figma:Figma", "greenhouse:reddit:Reddit", "greenhouse:dropbox:Dropbox",
    "greenhouse:pinterest:Pinterest", "greenhouse:raisin:Raisin", "greenhouse:wolt:Wolt",
    "greenhouse:datadog:Datadog", "greenhouse:elastic:Elastic", "greenhouse:cloudflare:Cloudflare",
    "greenhouse:mongodb:MongoDB", "greenhouse:twilio:Twilio", "greenhouse:squarespace:Squarespace",
    "greenhouse:vercel:Vercel",
    "lever:spotify:Spotify", "lever:palantir:Palantir",
    "ashby:ramp:Ramp", "ashby:notion:Notion", "ashby:linear:Linear", "ashby:openai:OpenAI",
    "ashby:posthog:PostHog", "ashby:n8n:n8n", "ashby:supabase:Supabase", "ashby:lovable:Lovable",
    "ashby:synthesia:Synthesia", "ashby:elevenlabs:ElevenLabs",
    "smartrecruiters:DeliveryHero:Delivery Hero", "smartrecruiters:BoschGroup:Bosch",
    "smartrecruiters:Ubisoft2:Ubisoft", "smartrecruiters:Continental:Continental",
)


@dataclass(frozen=True, slots=True)
class Board:
    kind: str
    slug: str
    company: str

    @classmethod
    def parse(cls, spec: str) -> Board | None:
        parts = [p.strip() for p in spec.split(":", 2)]
        if len(parts) < 2 or parts[0] not in ATS_KINDS or not parts[1]:
            return None
        return cls(parts[0], parts[1], parts[2] if len(parts) == 3 and parts[2] else parts[1])

    @property
    def code(self) -> str:
        return f"{self.kind}:{self.slug}"


_cache: dict[str, tuple[float, list[RawJob]]] = {}


async def _cached(key: str, loader) -> list[RawJob]:  # type: ignore[no-untyped-def]
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < BOARD_CACHE_TTL:
        return hit[1]
    jobs = await loader()
    _cache[key] = (time.monotonic(), jobs)
    return jobs


def clear_cache() -> None:
    _cache.clear()


# --- list loaders: whole board, cached -------------------------------------------------------------

async def _greenhouse(client: httpx.AsyncClient, b: Board) -> list[RawJob]:
    r = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{b.slug}/jobs")
    r.raise_for_status()
    out = []
    for d in r.json().get("jobs", []):
        loc = (d.get("location") or {}).get("name")
        out.append(RawJob(
            source=b.code, external_id=str(d["id"]), title=d.get("title") or "",
            company=d.get("company_name") or b.company, url=d.get("absolute_url") or "", location=loc,
            remote=looks_remote(loc, d.get("title")),
            published_at=parse_date(d.get("first_published") or d.get("updated_at")), needs_details=True,
        ))
    return out


async def _lever(client: httpx.AsyncClient, b: Board) -> list[RawJob]:
    r = await client.get(f"https://api.lever.co/v0/postings/{b.slug}", params={"mode": "json"})
    r.raise_for_status()
    out = []
    for d in r.json():
        cat = d.get("categories") or {}
        sections = "\n\n".join(
            f"{s.get('text', '')}\n{clean_html(s.get('content'))}" for s in d.get("lists") or [])
        out.append(RawJob(
            source=b.code, external_id=str(d["id"]), title=d.get("text") or "", company=b.company,
            url=d.get("hostedUrl") or "", apply_url=d.get("applyUrl"), location=cat.get("location"),
            description="\n\n".join(x for x in (d.get("descriptionPlain"), sections, d.get("additionalPlain")) if x)[:20000],
            remote=d.get("workplaceType") == "remote" or looks_remote(cat.get("location")),
            employment_type=cat.get("commitment"), published_at=parse_date(d.get("createdAt")),
        ))
    return out


async def _ashby(client: httpx.AsyncClient, b: Board) -> list[RawJob]:
    r = await client.get(f"https://api.ashbyhq.com/posting-api/job-board/{b.slug}",
                         params={"includeCompensation": "false"})
    r.raise_for_status()
    out = []
    for d in r.json().get("jobs", []):
        if d.get("isListed") is False:
            continue
        out.append(RawJob(
            source=b.code, external_id=str(d["id"]), title=d.get("title") or "", company=b.company,
            url=d.get("jobUrl") or "", apply_url=d.get("applyUrl"), location=d.get("location"),
            description=(d.get("descriptionPlain") or clean_html(d.get("descriptionHtml")))[:20000],
            remote=bool(d.get("isRemote")) or d.get("workplaceType") == "Remote",
            employment_type=d.get("employmentType"), published_at=parse_date(d.get("publishedAt")),
        ))
    return out


def _smartrecruiters_job(b: Board, d: dict[str, Any]) -> RawJob:
    loc = d.get("location") or {}
    place = loc.get("fullLocation") or ", ".join(x for x in (loc.get("city"), loc.get("country", "").upper()) if x)
    return RawJob(
        source=b.code, external_id=str(d["id"]), title=d.get("name") or "",
        company=(d.get("company") or {}).get("name") or b.company,
        url=f"https://jobs.smartrecruiters.com/{b.slug}/{d['id']}", location=place or None,
        remote=bool(loc.get("remote")) or looks_remote(place),
        employment_type=(d.get("typeOfEmployment") or {}).get("label"),
        published_at=parse_date(d.get("releasedDate")), needs_details=True,
    )


# --- adapter -------------------------------------------------------------------------------------------

_LOADERS = {"greenhouse": _greenhouse, "lever": _lever, "ashby": _ashby}
ATS_KINDS = (*_LOADERS, "smartrecruiters")


class CompanyBoards:
    """Searches many company career boards at once (titles matched locally, SmartRecruiters server-side)."""

    code = "company_boards"
    name = "Company career sites"

    def __init__(self, boards: list[Board]) -> None:
        self.boards = boards

    async def search(self, client: httpx.AsyncClient, terms: SearchTerms) -> list[RawJob]:
        semaphore = asyncio.Semaphore(MAX_PARALLEL_BOARDS)

        async def one(board: Board) -> list[RawJob]:
            async with semaphore:
                try:
                    if board.kind == "smartrecruiters":
                        jobs = await self._smartrecruiters(client, board, terms)
                    else:
                        jobs = await _cached(board.code, lambda: _LOADERS[board.kind](client, board))
                except (httpx.HTTPError, ValueError, KeyError) as exc:
                    logger.info("board %s failed: %s", board.code, exc)
                    return []
                return [j for j in jobs if title_matches(j.title, terms) and location_matches(j, terms)]

        results = await asyncio.gather(*(one(b) for b in self.boards))
        return [job for jobs in results for job in jobs]

    async def _smartrecruiters(self, client: httpx.AsyncClient, b: Board, terms: SearchTerms) -> list[RawJob]:
        out: dict[str, RawJob] = {}
        for phrase in (terms.titles or [""])[:3]:
            key = f"{b.code}?{phrase}"

            async def load(phrase: str = phrase) -> list[RawJob]:
                r = await client.get(f"https://api.smartrecruiters.com/v1/companies/{b.slug}/postings",
                                     params={"q": phrase, "limit": 100})
                r.raise_for_status()
                return [_smartrecruiters_job(b, d) for d in r.json().get("content", [])]

            for job in await _cached(key, load):
                out[job.external_id] = job
        return list(out.values())

    async def details(self, client: httpx.AsyncClient, job: RawJob) -> RawJob:
        if not job.needs_details:
            return job
        kind, slug = job.source.split(":", 1)
        if kind == "greenhouse":
            r = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job.external_id}")
            r.raise_for_status()
            job.description = clean_html(r.json().get("content"))
        elif kind == "smartrecruiters":
            r = await client.get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{job.external_id}")
            r.raise_for_status()
            data = r.json()
            sections = (data.get("jobAd") or {}).get("sections") or {}
            job.description = "\n\n".join(
                f"{s.get('title', '')}\n{clean_html(s.get('text'))}".strip()
                for key in ("jobDescription", "qualifications", "additionalInformation", "companyDescription")
                if (s := sections.get(key)) and s.get("text"))[:20000]
            job.apply_url = data.get("applyUrl") or job.apply_url
            job.url = data.get("postingUrl") or job.url
        job.needs_details = False
        return job
