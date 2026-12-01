"""Job sources: company career boards (Greenhouse, Lever, Ashby, SmartRecruiters) and open job feeds."""

from __future__ import annotations

from app.config import get_settings
from app.providers.job_sources.ats import DEFAULT_BOARDS, Board, CompanyBoards
from app.providers.job_sources.base import JobSourceAdapter, RawJob, SearchTerms
from app.providers.job_sources.feeds import (
    Arbeitnow,
    Himalayas,
    Jobicy,
    RemoteOK,
    Remotive,
)
from app.providers.job_sources.mock import MockJobSource

__all__ = ["JobSourceAdapter", "RawJob", "SearchTerms", "company_boards", "get_job_sources"]

_FEEDS = {cls.code: cls for cls in (Arbeitnow, Remotive, Himalayas, Jobicy, RemoteOK)}


def company_boards() -> list[Board]:
    specs = [*DEFAULT_BOARDS, *get_settings().job_company_boards.split(",")]
    seen: dict[str, Board] = {}
    for spec in specs:
        board = Board.parse(spec) if spec.strip() else None
        if board:
            seen[board.code] = board
    return list(seen.values())


def get_job_sources() -> list[JobSourceAdapter]:
    settings = get_settings()
    if settings.mock_mode:
        return [MockJobSource()]
    sources: list[JobSourceAdapter] = []
    for code in (c.strip() for c in settings.job_sources.split(",")):
        if code == "company_boards":
            sources.append(CompanyBoards(company_boards()))
        elif code in _FEEDS:
            sources.append(_FEEDS[code]())
    return sources
