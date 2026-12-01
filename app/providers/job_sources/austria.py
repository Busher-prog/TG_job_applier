"""Austrian job portals: karriere.at and jobs.at (public search pages; robots.txt allows crawling).

Search result pages are parsed for title / company / location / pills; full descriptions are read from the
job page (schema.org JobPosting on karriere.at, the description block on jobs.at) only for the top results.
"""

from __future__ import annotations

import html
import re
import unicodedata
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import httpx

from app.providers.job_sources.base import (
    RawJob,
    SearchTerms,
    clean_html,
    location_matches,
    title_matches,
)
from app.services.cover_letters.vacancy import html_to_text

BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
MAX_TITLES = 3

# Austrian cities / states as the portals spell them in URLs.
AT_PLACES: dict[str, str] = {
    "wien": "wien", "vienna": "wien", "graz": "graz", "linz": "linz", "salzburg": "salzburg",
    "innsbruck": "innsbruck", "klagenfurt": "klagenfurt", "villach": "villach", "wels": "wels",
    "st. pölten": "st-poelten", "st. poelten": "st-poelten", "sankt pölten": "st-poelten", "dornbirn": "dornbirn",
    "bregenz": "bregenz", "steyr": "steyr", "leoben": "leoben", "krems": "krems",
    "niederösterreich": "niederoesterreich", "oberösterreich": "oberoesterreich", "steiermark": "steiermark",
    "tirol": "tirol", "kärnten": "kaernten", "vorarlberg": "vorarlberg", "burgenland": "burgenland",
}


def slug(text: str) -> str:
    text = text.lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def austrian_place(terms: SearchTerms) -> str | None:
    """First requested Austrian city / state (URL slug), None = the whole of Austria."""
    for place in terms.locations:
        if place in AT_PLACES:
            return AT_PLACES[place]
    return None


def wants_austria(terms: SearchTerms) -> bool:
    places = set(terms.locations) | set(terms.home)
    return not terms.locations or bool(places & ({"austria", "österreich", "oesterreich"} | set(AT_PLACES)))


def _num(value: str) -> float | None:
    value = value.strip().replace(".", "").replace(" ", "").replace(",", ".")
    try:
        return float(value)
    except ValueError:
        return None


def parse_salary(text: str) -> tuple[float | None, float | None, str | None]:
    """'ab 38.640 € jährlich' / 'ab 1.929,81€ pro Monat' / '3.500 - 4.000 € monatlich' → (min, max, period)."""
    if "€" not in text and "eur" not in text.lower():
        return None, None, None
    nums = [n for n in (_num(x) for x in re.findall(r"\d{1,3}(?:\.\d{3})*(?:,\d{1,2})?", text)) if n]
    if not nums:
        return None, None, None
    low = text.lower()
    period = "month" if ("monat" in low or "monthly" in low) else "hour" if "stunde" in low else "year"
    return nums[0], (nums[1] if len(nums) > 1 else None), period


def parse_relative_date(text: str, now: datetime | None = None) -> datetime | None:
    now = now or datetime.now(UTC)
    low = text.lower()
    if "heute" in low or "stunde" in low or "minute" in low:
        return now
    if "gestern" in low:
        return now - timedelta(days=1)
    m = re.search(r"(\d+)\+?\s*(tag|t\b|woche|monat)", low)
    if not m:
        return None
    n = int(m.group(1))
    unit = m.group(2)
    return now - (timedelta(days=n) if unit in ("tag", "t") else timedelta(weeks=n) if unit == "woche"
                  else timedelta(days=30 * n))


def _text(fragment: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment))).strip()


def _first(pattern: str, chunk: str) -> str | None:
    m = re.search(pattern, chunk, re.S)
    return _text(m.group(1)) if m else None


def _apply_pills(job: RawJob, pills: list[str]) -> None:
    for pill in pills:
        if "€" in pill:
            job.salary_min, job.salary_max, job.salary_period = parse_salary(pill)
            job.salary_currency = "EUR"
        elif re.search(r"zeit|time|lehre|praktikum|freelance|geringfügig", pill, re.I):
            job.employment_type = pill[:32]
        if re.search(r"home ?office|remote", pill, re.I):
            job.remote = True


class _Portal:
    code = ""
    name = ""
    pages = 1

    def _urls(self, terms: SearchTerms) -> list[str]:
        raise NotImplementedError

    def _parse(self, page: str) -> list[RawJob]:
        raise NotImplementedError

    async def search(self, client: httpx.AsyncClient, terms: SearchTerms) -> list[RawJob]:
        if not wants_austria(terms):
            return []
        jobs: dict[str, RawJob] = {}
        errors: list[Exception] = []
        urls = self._urls(terms)
        for url in urls:
            try:
                r = await client.get(url, headers={"User-Agent": BROWSER_UA, "Accept-Language": "de-AT,de;q=0.9"})
                r.raise_for_status()
            except httpx.HTTPError as exc:
                errors.append(exc)
                continue
            for job in self._parse(r.text):
                jobs.setdefault(job.external_id, job)
        if errors and len(errors) == len(urls):
            raise errors[0]
        return [j for j in jobs.values() if title_matches(j.title, terms) and location_matches(j, terms)]


