"""Job search: query all sources in parallel → dedupe → score against the CV → AI fit for the best → save."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database.models import User
from app.database.models.jobs import JobListing, JobMatch
from app.database.repositories.audit import audit
from app.prompts import load_prompt, untrusted
from app.providers.job_sources import (
    SOURCE_PRIORITY,
    JobSourceAdapter,
    RawJob,
    get_job_sources,
)
from app.providers.job_sources.base import USER_AGENT
from app.providers.llm import LLMError, get_llm
from app.schemas.cv import ParsedCV
from app.schemas.jobs import JobFitBatch, JobQuery
from app.services.ai.grounding import is_grounded
from app.services.cv.facts import facts_payload, facts_text
from app.services.jobs.filters import JobFilters, passes
from app.services.jobs.query import to_terms
from app.services.matching.scorer import (
    Scored,
    apply_ai_fit,
    candidate_skills,
    score_job,
)

logger = logging.getLogger(__name__)

MAX_RESULTS = 20
AI_FIT_TOP = 8
DETAILS_PARALLEL = 8


@dataclass(slots=True)
class FoundJob:
    listing_id: int
    score: int
    category: str
    is_new: bool


@dataclass(slots=True)
class SearchOutcome:
    jobs: list[FoundJob] = field(default_factory=list)
    total_found: int = 0
    sources_ok: list[str] = field(default_factory=list)
    sources_failed: list[str] = field(default_factory=list)


async def _collect(
    client: httpx.AsyncClient, sources: list[JobSourceAdapter], query: JobQuery, timeout: float, home: list[str]
) -> tuple[list[tuple[JobSourceAdapter, RawJob]], list[str], list[str]]:
    terms = to_terms(query, home)

    async def run(src: JobSourceAdapter) -> list[RawJob]:
        return await asyncio.wait_for(src.search(client, terms), timeout)

    results = await asyncio.gather(*(run(s) for s in sources), return_exceptions=True)
    found: list[tuple[JobSourceAdapter, RawJob]] = []
    ok, failed = [], []
    for src, res in zip(sources, results, strict=True):
        if isinstance(res, BaseException):
            logger.info("job source %s failed: %r", src.code, res)
            failed.append(src.code)
            continue
        ok.append(src.code)
        found += [(src, job) for job in res if job.url and job.title]
    return found, ok, failed


def _dedupe(found: list[tuple[JobSourceAdapter, RawJob]]) -> list[tuple[JobSourceAdapter, RawJob]]:
    """One card per job: the preferred source wins (Austrian portals first), then the longer description."""
    best: dict[str, tuple[JobSourceAdapter, RawJob]] = {}
    for src, job in found:
        current = best.get(job.fingerprint)
        if current is None:
            best[job.fingerprint] = (src, job)
            continue
        mine, theirs = SOURCE_PRIORITY.get(src.code, 0), SOURCE_PRIORITY.get(current[0].code, 0)
        if mine > theirs or (mine == theirs and len(job.description) > len(current[1].description)):
            best[job.fingerprint] = (src, job)
    return list(best.values())


async def _details(client: httpx.AsyncClient, items: list[tuple[JobSourceAdapter, Scored]]) -> None:
    semaphore = asyncio.Semaphore(DETAILS_PARALLEL)

    async def one(src: JobSourceAdapter, item: Scored) -> None:
        if not item.job.needs_details:
            return
        async with semaphore:
            try:
                item.job = await asyncio.wait_for(src.details(client, item.job), 15)
            except Exception as exc:  # noqa: BLE001 — a missing description must not break the search
                logger.info("details failed for %s/%s: %r", item.job.source, item.job.external_id, exc)

    await asyncio.gather(*(one(src, item) for src, item in items))


async def _ai_fit(items: list[Scored], facts: ParsedCV, ui_language: str) -> None:
    if not items:
        return
    jobs = [{"n": i, "title": s.job.title, "company": s.job.company, "location": s.job.location,
             "text": s.job.description[:1800]} for i, s in enumerate(items)]
    try:
        batch = await get_llm().generate_json(
            task="job_match",
            system=load_prompt("job_match"),
            user="Rate the fit for each job.\n"
            + untrusted("candidate_facts", facts_payload(facts))
            + "\n" + untrusted("jobs", jobs)
            + "\n" + untrusted("request", {"interface_language": ui_language}),
            schema=JobFitBatch,
            context={"facts": facts, "jobs": jobs, "ui_language": ui_language,
                     "matched": [s.matched_skills for s in items]},
            temperature=0.1,
        )
    except LLMError:
        logger.warning("job match agent unavailable; deterministic scores only")
        return
    cv = facts_text(facts)
    for fit in batch.items:
        if 0 <= fit.n < len(items):
            item = items[fit.n]
            sources = cv + "\n" + (item.job.title + "\n" + item.job.description).lower()
            reasons = [r for r in fit.reasons if is_grounded(r, sources)]
            missing = [m for m in fit.missing if is_grounded(m, sources)]
            apply_ai_fit(item, fit.fit, reasons, missing)


def _decimal(value: float | None) -> Decimal | None:
    try:
        return Decimal(str(round(value, 2))) if value else None
    except (InvalidOperation, ValueError):
        return None


async def _save(session: AsyncSession, user: User, items: list[Scored]) -> list[FoundJob]:
    out: list[FoundJob] = []
    for item in items:
        job = item.job
        content_hash = hashlib.sha256((job.title + job.description).encode()).hexdigest()
        values = dict(  # noqa: C408 — column names read better as keywords
            source=job.source[:64], external_id=job.external_id[:200], fingerprint=job.fingerprint,
            title=job.title[:300], company=(job.company or "—")[:300], location=(job.location or None) and job.location[:300],
            description=job.description, employment_type=(job.employment_type or None) and job.employment_type[:32],
            work_format="remote" if job.remote else None, salary_min=_decimal(job.salary_min),
            salary_max=_decimal(job.salary_max), salary_currency=(job.salary_currency or None) and job.salary_currency[:3].upper(),
            salary_period=(job.salary_period or None) and job.salary_period[:8], published_at=job.published_at,
            original_url=job.url[:1000], application_url=(job.apply_url or None) and job.apply_url[:1000],
            required_skills=item.matched_skills, status="active", content_hash=content_hash,
            verified_at=datetime.now(UTC),
        )
        stmt = insert(JobListing).values(**values).on_conflict_do_update(
            index_elements=["source", "external_id"],
            set_={k: v for k, v in values.items() if k not in ("source", "external_id")},
        ).returning(JobListing.id)
        listing_id = (await session.execute(stmt)).scalar_one()
        existing = await session.scalar(
            select(JobMatch).where(JobMatch.user_id == user.id, JobMatch.job_listing_id == listing_id))
        is_new = existing is None or existing.shown_at is None
        match = existing or JobMatch(user_id=user.id, job_listing_id=listing_id, score=0, category="good")
        match.score, match.category = item.score, item.category
        match.component_scores = dict(item.components)
        match.reasons, match.missing_requirements = item.reasons, item.missing
        match.evidence = [{"matched_skills": item.matched_skills}]
        match.listing_content_hash = content_hash
        if existing is None:
            session.add(match)
        out.append(FoundJob(listing_id=listing_id, score=item.score, category=item.category, is_new=is_new))
    await session.flush()
    return out


def _priority(source: str) -> int:
    code = "company_boards" if ":" in source else source
    return SOURCE_PRIORITY.get(code, 0)


def _rank(item: Scored) -> tuple[int, datetime]:
    # The preferred (Austrian) portals get a small boost in the order, not in the shown match %.
    return item.score + 3 * _priority(item.job.source), item.job.published_at or datetime.min.replace(tzinfo=UTC)


async def search_jobs(
    session: AsyncSession, user: User, facts: ParsedCV | None, query: JobQuery, *, ui_language: str,
    sources: list[JobSourceAdapter] | None = None, client: httpx.AsyncClient | None = None,
    home: list[str] | None = None, filters: JobFilters | None = None,
) -> SearchOutcome:
    settings = get_settings()
    sources = sources if sources is not None else get_job_sources()
    filters = filters or JobFilters()
    own_client = client is None
    client = client or httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": USER_AGENT})
    try:
        found, ok, failed = await _collect(client, sources, query, settings.job_search_timeout, home or [])
        unique = [(src, job) for src, job in _dedupe(found) if passes(job, filters)]
        skills = candidate_skills(facts, query)
        scored = sorted(((src, score_job(job, query, skills, home=home)) for src, job in unique),
                        key=lambda p: _rank(p[1]), reverse=True)[:MAX_RESULTS]
        await _details(client, scored)
        # Rescore with full descriptions; the work-format filter needs them too ("hybrid", "Homeoffice").
        top = [score_job(item.job, query, skills, home=home) for _, item in scored if passes(item.job, filters)]
    finally:
        if own_client:
            await client.aclose()
    top.sort(key=_rank, reverse=True)
    if facts is not None:
        await _ai_fit(top[:AI_FIT_TOP], facts, ui_language)
        top.sort(key=_rank, reverse=True)
    jobs = await _save(session, user, top)
    await audit(session, "jobs.search", user_id=user.id, entity_type="job_search", entity_id=None,
                found=len(unique), shown=len(jobs), sources_failed=failed)
    return SearchOutcome(jobs=jobs, total_found=len(unique), sources_ok=ok, sources_failed=failed)
