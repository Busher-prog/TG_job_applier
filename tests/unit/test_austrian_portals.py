"""karriere.at / jobs.at parsing (markup recorded from the live sites), settings filters, salary input."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from app.providers.job_sources.austria import JobsAt, KarriereAt, parse_relative_date, parse_salary
from app.providers.job_sources.base import RawJob, SearchTerms
from app.services.jobs.filters import JobFilters, parse_salary_input, passes

KARRIERE_LIST = """<html><body><ol>
<li><div class="m-jobsListItem m-jobsListItem--active m-jobsListItem--isSplitView"><div class="m-jobsListItem__dataContainer">
<h2 class="m-jobsListItem__title"><a class="m-jobsListItem__titleLink" href="https://www.karriere.at/jobs/10040576" target="_blank">Content Creator (m/w/d)</a></h2>
<div class="m-jobsListItem__company"><a class="m-jobsListItem__companyName m-jobsListItem__companyName--link" href="https://www.karriere.at/f/ooev">Oberösterreichische Versicherung AG</a></div>
<div class="m-jobsListItem__content"><span class="m-jobsListItem__date">vor 2 Tagen veröffentlicht</span>
<div class="m-jobsListItem__pills"><span class="m-jobsListItem__locations m-jobsListItem__pill"><a class="m-jobsListItem__location" data-location="linz" href="https://www.karriere.at/jobs/linz">Linz<span class="m-jobsListItem__location--lastComma">, </span></a></span>
<span class="m-jobsListItem__pill">Vollzeit</span><span class="m-jobsListItem__pill">ab 3.353,17 € monatlich</span></div>
<p id="job-summary-text-v-1" class="m-jobListSummary__text--preview m-jobListSummary__text">Content für Social Media &amp; Kampagnen.</p></div></div></div></li>
<li><div class="m-jobsListItem m-jobsListItem--active"><h2><a class="m-jobsListItem__titleLink" href="https://www.karriere.at/jobs/2" target="_blank">Buchhalter (m/w/d)</a></h2></div></li>
</ol></body></html>"""

JOBS_AT_LIST = """<ol class="c-search-listing">
<li data-job="7912836" id="7912836" class="c-search-listing-item"><img alt="Logo Smarter Ecommerce GmbH" src="x">
<h2 class="c-job-title"><a class="j-c-link" href="/" data-c-title="AI Content Creator &amp; Campaign Manager (m/w/d)">AI Content Creator</a></h2>
<span class="j-u-margin-left-xs" data-job-company>Smarter Ecommerce GmbH</span>
<ul data-job-location class="j-u-margin-none"><li class="j-u-display-inline"><a class="js-locationLink j-c-link" href="https://www.jobs.at/j/-/linz">Linz</a>,&nbsp;</li>
<li class="j-u-display-inline"><a class="js-locationLink j-c-link" href="https://www.jobs.at/j/-/wien">Wien</a></li></ul>
<span class="j-c-pill-text">Vollzeit</span><span class="j-c-pill-text">ab 3.954€ pro Monat</span>
<div data-job-date="1793500000" class="j-c-job-date"></div></li>
</ol>"""


def _client(pages: dict[str, str]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        for prefix, body in pages.items():
            if str(request.url).startswith(prefix):
                return httpx.Response(200, text=body)
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_karriere_at_parsing_and_details() -> None:
    detail = ('<script type="application/ld+json">{"@type": "JobPosting", "title": "Content Creator", '
              '"description": "<p>Reels, TikTok, Adobe Premiere</p>"}</script>')
    pages = {"https://www.karriere.at/jobs/10040576": detail,
             "https://www.karriere.at/jobs/content-creator/linz": KARRIERE_LIST}
    async with _client(pages) as client:
        jobs = await KarriereAt().search(client, SearchTerms(titles=["content creator"], locations=["linz"]))
        assert len(jobs) == 1
        job = jobs[0]
        assert (job.title, job.company, job.location) == (
            "Content Creator (m/w/d)", "Oberösterreichische Versicherung AG", "Linz")
        assert job.employment_type == "Vollzeit" and job.salary_min == 3353.17 and job.salary_period == "month"
        assert job.description.startswith("Content für Social Media & Kampagnen")
        job = await KarriereAt().details(client, job)
    assert "Adobe Premiere" in job.description


async def test_jobs_at_parsing() -> None:
    async with _client({"https://www.jobs.at/j/content%20creator/wien": JOBS_AT_LIST}) as client:
        jobs = await JobsAt().search(client, SearchTerms(titles=["content creator"], locations=["wien"]))
    assert len(jobs) == 1
    job = jobs[0]
    assert job.title == "AI Content Creator & Campaign Manager (m/w/d)"
    assert job.company == "Smarter Ecommerce GmbH" and job.location == "Linz, Wien"
    assert job.url == "https://www.jobs.at/i/7912836" and job.salary_min == 3954.0
    assert job.published_at == datetime.fromtimestamp(1793500000, tz=UTC)


async def test_portals_skip_searches_outside_austria() -> None:
    async with _client({}) as client:
        assert await KarriereAt().search(client, SearchTerms(titles=["x"], locations=["berlin"])) == []


def test_salary_and_date_parsing() -> None:
    assert parse_salary("ab 38.640 € jährlich") == (38640.0, None, "year")
    assert parse_salary("3.500 - 4.000 € monatlich") == (3500.0, 4000.0, "month")
    assert parse_salary("Vollzeit") == (None, None, None)
    now = datetime(2026, 12, 1, tzinfo=UTC)
    assert parse_relative_date("vor 7 Tagen veröffentlicht", now) == now - timedelta(days=7)
    assert parse_relative_date("heute", now) == now


@pytest.mark.parametrize("text,expected", [
    ("2800", (Decimal("2800"), "month")), ("3 000 €/Monat", (Decimal("3000"), "month")),
    ("40000 в год", (Decimal("40000"), "year")), ("45k", (Decimal("45000"), "year")), ("abc", None),
])
def test_salary_input(text: str, expected: object) -> None:
    assert parse_salary_input(text) == expected


def _job(**kw: object) -> RawJob:
    base = {"source": "karriere_at", "external_id": "1", "title": "Content Creator", "company": "A", "url": "u"}
    return RawJob(**{**base, **kw})  # type: ignore[arg-type]


def test_settings_filters() -> None:
    f = JobFilters(employment_types=["full_time"], salary_min_year=40000, exclusions=["praktikum"],
                   work_formats=["onsite", "hybrid"])
    assert passes(_job(employment_type="Vollzeit", salary_min=3000, salary_period="month"), f)  # 42 000 / year
    assert not passes(_job(employment_type="Teilzeit"), f)
    assert not passes(_job(salary_min=2500, salary_period="month"), f)                          # 35 000 / year
    assert not passes(_job(title="Praktikum Content Creator"), f)
    assert not passes(_job(location="Remote", remote=True), f)
    assert passes(_job(), f)  # unknown salary / type never hides a job
