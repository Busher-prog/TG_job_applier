"""Job sources (parsed from recorded API shapes), filters, query building and scoring."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.providers.job_sources.ats import Board, CompanyBoards, clear_cache
from app.providers.job_sources.base import (
    RawJob,
    SearchTerms,
    location_matches,
    title_matches,
)
from app.providers.job_sources.feeds import Arbeitnow, Himalayas, Remotive
from app.schemas.cv import CandidateContact, ExperienceItem, ParsedCV, SkillsBlock
from app.schemas.jobs import JobQuery
from app.services.jobs.query import heuristic_query
from app.services.matching.scorer import apply_ai_fit, candidate_skills, score_job

FACTS = ParsedCV(
    candidate=CandidateContact(full_name="Anna Berger"),
    experience=[ExperienceItem(company="Bright Media GmbH", job_title="Senior Content Creator")],
    skills=SkillsBlock(software=["CapCut", "Premiere Pro"], hard=["Storytelling"]),
)


def _client(routes: dict[str, object]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        for prefix, payload in routes.items():
            if str(request.url).startswith(prefix):
                if isinstance(payload, int):
                    return httpx.Response(payload)
                return httpx.Response(200, content=json.dumps(payload))
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# --- filters ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("title,expected", [
    ("Lead Product Designer", True),
    ("Product Designerin (m/w/d)", True),
    ("Senior Production Designer", False),
    ("Backend Engineer", False),
])
def test_title_matches(title: str, expected: bool) -> None:
    assert title_matches(title, SearchTerms(titles=["product designer"])) is expected


@pytest.mark.parametrize("location,remote,expected", [
    ("Berlin, Germany", False, True),
    ("London", False, False),
    ("Remote", True, True),
    ("Remote (Europe)", True, True),
    ("Remote (United States)", True, False),
])
def test_location_filter_for_berlin(location: str, remote: bool, expected: bool) -> None:
    job = RawJob(source="x", external_id="1", title="t", company="c", url="u", location=location, remote=remote)
    assert location_matches(job, SearchTerms(titles=[], locations=["berlin", "germany"])) is expected


def test_remote_only() -> None:
    terms = SearchTerms(titles=[], remote_only=True)
    assert not location_matches(RawJob(source="x", external_id="1", title="t", company="c", url="u",
                                       location="Berlin", remote=False), terms)


# --- query --------------------------------------------------------------------------------------------

def test_heuristic_query_from_request() -> None:
    q = heuristic_query("найди мне работу дизайнером в Берлине", FACTS)
    assert "berlin" in q.locations and not q.remote_only
    assert q.titles and all(t.isascii() for t in q.titles)


def test_heuristic_query_remote_and_cv_fallback() -> None:
    q = heuristic_query("найди работу удалённо", FACTS)
    assert q.remote_only
    assert q.titles == ["content creator"]  # seniority stripped, taken from the CV


# --- sources ------------------------------------------------------------------------------------------

async def test_greenhouse_board_with_details() -> None:
    clear_cache()
    routes = {
        "https://boards-api.greenhouse.io/v1/boards/acme/jobs/7": {"content": "&lt;p&gt;Use CapCut daily&lt;/p&gt;"},
        "https://boards-api.greenhouse.io/v1/boards/acme/jobs": {"jobs": [
            {"id": 7, "title": "Content Creator", "location": {"name": "Berlin, Germany"},
             "absolute_url": "https://acme.com/jobs/7", "company_name": "Acme", "first_published": "2026-11-20T10:00:00Z"},
            {"id": 8, "title": "Backend Engineer", "location": {"name": "Berlin"}, "absolute_url": "https://acme.com/8"},
        ]},
    }
    source = CompanyBoards([Board("greenhouse", "acme", "Acme")])
    async with _client(routes) as client:
        jobs = await source.search(client, SearchTerms(titles=["content creator"], locations=["berlin"]))
        assert [j.title for j in jobs] == ["Content Creator"]
        job = await source.details(client, jobs[0])
    assert job.description == "Use CapCut daily" and job.company == "Acme"
    assert job.published_at == datetime(2026, 11, 20, 10, tzinfo=UTC)


async def test_failing_board_does_not_break_search() -> None:
    clear_cache()
    routes = {"https://api.lever.co/v0/postings/ok": [
        {"id": "a1", "text": "Video Editor", "hostedUrl": "https://jobs.lever.co/ok/a1", "workplaceType": "remote",
         "categories": {"location": "Remote"}, "descriptionPlain": "Premiere Pro", "createdAt": 1764000000000}],
        "https://api.lever.co/v0/postings/broken": 500}
    source = CompanyBoards([Board("lever", "ok", "OK Inc"), Board("lever", "broken", "Broken")])
    async with _client(routes) as client:
        jobs = await source.search(client, SearchTerms(titles=["video editor"]))
    assert [(j.company, j.remote) for j in jobs] == [("OK Inc", True)]


async def test_feeds_parse_and_filter() -> None:
    clear_cache()
    routes = {
        "https://www.arbeitnow.com/api/job-board-api": {"data": [
            {"slug": "cc-1", "company_name": "Magyc", "title": "Social Media Manager und Content Creator",
             "description": "<p>TikTok</p>", "remote": False, "url": "https://arbeitnow.com/cc-1",
             "location": "Berlin", "created_at": 1764000000}]},
        "https://remotive.com/api/remote-jobs": {"jobs": [
            {"id": 1, "url": "https://remotive.com/1", "title": "Content Creator", "company_name": "R",
             "candidate_required_location": "USA only", "description": "x"}]},
        "https://himalayas.app/jobs/api/search": 429,
    }
    terms = SearchTerms(titles=["content creator"], locations=["berlin"])
    async with _client(routes) as client:
        assert [j.company for j in await Arbeitnow().search(client, terms)] == ["Magyc"]
        assert await Remotive().search(client, terms) == []  # US-only remote job is not shown for Berlin
        with pytest.raises(httpx.HTTPStatusError):
            await Himalayas().search(client, terms)


# --- scoring ------------------------------------------------------------------------------------------

def test_scoring_prefers_matching_skills_location_and_fresh_jobs() -> None:
    query = JobQuery(titles=["content creator"], locations=["berlin"])
    skills = candidate_skills(FACTS, query)
    now = datetime.now(UTC)
    good = RawJob(source="x", external_id="1", title="Content Creator", company="A", url="u", location="Berlin",
                  description="CapCut, Premiere Pro, storytelling", published_at=now - timedelta(days=1))
    weak = RawJob(source="x", external_id="2", title="Content Creator", company="B", url="u", location="Munich",
                  description="Photoshop", published_at=now - timedelta(days=60))
    a, b = score_job(good, query, skills), score_job(weak, query, skills)
    assert a.score > b.score and a.category == "high"
    assert set(a.matched_skills) == {"CapCut", "Premiere Pro", "Storytelling"}
    apply_ai_fit(b, "low", ["r1", "r2", "r3", "r4"], [])
    assert b.category == "conditional" and len(b.reasons) == 3
