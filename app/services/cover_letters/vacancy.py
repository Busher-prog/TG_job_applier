"""Job posting input: plain text or a public link, then AI parsing into VacancyInfo."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
from html.parser import HTMLParser
from urllib.parse import urlparse

import httpx

from app.prompts import load_prompt, untrusted
from app.providers.llm import LLMError, get_llm
from app.schemas.assistant import VacancyInfo

logger = logging.getLogger(__name__)

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
MAX_PAGE_BYTES = 2_000_000
MAX_VACANCY_CHARS = 15_000
MIN_VACANCY_CHARS = 120


class VacancyFetchError(Exception):
    """The link could not be read (blocked, not public, not HTML, too small)."""


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form", "button"}
    BLOCK = {"p", "div", "li", "br", "h1", "h2", "h3", "h4", "tr", "section", "article", "ul", "ol"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.ld_json: list[str] = []
        self._skip = 0
        self._in_ld = False
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script" and dict(attrs).get("type") == "application/ld+json":
            self._in_ld = True
            return
        if tag in self.SKIP:
            self._skip += 1
        if tag == "title":
            self._in_title = True
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self._in_ld and tag == "script":
            self._in_ld = False
            return
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        if tag == "title":
            self._in_title = False
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_ld:
            self.ld_json.append(data)
        elif self._in_title:
            self.title += data
        elif not self._skip:
            self.parts.append(data)


def _clean(text: str) -> str:
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def html_to_text(html: str) -> str:
    """Readable text of a job page. Prefers schema.org JobPosting (used by most job boards)."""
    parser = _TextExtractor()
    parser.feed(html)
    for raw in parser.ld_json:
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        for item in items:
            if isinstance(item, dict) and item.get("@type") == "JobPosting" and item.get("description"):
                inner = _TextExtractor()
                inner.feed(str(item["description"]))
                org = item.get("hiringOrganization") or {}
                header = [str(item.get("title") or ""), str(org.get("name") or "") if isinstance(org, dict) else ""]
                return _clean("\n".join(h for h in header if h) + "\n\n" + "".join(inner.parts))
    body = _clean("".join(parser.parts))
    return _clean(f"{parser.title}\n\n{body}") if parser.title else body


def _is_public_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


async def fetch_vacancy_text(url: str) -> str:
    """Download a public job page and return its text. Raises VacancyFetchError."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise VacancyFetchError("bad_url")
    # SSRF guard: never fetch internal addresses on behalf of a user.
    if not await asyncio.to_thread(_is_public_host, parsed.hostname):
        raise VacancyFetchError("not_public")
    headers = {"User-Agent": "Mozilla/5.0 (compatible; JobCopilotBot/1.0)", "Accept-Language": "en,de;q=0.8,*;q=0.5"}
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers=headers) as client:
            async with client.stream("GET", url) as response:
                if response.status_code != 200:
                    raise VacancyFetchError(f"http_{response.status_code}")
                if "html" not in response.headers.get("content-type", "html"):
                    raise VacancyFetchError("not_html")
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_PAGE_BYTES:
                        break
                    chunks.append(chunk)
                html = b"".join(chunks).decode(response.encoding or "utf-8", errors="replace")
    except httpx.HTTPError as exc:
        raise VacancyFetchError(type(exc).__name__) from exc
    text = html_to_text(html)
    if len(text) < MIN_VACANCY_CHARS:
        raise VacancyFetchError("too_little_text")  # JS-only pages, login walls
    return text[:MAX_VACANCY_CHARS]


def find_url(text: str) -> str | None:
    match = URL_RE.search(text or "")
    return match.group(0).rstrip(".,;)") if match else None


def heuristic_vacancy(text: str) -> VacancyInfo:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return VacancyInfo(is_vacancy=len(text) >= MIN_VACANCY_CHARS, job_title=lines[0][:120] if lines else None)


async def parse_vacancy(text: str) -> VacancyInfo:
    try:
        return await get_llm().generate_json(
            task="vacancy_parser",
            system=load_prompt("vacancy_parser"),
            user="Parse this job posting.\n" + untrusted("job_posting", text[:MAX_VACANCY_CHARS]),
            schema=VacancyInfo,
            context={"text": text},
            temperature=0.0,
        )
    except LLMError:
        logger.warning("vacancy parser unavailable; heuristic fallback")
        return heuristic_vacancy(text)
