"""Schemas for the cover letter, LinkedIn and message-router agents (validated AI output)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, Field

from app.schemas.common import ShortStr, StrList, clean_str


def _text(max_len: int):  # type: ignore[no-untyped-def]
    def norm(value: object) -> str:
        if value is None:
            return ""
        # Keep paragraph breaks, collapse other whitespace.
        paragraphs = [clean_str(p, max_len) or "" for p in str(value).split("\n")]
        return "\n".join(p for p in paragraphs if p)[:max_len]

    return BeforeValidator(norm)


Paragraph = Annotated[str, _text(1500)]


class VacancyInfo(BaseModel):
    is_vacancy: bool = True
    job_title: ShortStr = None
    company: ShortStr = None
    location: ShortStr = None
    language: ShortStr = None  # ISO 639-1 code of the posting
    contact_name: ShortStr = None  # only if a person is named in the posting
    requirements: StrList = Field(default_factory=list)
    responsibilities: StrList = Field(default_factory=list)
    keywords: StrList = Field(default_factory=list)


class CoverLetterDraft(BaseModel):
    subject: ShortStr = None
    greeting: ShortStr = None
    paragraphs: Annotated[list[Paragraph], Field(default_factory=list, max_length=6)]
    closing: Annotated[str, _text(300)] = ""
    matched_points: StrList = Field(default_factory=list)  # which facts were used (for transparency)


class LinkedInExperience(BaseModel):
    id: str
    description: Annotated[str, _text(2000)] = ""


class LinkedInProfile(BaseModel):
    headline: Annotated[str, _text(220)] = ""
    about: Annotated[str, _text(2600)] = ""
    experience: list[LinkedInExperience] = Field(default_factory=list)
    top_skills: StrList = Field(default_factory=list)
    tips: StrList = Field(default_factory=list)


MessageIntentCode = Literal[
    "vacancy",         # the message is (or contains) a job posting
    "cover_letter",    # asks for a cover letter (vacancy may follow)
    "create_cv",
    "improve_cv",
    "translate_cv",
    "linkedin",
    "my_cvs",
    "profile",
    "settings",
    "find_jobs",
    "question",        # a question about the bot or job search that can be answered briefly
    "unknown",
]


class MessageIntent(BaseModel):
    intent: MessageIntentCode = "unknown"
    reply: Annotated[str, _text(1200)] = ""  # short answer, only for intent == "question"
