"""The user's search settings (SearchPreference) as hard filters on found jobs."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models.jobs import SearchPreference
from app.providers.job_sources.base import RawJob, looks_remote

WORK_FORMATS: tuple[str, ...] = ("onsite", "hybrid", "remote")
EMPLOYMENT_TYPES: tuple[str, ...] = ("full_time", "part_time", "internship", "freelance")
SALARY_PERIODS: tuple[str, ...] = ("month", "year")

# Austria: salaries are quoted per month and paid 14 times a year.
PAYMENTS_PER_YEAR = 14
HOURS_PER_YEAR = 1720

_EMPLOYMENT_RE: dict[str, re.Pattern[str]] = {
    "full_time": re.compile(r"vollzeit|full[- ]?time", re.I),
    "part_time": re.compile(r"teilzeit|part[- ]?time|geringfügig", re.I),
    "internship": re.compile(r"praktikum|intern|trainee|lehre|werkstudent", re.I),
    "freelance": re.compile(r"freelance|freiberuf|werkvertrag|contract|selbstständig", re.I),
}
_HYBRID_RE = re.compile(r"hybrid|teilweise home|home ?office.{0,20}(tage|days)", re.I)


@dataclass(slots=True)
class JobFilters:
    work_formats: list[str] = field(default_factory=list)     # empty = any
    employment_types: list[str] = field(default_factory=list)
    salary_min_year: float | None = None                    # EUR per year
    exclusions: list[str] = field(default_factory=list)       # lowercase words

    @property
    def remote_only(self) -> bool:
        return self.work_formats == ["remote"]

    @property
    def active(self) -> bool:
        return bool(self.work_formats or self.employment_types or self.salary_min_year or self.exclusions)


def yearly(amount: float, period: str | None) -> float:
    if period == "month":
        return amount * PAYMENTS_PER_YEAR
    if period == "hour":
        return amount * HOURS_PER_YEAR
    return amount


def filters_from(pref: SearchPreference | None) -> JobFilters:
    if pref is None:
        return JobFilters()
    salary = None
    if pref.salary_min:
        salary = yearly(float(pref.salary_min), pref.salary_period or "month")
    return JobFilters(
        work_formats=[f for f in pref.work_formats if f in WORK_FORMATS],
        employment_types=[t for t in pref.employment_types if t in EMPLOYMENT_TYPES],
        salary_min_year=salary,
        exclusions=[w.lower() for w in pref.exclusions if w.strip()],
    )


def passes(job: RawJob, f: JobFilters) -> bool:
    """Unknown values (no salary, no employment type) never exclude a job — only known conflicts do."""
    title = f"{job.title} {job.company}".lower()
    if any(re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", title) for w in f.exclusions):
        return False
    if f.employment_types and job.employment_type:
        if not any(_EMPLOYMENT_RE[t].search(job.employment_type) for t in f.employment_types):
            return False
    if f.salary_min_year and (job.salary_max or job.salary_min):
        top = yearly(float(job.salary_max or job.salary_min or 0), job.salary_period)
        if top < f.salary_min_year:
            return False
    if f.work_formats and set(f.work_formats) != set(WORK_FORMATS):
        remote = job.remote if job.remote is not None else looks_remote(job.location, job.title)
        hybrid = bool(_HYBRID_RE.search(job.description[:3000] + " " + (job.employment_type or "")))
        kind = "remote" if remote and not hybrid else "hybrid" if hybrid else "onsite"
        if kind not in f.work_formats and not (kind == "hybrid" and "onsite" in f.work_formats):
            return False
    return True


async def get_preference(session: AsyncSession, user_id: int, *, create: bool = False) -> SearchPreference | None:
    pref = await session.scalar(select(SearchPreference).where(SearchPreference.user_id == user_id))
    if pref is None and create:
        pref = SearchPreference(user_id=user_id, target_roles=[], suggested_roles=[], cities=[], countries=[],
                                work_formats=[], employment_types=[], exclusions=[], preferred_industries=[],
                                has_work_permit={}, sources=[])
        session.add(pref)
        await session.flush()
    return pref


def parse_salary_input(text: str) -> tuple[Decimal, str] | None:
    """'3000', '3 000 €/Monat', '45000 jährlich', '45k' → (amount, period)."""
    low = text.lower().replace(" ", "").replace(" ", "")
    m = re.search(r"(\d+(?:[.,]\d+)?)(k)?", low)
    if not m:
        return None
    raw = m.group(1)
    raw = raw.replace(".", "").replace(",", "") if re.fullmatch(r"\d{1,3}[.,]\d{3}", raw) else raw.replace(",", ".")
    amount = float(raw) * (1000 if m.group(2) else 1)
    if amount <= 0 or amount > 10_000_000:
        return None
    yearly_words = re.search(r"jahr|jähr|year|annual|год|рік|річн", low)
    period = "year" if yearly_words or amount >= 15000 else "month"
    return Decimal(str(round(amount, 2))), period
