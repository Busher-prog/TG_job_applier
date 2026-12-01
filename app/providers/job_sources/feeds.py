"""Open job feeds with public APIs: Arbeitnow, Remotive, Himalayas, Jobicy, RemoteOK."""

from __future__ import annotations

import re
from typing import Any

import httpx

from app.providers.job_sources.base import (
    RawJob,
    SearchTerms,
    clean_html,
    location_matches,
    parse_date,
    title_matches,
)


def _phrases(terms: SearchTerms, limit: int = 3) -> list[str]:
    """Search phrases for APIs with server-side search: Latin-script titles only (boards are in en/de)."""
    latin = [t for t in terms.titles if re.fullmatch(r"[a-z0-9äöüß .+#&/-]+", t)]
    return latin[:limit] or [""]


async def _per_phrase(terms: SearchTerms, fetch) -> list[RawJob]:  # type: ignore[no-untyped-def]
    """Run one request per phrase; a failing phrase (rate limit, timeout) does not lose the others."""
    jobs: dict[str, RawJob] = {}
    errors: list[Exception] = []
    for phrase in _phrases(terms):
        try:
            for job in await fetch(phrase):
                jobs[job.external_id] = job
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            errors.append(exc)
    if errors and not jobs and len(errors) == len(_phrases(terms)):
        raise errors[0]
    return list(jobs.values())


def _keep(jobs: list[RawJob], terms: SearchTerms) -> list[RawJob]:
    return [j for j in jobs if j.title and title_matches(j.title, terms) and location_matches(j, terms)]


def _num(value: Any) -> float | None:
    try:
        return float(value) if value not in (None, "", 0) else None
    except (TypeError, ValueError):
        return None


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


class Remotive(_Feed):
    code = "remotive"
    name = "Remotive"

    async def search(self, client: httpx.AsyncClient, terms: SearchTerms) -> list[RawJob]:
        async def fetch(phrase: str) -> list[RawJob]:
            r = await client.get("https://remotive.com/api/remote-jobs", params={"search": phrase, "limit": 100})
            r.raise_for_status()
            return [RawJob(
                    source=self.code, external_id=str(d["id"]), title=d.get("title") or "",
                    company=d.get("company_name") or "", url=d.get("url") or "",
                    location=d.get("candidate_required_location"), description=clean_html(d.get("description")),
                    remote=True, employment_type=d.get("job_type"), published_at=parse_date(d.get("publication_date")),
                    tags=list(d.get("tags") or []),
                ) for d in r.json().get("jobs", [])]

        return _keep(await _per_phrase(terms, fetch), terms)


class Himalayas(_Feed):
    code = "himalayas"
    name = "Himalayas"

    async def search(self, client: httpx.AsyncClient, terms: SearchTerms) -> list[RawJob]:
        def job(d: dict[str, Any]) -> RawJob:
            guid = str(d.get("guid") or d.get("applicationLink"))
            restrictions = d.get("locationRestrictions") or []
            return RawJob(
                    source=self.code, external_id=guid[-200:], title=d.get("title") or "",
                    company=d.get("companyName") or "", url=d.get("applicationLink") or guid,
                    location="Remote" + (f" ({', '.join(map(str, restrictions[:4]))})" if restrictions else ""),
                    description=clean_html(d.get("description") or d.get("excerpt")), remote=True,
                    employment_type=d.get("employmentType"), salary_min=_num(d.get("minSalary")),
                    salary_max=_num(d.get("maxSalary")), salary_currency=d.get("currency"),
                    salary_period=d.get("salaryPeriod"), published_at=parse_date(d.get("pubDate")),
                    tags=list(d.get("categories") or []),
                )

        async def fetch(phrase: str) -> list[RawJob]:
            r = await client.get("https://himalayas.app/jobs/api/search", params={"q": phrase, "limit": 50})
            r.raise_for_status()
            return [job(d) for d in r.json().get("jobs", [])]

        return _keep(await _per_phrase(terms, fetch), terms)


class Jobicy(_Feed):
    code = "jobicy"
    name = "Jobicy"

    async def search(self, client: httpx.AsyncClient, terms: SearchTerms) -> list[RawJob]:
        async def fetch(phrase: str) -> list[RawJob]:
            params: dict[str, Any] = {"count": 50}
            if phrase:
                params["tag"] = phrase
            r = await client.get("https://jobicy.com/api/v2/remote-jobs", params=params)
            r.raise_for_status()
            return [RawJob(
                    source=self.code, external_id=str(d["id"]), title=clean_html(d.get("jobTitle")),
                    company=d.get("companyName") or "", url=d.get("url") or "",
                    location="Remote" + (f" ({d['jobGeo']})" if d.get("jobGeo") else ""),
                    description=clean_html(d.get("jobDescription") or d.get("jobExcerpt")), remote=True,
                    employment_type=", ".join(d.get("jobType") or []) or None,
                    salary_min=_num(d.get("annualSalaryMin")), salary_max=_num(d.get("annualSalaryMax")),
                    salary_currency=d.get("salaryCurrency"), published_at=parse_date(d.get("pubDate")),
                    tags=list(d.get("jobIndustry") or []),
                ) for d in r.json().get("jobs", []) or []]

        return _keep(await _per_phrase(terms, fetch), terms)


class RemoteOK(_Feed):
    code = "remoteok"
    name = "RemoteOK"

    async def search(self, client: httpx.AsyncClient, terms: SearchTerms) -> list[RawJob]:
        r = await client.get("https://remoteok.com/api")
        r.raise_for_status()
        jobs = []
        for d in r.json():
            if not isinstance(d, dict) or "id" not in d or not d.get("position"):
                continue  # the first element is a legal notice
            jobs.append(RawJob(
                source=self.code, external_id=str(d["id"]), title=d.get("position") or "",
                company=d.get("company") or "", url=d.get("url") or "", apply_url=d.get("apply_url"),
                location=d.get("location") or "Remote", description=clean_html(d.get("description")),
                remote=True,
                salary_min=_num(d.get("salary_min")), salary_max=_num(d.get("salary_max")),
                salary_currency="USD" if d.get("salary_min") else None, salary_period="year" if d.get("salary_min") else None,
                published_at=parse_date(d.get("date")), tags=list(d.get("tags") or []),
            ))
        return _keep(jobs, terms)
