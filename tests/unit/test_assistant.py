"""Cover letter / LinkedIn grounding, vacancy page parsing, message routing."""

import pytest

from app.database.models import User
from app.schemas.assistant import CoverLetterDraft, LinkedInExperience, LinkedInProfile, VacancyInfo
from app.schemas.cv import CandidateContact, ExperienceItem, ParsedCV, SkillsBlock
from app.services.ai.message_router import rule_based_intent
from app.services.cover_letters.service import ground_letter, letter_text, resolve_letter_language
from app.services.cover_letters.vacancy import (
    VacancyFetchError,
    fetch_vacancy_text,
    find_url,
    html_to_text,
)
from app.services.linkedin import ground_linkedin

FACTS = ParsedCV(
    candidate=CandidateContact(full_name="Anna Berger"),
    experience=[ExperienceItem(company="Bright Media GmbH", job_title="Content Creator",
                               achievements=["Grew followers by 40%"])],
    skills=SkillsBlock(software=["CapCut"], hard=["Storytelling"]),
)


def test_letter_drops_invented_numbers_and_signs_with_real_name() -> None:
    draft = CoverLetterDraft(
        greeting="Dear Hiring Team,",
        paragraphs=["I grew followers by 40%. I managed a budget of 250000 EUR.", "I love storytelling."],
        closing="Best regards,",
    )
    grounded = ground_letter(draft, FACTS, vacancy_text="2+ years of experience")
    text = letter_text(grounded)
    assert "40%" in text and "250000" not in text
    assert grounded.closing.endswith("Anna Berger")


def test_letter_keeps_numbers_from_posting() -> None:
    draft = CoverLetterDraft(paragraphs=["I meet your requirement of 2+ years."])
    assert ground_letter(draft, FACTS, "2+ years of experience").paragraphs


def test_linkedin_grounding() -> None:
    profile = LinkedInProfile(
        headline="Content Creator | CapCut | 10 years experience",
        about="I create videos.\nI led a team of 12 people.",
        experience=[LinkedInExperience(id="exp1", description="• Grew followers by 40%"),
                    LinkedInExperience(id="exp9", description="• Invented job")],
        top_skills=["CapCut", "Kubernetes", "Storytelling"],
    )
    g = ground_linkedin(profile, FACTS)
    assert g.headline == "Content Creator | CapCut"
    assert "12 people" not in g.about and "I create videos." in g.about
    assert [e.id for e in g.experience] == ["exp1"]
    assert g.top_skills == ["CapCut", "Storytelling"]


def test_letter_language_resolution() -> None:
    user = User(telegram_id=1, interface_language="ru", cv_language=None, letter_language=None)
    assert resolve_letter_language(user, VacancyInfo(language="de")) == "de"
    assert resolve_letter_language(user, VacancyInfo()) == "ru"
    user.letter_language = "en"
    assert resolve_letter_language(user, VacancyInfo(language="de")) == "en"
    user.letter_language = "auto"
    assert resolve_letter_language(user, VacancyInfo(language="uk")) == "uk"


def test_html_to_text_prefers_jobposting_jsonld() -> None:
    html = """<html><head><title>Jobs</title>
    <script type="application/ld+json">{"@type": "JobPosting", "title": "Video Editor",
      "hiringOrganization": {"name": "Sunny Apps"}, "description": "<p>Edit videos</p><ul><li>CapCut</li></ul>"}
    </script><script>var x = 1;</script></head><body><nav>Menu</nav><p>Cookie banner</p></body></html>"""
    text = html_to_text(html)
    assert text.startswith("Video Editor\nSunny Apps")
    assert "CapCut" in text and "Cookie" not in text and "var x" not in text


def test_html_to_text_plain_page() -> None:
    text = html_to_text("<html><body><script>evil()</script><h1>Designer</h1><p>Figma</p></body></html>")
    assert "Designer" in text and "Figma" in text and "evil" not in text


@pytest.mark.parametrize("url", ["http://127.0.0.1/admin", "http://localhost:8000/", "ftp://example.com/x",
                                 "http://10.0.0.5/"])
async def test_fetch_refuses_internal_addresses(url: str) -> None:
    with pytest.raises(VacancyFetchError):
        await fetch_vacancy_text(url)


def test_find_url() -> None:
    assert find_url("look: https://jobs.example.com/123.") == "https://jobs.example.com/123"
    assert find_url("no link") is None


@pytest.mark.parametrize("text,intent", [
    ("напиши сопроводительное письмо", "cover_letter"),
    ("Can you write a cover letter?", "cover_letter"),
    ("Anschreiben bitte", "cover_letter"),
    ("помоги с линкедин", "linkedin"),
    ("переклади моє резюме", "translate_cv"),
    ("хочу улучшить резюме", "improve_cv"),
    ("https://jobs.example.com/123", "vacancy"),
    ("привет", "unknown"),
])
def test_rule_based_intent(text: str, intent: str) -> None:
    assert rule_based_intent(text).intent == intent


def test_unknown_technical_terms_are_dropped() -> None:
    profile = LinkedInProfile(experience=[LinkedInExperience(
        id="exp1", description="• Edited videos in CapCut\n• Designed screens for iOS and Android\n• Used AWS")])
    assert ground_linkedin(profile, FACTS).experience[0].description == "• Edited videos in CapCut"
    draft = CoverLetterDraft(paragraphs=["I use CapCut daily. I also know Kubernetes well."])
    assert ground_letter(draft, FACTS, "We use CapCut").paragraphs == ["I use CapCut daily."]


def test_letter_closing_keeps_line_break() -> None:
    draft = CoverLetterDraft(paragraphs=["Hello."], closing="Mit freundlichen Grüßen\nAnna Berger")
    assert ground_letter(draft, FACTS, "").closing == "Mit freundlichen Grüßen\nAnna Berger"
