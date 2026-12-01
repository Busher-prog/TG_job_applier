"""Deterministic job ↔ candidate scoring (0–100), optionally refined by the Job Match agent."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

from app.database.models.enums import MatchCategory
from app.providers.job_sources.base import (
    RawJob,
    SearchTerms,
    location_matches,
    title_matches,
)
from app.schemas.cv import ParsedCV
from app.schemas.jobs import JobFit, JobQuery

AI_FIT_SCORE: dict[str, int] = {"high": 92, "good": 72, "low": 35}


@dataclass(slots=True)
class Scored:
    job: RawJob
    score: int
    components: dict[str, int]
    matched_skills: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)   # shown to the user (AI, grounded) — may be empty
    missing: list[str] = field(default_factory=list)
    fit: JobFit | None = None

    @property
    def category(self) -> str:
        if self.score >= 75:
            return MatchCategory.HIGH.value
        if self.score >= 55:
            return MatchCategory.GOOD.value
        return MatchCategory.CONDITIONAL.value


def candidate_skills(facts: ParsedCV | None, query: JobQuery) -> list[str]:
    """Skills the candidate really has (CV). The request's skills count only when there is no CV."""
    skills: list[str] = [] if facts else [*query.skills]
    if facts:
        skills += [*facts.skills.hard, *facts.skills.software, *facts.skills.tools, *facts.skills.technical]
        skills += [lang.language for lang in facts.languages if lang.language]
    out: list[str] = []
    for s in skills:
        s = s.strip()
        if 1 < len(s) <= 40 and s.lower() not in (o.lower() for o in out):
            out.append(s)
    return out[:40]


def _skill_hits(skills: list[str], text: str) -> list[str]:
    low = text.lower()
    return [s for s in skills if re.search(r"(?<![\w])" + re.escape(s.lower()) + r"(?![\w])", low)]


def score_job(
    job: RawJob, query: JobQuery, skills: list[str], *, now: datetime | None = None, home: list[str] | None = None
) -> Scored:
    terms = SearchTerms(titles=query.titles, locations=query.locations, remote_only=query.remote_only,
                        home=home or [])
    primary = SearchTerms(titles=query.titles[:3])
    title = 45 if title_matches(job.title, primary) else 35 if title_matches(job.title, terms) else 10
    hits = _skill_hits(skills, " ".join([job.title, job.description, " ".join(job.tags)]))
    skill = min(30, 6 * len(hits))
    if query.locations and any(p in (job.location or "").lower() for p in query.locations):
        place = 15
    elif location_matches(job, terms) and (job.remote or query.remote_only):
        place = 12
    else:
        place = 8 if not query.locations else 0
    if job.published_at:
        days = ((now or datetime.now(UTC)) - job.published_at).days
        fresh = 10 if days <= 7 else 6 if days <= 30 else 2
    else:
        fresh = 4
    components = {"title": title, "skills": skill, "location": place, "freshness": fresh}
    return Scored(job=job, score=min(100, sum(components.values())), components=components, matched_skills=hits)


def apply_ai_fit(item: Scored, fit: JobFit, reasons: list[str], missing: list[str]) -> Scored:
    item.fit = fit
    item.components["ai"] = AI_FIT_SCORE[fit]
    deterministic = sum(v for k, v in item.components.items() if k != "ai")
    item.score = round(0.5 * deterministic + 0.5 * AI_FIT_SCORE[fit])
    item.reasons, item.missing = reasons[:3], missing[:3]
    return item
