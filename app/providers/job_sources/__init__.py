"""Job sources.

Priority order: Austrian portals (karriere.at, jobs.at), then company career sites through their ATS boards
(Greenhouse, Lever, Ashby, SmartRecruiters), then the Arbeitnow feed.
"""

from __future__ import annotations

from app.config import get_settings
from app.providers.job_sources.ats import DEFAULT_BOARDS, Board, CompanyBoards
from app.providers.job_sources.austria import JobsAt, KarriereAt
from app.providers.job_sources.base import JobSourceAdapter, RawJob, SearchTerms
from app.providers.job_sources.feeds import Arbeitnow
from app.providers.job_sources.mock import MockJobSource

__all__ = ["SOURCE_CODES", "JobSourceAdapter", "RawJob", "SearchTerms", "company_boards", "get_job_sources"]

_SIMPLE = {cls.code: cls for cls in (KarriereAt, JobsAt, Arbeitnow)}
# Codes a user can switch on / off in the search settings, in priority order.
SOURCE_CODES: tuple[str, ...] = ("karriere_at", "jobs_at", "company_boards", "arbeitnow")
# Higher = preferred when the same job is found twice, and a small ranking bonus.
SOURCE_PRIORITY: dict[str, int] = {"karriere_at": 3, "jobs_at": 3, "company_boards": 2, "arbeitnow": 1}


def company_boards() -> list[Board]:
    specs = [*DEFAULT_BOARDS, *get_settings().job_company_boards.split(",")]
    seen: dict[str, Board] = {}
    for spec in specs:
        board = Board.parse(spec) if spec.strip() else None
        if board:
            seen[board.code] = board
    return list(seen.values())


def get_job_sources(enabled: list[str] | None = None) -> list[JobSourceAdapter]:
    """Configured sources, optionally narrowed to the user's choice (``enabled``)."""
    settings = get_settings()
    if settings.mock_mode:
        return [MockJobSource()]
    sources: list[JobSourceAdapter] = []
    for code in (c.strip() for c in settings.job_sources.split(",")):
        if enabled is not None and code not in enabled:
            continue
        if code == "company_boards":
            sources.append(CompanyBoards(company_boards()))
        elif code in _SIMPLE:
            sources.append(_SIMPLE[code]())
    return sources
