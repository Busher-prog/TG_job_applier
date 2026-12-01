"""Open job feed with a public API: Arbeitnow (Germany / Austria / EU)."""

from __future__ import annotations

import httpx

from app.providers.job_sources.base import (
    RawJob,
    SearchTerms,
    clean_html,
    location_matches,
    parse_date,
    title_matches,
)


def _keep(jobs: list[RawJob], terms: SearchTerms) -> list[RawJob]:
    return [j for j in jobs if j.title and title_matches(j.title, terms) and location_matches(j, terms)]


class _Feed:
    code = ""
    name = ""

    async def details(self, client: httpx.AsyncClient, job: RawJob) -> RawJob:
        return job


class Arbeitnow(_Feed):
    """Jobs in Germany / Europe (many ATS feeds aggregated). No server-side search: 3 pages, filtered locally."""

    code = "arbeitnow"
    name = "Arbeitnow"
    pages = 3

    async def search(self, client: httpx.AsyncClient, terms: SearchTerms) -> list[RawJob]:
        from app.providers.job_sources.ats import (
            _cached,  # the feed updates hourly — reuse one download
        )

        return _keep(await _cached("arbeitnow", lambda: self._load(client)), terms)

    async def _load(self, client: httpx.AsyncClient) -> list[RawJob]:
        jobs: dict[str, RawJob] = {}
        for page in range(1, self.pages + 1):
            r = await client.get("https://www.arbeitnow.com/api/job-board-api", params={"page": page})
            r.raise_for_status()
            payload = r.json()
            for d in payload.get("data", []):
                jobs[str(d.get("slug"))] = RawJob(
                    source=self.code, external_id=str(d.get("slug")), title=d.get("title") or "",
                    company=d.get("company_name") or "", url=d.get("url") or "",
                    location=d.get("location"), description=clean_html(d.get("description")),
                    remote=bool(d.get("remote")), employment_type=", ".join(d.get("job_types") or []) or None,
                    published_at=parse_date(d.get("created_at")), tags=list(d.get("tags") or []),
                )
            if not (payload.get("links") or {}).get("next"):
                break
        return list(jobs.values())
