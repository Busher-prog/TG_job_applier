"""Deterministic job source for MOCK_MODE and tests (no network)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx

from app.providers.job_sources.base import (
    RawJob,
    SearchTerms,
    location_matches,
    title_matches,
)

_NOW = datetime.now(UTC)
MOCK_JOBS: tuple[RawJob, ...] = (
    RawJob(source="mock", external_id="1", title="Content Creator (m/w/d)", company="Sunny Apps GmbH",
           url="https://jobs.example.com/1", location="Berlin, Germany", remote=False,
           description="Produce short-form videos for Instagram and TikTok. Requirements: CapCut, Premiere Pro, "
                       "storytelling, English C1.", published_at=_NOW - timedelta(days=2)),
    RawJob(source="mock", external_id="2", title="Social Media Content Creator", company="Remote Media Co",
           url="https://jobs.example.com/2", location="Remote (Europe)", remote=True,
           description="Create content for our social channels. CapCut and Canva required.",
           published_at=_NOW - timedelta(days=10)),
    RawJob(source="mock", external_id="3", title="Senior Backend Engineer", company="Stripe",
           url="https://jobs.example.com/3", location="Dublin", remote=False,
           description="Go, Kubernetes, distributed systems.", published_at=_NOW - timedelta(days=1)),
    RawJob(source="mock", external_id="4", title="Video Editor", company="Clip Studio",
           url="https://jobs.example.com/4", location="Munich, Germany", remote=False,
           description="Edit videos in Premiere Pro.", published_at=_NOW - timedelta(days=40)),
)


class MockJobSource:
    code = "mock"
    name = "Mock"

    async def search(self, client: httpx.AsyncClient, terms: SearchTerms) -> list[RawJob]:
        return [RawJob(**{f: getattr(j, f) for f in j.__slots__})  # type: ignore[attr-defined]
                for j in MOCK_JOBS if title_matches(j.title, terms) and location_matches(j, terms)]

    async def details(self, client: httpx.AsyncClient, job: RawJob) -> RawJob:
        return job
