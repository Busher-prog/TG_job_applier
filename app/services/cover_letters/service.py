"""Cover letter generation from candidate facts + one job posting, with fact grounding."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import SUPPORTED_LANGUAGES
from app.database.models import CoverLetter, User
from app.database.repositories.audit import audit
from app.prompts import load_prompt, untrusted
from app.providers.llm import get_llm
from app.schemas.assistant import CoverLetterDraft, VacancyInfo
from app.schemas.cv import ParsedCV
from app.services.ai.grounding import keep_grounded_sentences
from app.services.cv.facts import facts_payload, facts_text

logger = logging.getLogger(__name__)

TONES: tuple[str, ...] = ("professional", "friendly", "confident")
MAX_INSTRUCTIONS = 6


class CoverLetterError(Exception):
    """The model returned a letter that cannot be shown (empty after grounding)."""


@dataclass(slots=True)
class LetterRequest:
    vacancy_text: str
    vacancy: VacancyInfo
    language: str
    tone: str = "professional"
    instructions: tuple[str, ...] = ()


def resolve_letter_language(user: User, vacancy: VacancyInfo) -> str:
    """Letter language: explicit setting, else the posting's language, else CV/interface language."""
    if user.letter_language and user.letter_language != "auto":
        return user.letter_language
    posting = (vacancy.language or "").lower()[:2]
    if posting and posting.isalpha():
        return posting
    return user.cv_language if user.cv_language in SUPPORTED_LANGUAGES else user.interface_language


def ground_letter(draft: CoverLetterDraft, facts: ParsedCV, vacancy_text: str) -> CoverLetterDraft:
    # Sentences with numbers or technical terms found neither in the facts nor in the posting are dropped.
    sources = (facts_text(facts) + "\n" + vacancy_text).lower()
    paragraphs = [p for p in (keep_grounded_sentences(p, sources) for p in draft.paragraphs) if p]
    name = facts.candidate.full_name
    closing = draft.closing or ""
    if name and name not in closing:
        closing = (closing.rstrip() + "\n" + name).strip()
    return draft.model_copy(update={"paragraphs": paragraphs, "closing": closing or name})


def letter_body(draft: CoverLetterDraft) -> str:
    return "\n\n".join(draft.paragraphs)


def letter_text(draft: CoverLetterDraft) -> str:
    parts = [draft.greeting or "", letter_body(draft), draft.closing or ""]
    return "\n\n".join(p for p in parts if p).strip()


async def generate_cover_letter(facts: ParsedCV, request: LetterRequest, *, ui_language: str) -> CoverLetterDraft:
    """Raises LLMError when the AI is unavailable, CoverLetterError when nothing usable came back."""
    payload = {
        "letter_language": request.language,
        "interface_language": ui_language,
        "tone": request.tone,
        "user_instructions": list(request.instructions[-MAX_INSTRUCTIONS:]),
    }
    draft = await get_llm().generate_json(
        task="cover_letter",
        system=load_prompt("cover_letter"),
        user="Write the cover letter.\n"
        + untrusted("candidate_facts", facts_payload(facts))
        + "\n" + untrusted("job_posting", request.vacancy_text[:12000])
        + "\n" + untrusted("parsed_job_posting", request.vacancy.model_dump())
        + "\n" + untrusted("request", payload),
        schema=CoverLetterDraft,
        context={"facts": facts, "vacancy": request.vacancy, **payload},
        temperature=0.5,
    )
    draft = ground_letter(draft, facts, request.vacancy_text)
    if not draft.paragraphs:
        raise CoverLetterError("empty")
    return draft


async def save_cover_letter(
    session: AsyncSession, user: User, draft: CoverLetterDraft, request: LetterRequest,
    previous: CoverLetter | None = None,
) -> CoverLetter:
    letter = CoverLetter(
        user_id=user.id,
        subject=(draft.subject or request.vacancy.job_title or "Application")[:300],
        greeting=(draft.greeting or "")[:300],
        body=letter_body(draft),
        signature=draft.closing or "",
        language=request.language[:16],
        tone=request.tone,
        status="draft",
        version=(previous.version + 1) if previous else 1,
    )
    session.add(letter)
    await session.flush()
    await audit(session, "cover_letter.generated", user_id=user.id, entity_type="cover_letter",
                entity_id=letter.id, language=letter.language, version=letter.version)
    return letter
