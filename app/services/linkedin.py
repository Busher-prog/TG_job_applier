"""LinkedIn profile texts (premium) from verified candidate facts."""

from __future__ import annotations

from app.prompts import load_prompt, untrusted
from app.providers.llm import get_llm
from app.schemas.assistant import LinkedInExperience, LinkedInProfile
from app.schemas.cv import ParsedCV
from app.services.ai.grounding import is_grounded, keep_grounded_lines, keep_grounded_sentences
from app.services.cv.facts import exp_id, facts_payload, facts_text
from app.services.cv.generator import _filter_known
from app.services.cv.profile_service import normalize_skill

def ground_linkedin(profile: LinkedInProfile, facts: ParsedCV) -> LinkedInProfile:
    sources = facts_text(facts)
    known = {normalize_skill(s): s for s in facts.skills.all()}
    valid_ids = {exp_id(i) for i in range(len(facts.experience))}
    experience = [
        LinkedInExperience(id=e.id, description=keep_grounded_lines(e.description, sources))
        for e in profile.experience if e.id in valid_ids
    ]
    return profile.model_copy(update={
        # Headline parts are " | "-separated: drop only the ungrounded part.
        "headline": " | ".join(p.strip() for p in profile.headline.split("|")
                               if p.strip() and is_grounded(p, sources)),
        "about": "\n".join(keep_grounded_sentences(p, sources) for p in profile.about.split("\n")).strip(),
        "experience": [e for e in experience if e.description],
        "top_skills": _filter_known(profile.top_skills, known)[:10],
    })


async def generate_linkedin(
    facts: ParsedCV, *, language: str, ui_language: str, target_roles: list[str]
) -> LinkedInProfile:
    """Raises LLMError when the AI is unavailable."""
    request = {"profile_language": language, "interface_language": ui_language, "target_roles": target_roles}
    profile = await get_llm().generate_json(
        task="linkedin_profile",
        system=load_prompt("linkedin_profile"),
        user="Write the LinkedIn profile texts.\n" + untrusted("candidate_facts", facts_payload(facts))
        + "\n" + untrusted("request", request),
        schema=LinkedInProfile,
        context={"facts": facts, **request},
        temperature=0.5,
    )
    return ground_linkedin(profile, facts)
