"""Cover letter, CV translation, LinkedIn profile, premium gate and free-form message routing."""

import io

import docx
import pytest
from sqlalchemy import func, select

from app.bot.keyboards.callbacks import LetterCb, LinkedInCb, TranslateCb
from app.config import get_settings
from app.database.models import CoverLetter, Resume
from tests.bot_harness import BotHarness

pytestmark = pytest.mark.integration

VACANCY = """Content Creator (m/w/d) – Social Media
Sunny Apps GmbH, Berlin · Full-time

Your tasks:
- Produce short-form videos for Instagram and TikTok
- Plan the weekly content calendar together with the marketing team

Requirements:
- 2+ years of experience in video editing (CapCut, Premiere Pro)
- Storytelling skills, English C1
We offer a friendly team and flexible hours."""


@pytest.fixture
def harness(dispatcher, session_factory):  # type: ignore[no-untyped-def]
    dispatcher.storage.storage.clear()
    return BotHarness(dispatcher, user_id=931, language_code="ru")


async def _with_cv(harness, sample_pdf):  # type: ignore[no-untyped-def]
    await harness.send("/start")
    await harness.click("cns:agree")
    await harness.send_document(sample_pdf, "cv.pdf", "application/pdf")
    await harness.click("nav:menu")


async def test_cover_letter_needs_cv(harness):  # type: ignore[no-untyped-def]
    await harness.send("/start")
    await harness.click("cns:agree")
    calls = await harness.click("m:cover_letter")
    assert "нужны данные из твоего CV" in harness.texts(calls)[-1]


async def test_cover_letter_flow(harness, session_factory, sample_pdf):  # type: ignore[no-untyped-def]
    await _with_cv(harness, sample_pdf)
    calls = await harness.click("m:cover_letter")
    assert "Пришли вакансию" in harness.texts(calls)[-1]

    calls = await harness.send("короткий текст")
    assert "Слишком мало информации" in harness.texts(calls)[-1]

    calls = await harness.send(VACANCY)
    texts = harness.texts(calls)
    letter = texts[-1]
    assert "Сопроводительное письмо" in texts[-2]
    assert "Anna Berger" in letter            # signed with the candidate's real name
    assert "Bright Media GmbH" in letter      # a real employer from the CV
    assert "[" not in letter                  # no placeholders
    buttons = harness.buttons(calls)
    assert LetterCb(action="docx").pack() in buttons.values()

    calls = await harness.click(LetterCb(action="docx").pack())
    file = harness.documents(calls)[0]
    text = "\n".join(p.text for p in docx.Document(io.BytesIO(file.data)).paragraphs)
    assert "Anna Berger" in text

    # Free-text edit → a new version of the letter.
    calls = await harness.send("сделай менее официально")
    assert "Anna Berger" in harness.texts(calls)[-1]
    calls = await harness.click(LetterCb(action="lang_set", value="de").pack())
    assert "Sehr geehrte Damen und Herren" in harness.texts(calls)[-1]

    async with session_factory() as s:
        letters = (await s.scalars(select(CoverLetter).order_by(CoverLetter.id))).all()
    assert [lt.version for lt in letters] == [1, 2, 3]
    assert letters[-1].language == "de"


async def test_free_text_vacancy_is_recognised(harness, sample_pdf):  # type: ignore[no-untyped-def]
    await _with_cv(harness, sample_pdf)
    calls = await harness.send(VACANCY + "\n" + "We are looking for a creative person. " * 5)
    assert "Похоже на вакансию" in harness.texts(calls)[-1]
    calls = await harness.click(next(v for v in harness.buttons(calls).values() if v.startswith("sm:")))
    assert "Anna Berger" in harness.texts(calls)[-1]


async def test_free_text_commands_open_sections(harness, sample_pdf):  # type: ignore[no-untyped-def]
    await _with_cv(harness, sample_pdf)
    calls = await harness.send("хочу перевести резюме на немецкий")
    assert "Перевод CV" in harness.texts(calls)[-1]
    await harness.click("nav:menu")
    calls = await harness.send("помоги с линкедин")
    assert "Профиль LinkedIn" in harness.texts(calls)[-1]
    await harness.click("nav:menu")
    calls = await harness.send("абракадабра")
    assert "не совсем понял" in harness.texts(calls)[-1]


async def test_cv_translation(harness, session_factory, sample_pdf):  # type: ignore[no-untyped-def]
    await _with_cv(harness, sample_pdf)
    async with session_factory() as s:
        base_id = await s.scalar(select(func.max(Resume.id)))
    calls = await harness.click(TranslateCb(action="pick", resume_id=base_id).pack())
    assert "бесплатно, пока бот в тестовом режиме" in harness.texts(calls)[-1]
    calls = await harness.click(TranslateCb(action="lang", resume_id=base_id, value="de").pack())
    assert harness.documents(calls), "translated CV should be sent"
    async with session_factory() as s:
        translated = await s.scalar(select(Resume).order_by(Resume.id.desc()).limit(1))
    assert translated.parent_resume_id == base_id and translated.document_language == "de"


async def test_linkedin_profile(harness, sample_pdf):  # type: ignore[no-untyped-def]
    await _with_cv(harness, sample_pdf)
    await harness.click("m:linkedin")
    calls = await harness.click(LinkedInCb(action="lang", value="en").pack())
    joined = "\n".join(harness.texts(calls))
    assert "Заголовок (Headline)" in joined and "Bright Media GmbH" in joined
    assert "CapCut" in joined


async def test_paywall_blocks_premium(harness, sample_pdf, monkeypatch):  # type: ignore[no-untyped-def]
    await _with_cv(harness, sample_pdf)
    monkeypatch.setattr(get_settings(), "paywall_enabled", True)
    calls = await harness.click("m:linkedin")
    assert "премиум-функция" in harness.texts(calls)[-1]
    calls = await harness.click(LinkedInCb(action="lang", value="en").pack())
    assert "Заголовок (Headline)" not in "\n".join(harness.texts(calls))


async def test_other_user_cannot_translate_foreign_cv(dispatcher, session_factory, sample_pdf):  # type: ignore[no-untyped-def]
    owner = BotHarness(dispatcher, user_id=941, language_code="en")
    await _with_cv(owner, sample_pdf)
    async with session_factory() as s:
        rid = await s.scalar(select(func.max(Resume.id)))
    intruder = BotHarness(dispatcher, user_id=942, language_code="en")
    await intruder.send("/start")
    await intruder.click("cns:agree")
    calls = await intruder.click(TranslateCb(action="lang", resume_id=rid, value="de").pack())
    assert not intruder.documents(calls)