class KarriereAt(_Portal):
    code = "karriere_at"
    name = "karriere.at"

    def _urls(self, terms: SearchTerms) -> list[str]:
        place = austrian_place(terms)
        titles = [t for t in terms.titles if slug(t)][:MAX_TITLES] or [""]
        return [f"https://www.karriere.at/jobs/{slug(t)}" + (f"/{place}" if place else "") for t in titles]

    def _parse(self, page: str) -> list[RawJob]:
        out = []
        for chunk in page.split('class="m-jobsListItem m-jobsListItem')[1:]:
            m = re.search(r'class="m-jobsListItem__titleLink"[^>]*href="(https://www\.karriere\.at/jobs/(\d+))"[^>]*>(.*?)</a>',
                          chunk, re.S)
            if not m:
                continue
            locations = [_text(x) for x in re.findall(r'class="m-jobsListItem__location"[^>]*>(.*?)<span', chunk, re.S)]
            pills = [_text(x) for x in re.findall(r'<span class="m-jobsListItem__pill">(.*?)</span>', chunk, re.S)]
            job = RawJob(
                source=self.code, external_id=m.group(2), title=_text(m.group(3)),
                company=_first(r'class="m-jobsListItem__companyName[^"]*"[^>]*>(.*?)</', chunk) or "",
                url=m.group(1), location=", ".join(x.rstrip(", ") for x in locations if x) or None,
                description=_first(r'class="m-jobListSummary__text[^"]*"[^>]*>(.*?)</p>', chunk) or "",
                published_at=parse_relative_date(_first(r'class="m-jobsListItem__date"[^>]*>(.*?)</span>', chunk) or ""),
                needs_details=True,
            )
            _apply_pills(job, pills)
            out.append(job)
        return out

    async def details(self, client: httpx.AsyncClient, job: RawJob) -> RawJob:
        r = await client.get(job.url, headers={"User-Agent": BROWSER_UA})
        r.raise_for_status()
        text = html_to_text(r.text)  # prefers the schema.org JobPosting description
        if len(text) > len(job.description):
            job.description = text[:20000]
        job.needs_details = False
        return job


class JobsAt(_Portal):
    code = "jobs_at"
    name = "jobs.at"

    def _urls(self, terms: SearchTerms) -> list[str]:
        place = austrian_place(terms)
        # Keywords go into the path URL-encoded ("/j/content%20creator/wien"); hyphenated slugs 404.
        titles = [quote(t.strip()) for t in terms.titles if t.strip()][:MAX_TITLES]
        if not titles:
            return [f"https://www.jobs.at/j/-/{place}"] if place else ["https://www.jobs.at/j/"]
        return [f"https://www.jobs.at/j/{t}" + (f"/{place}" if place else "") for t in titles]

    def _parse(self, page: str) -> list[RawJob]:
        out = []
        for chunk in re.split(r"<li\s+data-job=", page)[1:]:
            job_id = _first(r'^"(\d+)"', chunk)
            title = re.search(r'data-c-title="([^"]+)"', chunk)
            if not job_id or not title:
                continue
            locations = [_text(x) for x in re.findall(r'class="js-locationLink[^"]*"[^>]*>(.*?)</a>', chunk, re.S)]
            pills = [_text(x) for x in re.findall(r'class="j-c-pill-text">(.*?)</span>', chunk, re.S)]
            date = re.search(r'data-job-date="(\d+)"', chunk)
            job = RawJob(
                source=self.code, external_id=job_id, title=html.unescape(title.group(1)).strip(),
                company=_first(r"data-job-company[^>]*>(.*?)</span>", chunk) or _first(r'alt="Logo ([^"]+)"', chunk) or "",
                url=f"https://www.jobs.at/i/{job_id}", location=", ".join(locations) or None,
                published_at=datetime.fromtimestamp(int(date.group(1)), tz=UTC) if date else None,
                needs_details=True,
            )
            _apply_pills(job, pills)
            out.append(job)
        return out

    async def details(self, client: httpx.AsyncClient, job: RawJob) -> RawJob:
        r = await client.get(job.url, headers={"User-Agent": BROWSER_UA})
        r.raise_for_status()
        page = r.text
        start = page.find('class="c-job-detail-text"')
        if start > 0:
            end = page.find('class="c-job-detail-meta"', start)
            body = page[page.rfind("<", 0, start): end if end > start else start + 60000]
            job.description = clean_html(body) or job.description
        job.needs_details = False
        return job
