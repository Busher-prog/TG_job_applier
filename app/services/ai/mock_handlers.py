"""Handlers used by MockLLMProvider. Output is derived only from the input context."""

from __future__ import annotations

from typing import Any

from app.providers.llm.mock_provider import mock_handler
from app.services.cv.heuristic_parser import heuristic_parse


@mock_handler("cv_parser")
def _cv_parser(context: dict[str, Any]) -> dict[str, Any]:
    return heuristic_parse(context.get("text", ""), context.get("links", []))


@mock_handler("cv_structure_planner")
def _planner(context: dict[str, Any]) -> dict[str, Any]:
    from app.services.cv.structure import rule_based_plan

    return rule_based_plan(context["facts"], context.get("target_roles") or [], context.get("direction")).model_dump()


@mock_handler("cv_content_generator")
def _content(context: dict[str, Any]) -> dict[str, Any]:
    from app.services.cv.facts import exp_id
    from app.services.cv.generator import deterministic_summary

    facts = context["facts"]
    shorter = context.get("page_limit") == 1 or any(
        "short" in i.lower() or "корот" in i.lower() or "kürz" in i.lower() for i in context.get("instructions", [])
    )
    limit = 2 if shorter else 5
    return {
        "headline": (context.get("target_roles") or [None])[0],
        "professional_summary": deterministic_summary(facts, context.get("target_roles") or [], context["language"]),
        "experience": [
            {"id": exp_id(i), "bullets": [*e.achievements, *e.responsibilities][:limit]}
            for i, e in enumerate(facts.experience)
        ],
        "skills": [*facts.skills.hard, *facts.skills.technical],
        "software": [*facts.skills.software, *facts.skills.tools],
        "soft_skills": list(facts.skills.soft),
    }


@mock_handler("cv_optimizer")
def _optimizer(context: dict[str, Any]) -> dict[str, Any]:
    # Rule-based findings are shown from localisation; the mock adds no free text.
    return {"strengths": [], "issues": [], "recommendations": [], "missing_information": [], "clarifying_questions": []}


@mock_handler("interview_extract")
def _interview(context: dict[str, Any]) -> dict[str, Any]:
    from app.services.cv.interview import heuristic_extract

    return heuristic_extract(context["stage"], context["answer"], context.get("expected_field"))


@mock_handler("interview_questions")
def _interview_questions(context: dict[str, Any]) -> dict[str, Any]:
    return {"questions": []}  # caller falls back to the localised question bank


@mock_handler("skill_suggester")
def _skills(context: dict[str, Any]) -> dict[str, Any]:
    from app.services.cv.interview import find_tools

    facts = context["facts"]
    pool = " ".join([*context.get("answers", []), *(" ".join(e.responsibilities + e.tools) for e in facts.experience)])
    return {"skills": find_tools(pool)}


@mock_handler("user_intent_interpreter")
def _intent(context: dict[str, Any]) -> dict[str, Any]:
    from app.services.cv.editing import rule_based_intent

    return rule_based_intent(context["text"]).model_dump()


@mock_handler("vacancy_parser")
def _vacancy(context: dict[str, Any]) -> dict[str, Any]:
    from app.services.cover_letters.vacancy import heuristic_vacancy

    return heuristic_vacancy(context["text"]).model_dump()


_MOCK_LETTER = {
    "en": ("Dear Hiring Team,", "I am applying for the position of {title}.", "Best regards,"),
    "de": ("Sehr geehrte Damen und Herren,", "hiermit bewerbe ich mich auf die Stelle {title}.",
           "Mit freundlichen Grüßen"),
    "ru": ("Добрый день!", "Хочу откликнуться на вакансию «{title}».", "С уважением,"),
    "uk": ("Доброго дня!", "Хочу відгукнутися на вакансію «{title}».", "З повагою,"),
}


@mock_handler("cover_letter")
def _cover_letter(context: dict[str, Any]) -> dict[str, Any]:
    # Deterministic letter assembled only from facts (development without an AI key).
    facts = context["facts"]
    vacancy = context["vacancy"]
    greeting, intro, closing = _MOCK_LETTER.get(context["letter_language"], _MOCK_LETTER["en"])
    title = vacancy.job_title or (facts.experience[0].job_title if facts.experience else "")
    paragraphs = [intro.format(title=title)]
    if facts.experience:
        e = facts.experience[0]
        paragraphs.append(f"{e.job_title} — {e.company}. " + "; ".join([*e.achievements, *e.responsibilities][:3]))
    skills = facts.skills.all()[:6]
    if skills:
        paragraphs.append(", ".join(skills) + ".")
    return {
        "subject": f"{title} – {facts.candidate.full_name or ''}".strip(" –"),
        "greeting": greeting,
        "paragraphs": paragraphs,
        "closing": f"{closing}\n{facts.candidate.full_name or ''}".strip(),
        "matched_points": [],
    }


@mock_handler("linkedin_profile")
def _linkedin(context: dict[str, Any]) -> dict[str, Any]:
    from app.services.cv.facts import exp_id

    facts = context["facts"]
    roles = context.get("target_roles") or [e.job_title for e in facts.experience[:1]]
    skills = facts.skills.all()
    return {
        "headline": " | ".join([*roles[:1], *skills[:3]]),
        "about": facts.summary or "",
        "experience": [
            {"id": exp_id(i), "description": "\n".join(f"• {b}" for b in [*e.achievements, *e.responsibilities][:4])}
            for i, e in enumerate(facts.experience)
        ],
        "top_skills": skills[:10],
        "tips": [],
    }


@mock_handler("message_router")
def _router(context: dict[str, Any]) -> dict[str, Any]:
    from app.services.ai.message_router import rule_based_intent

    return rule_based_intent(context["text"]).model_dump()


@mock_handler("job_query")
def _job_query(context: dict[str, Any]) -> dict[str, Any]:
    return context["fallback"].model_dump()


@mock_handler("job_match")
def _job_match(context: dict[str, Any]) -> dict[str, Any]:
    reasons = {"ru": "Совпадают навыки: {}", "uk": "Збігаються навички: {}", "de": "Passende Skills: {}"}
    template = reasons.get(context.get("ui_language", "en"), "Matching skills: {}")
    items = []
    for job, matched in zip(context["jobs"], context["matched"], strict=False):
        fit = "high" if len(matched) >= 2 else "good" if matched else "low"
        items.append({"n": job["n"], "fit": fit,
                      "reasons": [template.format(", ".join(matched[:3]))] if matched else [], "missing": []})
    return {"items": items}
