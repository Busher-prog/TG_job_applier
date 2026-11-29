"""Understand free-form messages sent outside of an active dialogue."""

from __future__ import annotations

import logging
import re

from app.prompts import load_prompt, untrusted
from app.providers.llm import LLMError, get_llm
from app.schemas.assistant import MessageIntent

logger = logging.getLogger(__name__)

# Keyword rules (en/de/uk/ru) — used without AI and as a cheap first pass.
_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("cover_letter", re.compile(r"cover letter|motivation letter|anschreiben|motivationsschreiben|"
                                r"сопроводит|мотивационн|супровідн|мотиваційн", re.I)),
    ("linkedin", re.compile(r"linked\s*in|линкедин|лінкедін", re.I)),
    ("translate_cv", re.compile(r"translat|übersetz|перев[её]д|перевести|перекла", re.I)),
    ("improve_cv", re.compile(r"improve|optimi[sz]|verbesser|улучш|оптимиз|покращ", re.I)),
    ("create_cv", re.compile(r"create .*(cv|resume)|new (cv|resume)|lebenslauf erstell|"
                             r"созда\w* (cv|резюме)|нов\w* (cv|резюме)|створ\w* (cv|резюме)", re.I)),
    ("find_jobs", re.compile(r"find (a )?job|job search|vacanc|jobsuche|stellen|найти работу|ваканси|знайти роботу", re.I)),
    ("my_cvs", re.compile(r"my (cv|resume)s?|meine lebensl|мо[иі] (cv|резюме)", re.I)),
    ("settings", re.compile(r"settings|einstellung|настройк|налаштуван", re.I)),
)
_VACANCY_HINTS = re.compile(
    r"requirements|responsibilities|we offer|what you|qualifications|anforderungen|aufgaben|wir bieten|"
    r"требования|обязанности|мы предлагаем|вимоги|обов.язки|ми пропонуємо|full[- ]time|vollzeit|"
    r"зарплат|salary|gehalt", re.I,
)


def rule_based_intent(text: str) -> MessageIntent:
    stripped = text.strip()
    if re.match(r"^https?://\S+$", stripped):
        return MessageIntent(intent="vacancy")
    if len(stripped) > 300 and len(_VACANCY_HINTS.findall(stripped)) >= 2:
        return MessageIntent(intent="vacancy")
    for intent, pattern in _RULES:
        if pattern.search(stripped):
            return MessageIntent(intent=intent)  # type: ignore[arg-type]
    return MessageIntent(intent="unknown")


async def classify_message(text: str, ui_language: str) -> MessageIntent:
    try:
        return await get_llm().generate_json(
            task="message_router",
            system=load_prompt("message_router"),
            user="Classify this message.\n" + untrusted("user_message", text[:6000])
            + "\n" + untrusted("request", {"interface_language": ui_language}),
            schema=MessageIntent,
            context={"text": text},
            temperature=0.0,
        )
    except LLMError:
        logger.warning("message router unavailable; keyword rules")
        return rule_based_intent(text)
