"""Schemas for the job search agents (validated AI output)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.common import ShortStr, StrList


class JobQuery(BaseModel):
    """The user's search request, normalised for the job sources."""

    titles: StrList = Field(default_factory=list)      # role keywords, English + local language variants
    skills: StrList = Field(default_factory=list)      # skills / tools the user mentioned or that define the role
    locations: StrList = Field(default_factory=list)   # cities / countries / regions, English + local names
    remote_only: bool = False
    summary: ShortStr = None                           # short human description in the interface language


JobFit = Literal["high", "good", "low"]


class JobFitItem(BaseModel):
    n: int                                   # index of the job in the request
    fit: JobFit = "good"
    reasons: StrList = Field(default_factory=list)  # trimmed to 3 by the caller
    missing: StrList = Field(default_factory=list)


class JobFitBatch(BaseModel):
    items: list[JobFitItem] = Field(default_factory=list)
