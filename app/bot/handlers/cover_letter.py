"""Cover letter: job posting (text, link, voice, forwarded) → personalised letter → edits / DOCX."""

from __future__ import annotations

import io
import logging

from aiogram import Bot, Router
from aiogram.enums import ChatAction
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.keyboards.callbacks import LetterCb, NavCb, ResumeOptCb
from app.bot.middlewares.consent import ConsentRequiredMiddleware
from app.bot.states import CoverLetterStates
from app.bot.utils import esc, get_text_input, show
from app.database.models import User
from app.database.repositories.profiles import ProfileRepository
from app.providers.llm import LLMError
from app.schemas.assistant import CoverLetterDraft, VacancyInfo
from app.schemas.cv import ParsedCV
from app.services.cover_letters.service import (
    TONES,
    CoverLetterError,
    LetterRequest,
    generate_cover_letter,
    letter_text,
    resolve_letter_language,
    save_cover_letter,
)
from app.services.cover_letters.vacancy import (
    MIN_VACANCY_CHARS,
    VacancyFetchError,
    fetch_vacancy_text,
    find_url,
    parse_vacancy,
)
from app.services.cv.facts import profile_to_facts
from app.services.i18n import Translator

logger = logging.getLogger(__name__)

router = Router(name="cover_letter")
router.message.middleware(ConsentRequiredMiddleware())
router.callback_query.middleware(ConsentRequiredMiddleware())

LETTER_LANGUAGES: tuple[str, ...] = ("en", "de", "uk", "ru")


def _b(text: str, action: str, value: str = "") -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=LetterCb(action=action, value=value).pack())


def letter_kb(_: Translator) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_b(_("letter.btn_again"), "again"), _b(_("letter.btn_shorter"), "shorter")],
        [_b(_("letter.btn_tone"), "tone"), _b(_("letter.btn_language"), "lang")],
        [_b(_("letter.btn_docx"), "docx"), _b(_("letter.btn_new"), "new")],
        [InlineKeyboardButton(text=_("common.main_menu"), callback_data=NavCb(to="menu").pack())],
    ])


def _need_cv_kb(_: Translator) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=_("resume.btn_upload"), callback_data=ResumeOptCb(option="upload").pack())],
        [InlineKeyboardButton(text=_("resume.btn_create"), callback_data=ResumeOptCb(option="create").pack())],
        [InlineKeyboardButton(text=_("common.main_menu"), callback_data=NavCb(to="menu").pack())],
    ])


async def _facts(session: AsyncSession, user: User) -> ParsedCV | None:
    profile = await ProfileRepository(session).get_full(user.id)
    if profile is None:
        return None
    facts = profile_to_facts(profile)
    if not facts.candidate.full_name or not (facts.experience or facts.education or facts.skills.all()):
        return None
    return facts


async def start_cover_letter(
    target: Message | CallbackQuery, user: User, _: Translator, session: AsyncSession, state: FSMContext,
    vacancy_text: str | None = None,
) -> None:
    if await _facts(session, user) is None:
        await state.set_state(None)
        await show(target, _("letter.need_cv"), _need_cv_kb(_))
        return
    await state.set_state(CoverLetterStates.waiting_vacancy)
    if vacancy_text:
        message = target.message if isinstance(target, CallbackQuery) else target
        assert isinstance(message, Message)
        await _handle_vacancy(message, user, _, session, state, vacancy_text)
        return
    await show(target, _("letter.ask_vacancy"), InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=_("common.main_menu"), callback_data=NavCb(to="menu").pack())]]))


@router.message(Command("letter"))
async def cmd_letter(message: Message, user: User, _: Translator, session: AsyncSession, state: FSMContext) -> None:
    await start_cover_letter(message, user, _, session, state)


@router.message(StateFilter(CoverLetterStates.waiting_vacancy))
async def vacancy_received(
    message: Message, bot: Bot, user: User, _: Translator, session: AsyncSession, state: FSMContext
) -> None:
    text = await get_text_input(message, bot, _, user.interface_language)
    if text is None:
        if not (message.voice or message.audio):
            await message.answer(_("letter.ask_vacancy"))
        return
    await _handle_vacancy(message, user, _, session, state, text)


async def _handle_vacancy(
    message: Message, user: User, _: Translator, session: AsyncSession, state: FSMContext, text: str
) -> None:
    url = find_url(text)
    if url and len(text) - len(url) < MIN_VACANCY_CHARS:
        status = await message.answer(_("letter.fetching"))
        try:
            text = await fetch_vacancy_text(url)
        except VacancyFetchError as exc:
            logger.info("vacancy link not readable: %s", exc)
            await status.edit_text(_("letter.fetch_failed"))
            return
        try:
            await status.delete()
        except Exception:  # pragma: no cover
            pass
    if len(text) < MIN_VACANCY_CHARS:
        await message.answer(_("letter.too_short"))
        return
    await message.bot.send_chat_action(message.chat.id, ChatAction.TYPING)  # type: ignore[union-attr]
    vacancy = await parse_vacancy(text)
    if not vacancy.is_vacancy:
        await message.answer(_("letter.not_vacancy"))
        return
    request = LetterRequest(vacancy_text=text, vacancy=vacancy, language=resolve_letter_language(user, vacancy))
    await _generate_and_send(message, user, _, session, state, request)


def _request_from_state(data: dict) -> LetterRequest | None:
    raw = data.get("letter_request")
    if not raw:
        return None
    return LetterRequest(
        vacancy_text=raw["vacancy_text"], vacancy=VacancyInfo.model_validate(raw["vacancy"]),
        language=raw["language"], tone=raw["tone"], instructions=tuple(raw["instructions"]),
    )


async def _generate_and_send(
    message: Message, user: User, _: Translator, session: AsyncSession, state: FSMContext, request: LetterRequest
) -> None:
    facts = await _facts(session, user)
    if facts is None:
        await message.answer(_("letter.need_cv"), reply_markup=_need_cv_kb(_))
        return
    status = await message.answer(_("letter.writing"))
    await message.bot.send_chat_action(message.chat.id, ChatAction.TYPING)  # type: ignore[union-attr]
    try:
        draft = await generate_cover_letter(facts, request, ui_language=user.interface_language)
    except (LLMError, CoverLetterError, ValidationError) as exc:
        logger.warning("cover letter failed: %s", type(exc).__name__)
        await status.edit_text(_("letter.failed"))
        return
    data = await state.get_data()
    previous_id = data.get("letter_id")
    from app.database.models import CoverLetter

    previous = await session.get(CoverLetter, previous_id) if previous_id else None
    if previous is not None and previous.user_id != user.id:
        previous = None
    saved = await save_cover_letter(session, user, draft, request, previous)
    await state.set_state(CoverLetterStates.editing)
    await state.update_data(
        letter_id=saved.id,
        letter_draft=draft.model_dump(),
        letter_request={
            "vacancy_text": request.vacancy_text, "vacancy": request.vacancy.model_dump(),
            "language": request.language, "tone": request.tone, "instructions": list(request.instructions),
        },
    )
    try:
        await status.delete()
    except Exception:  # pragma: no cover
        pass
    v = request.vacancy
    header = [_("letter.title", title=esc(v.job_title or "—"), company=esc(v.company or "—"))]
    if draft.subject:
        header.append(_("letter.subject", subject=esc(draft.subject)))
    if draft.matched_points:
        header.append(_("letter.matched") + "\n" + "\n".join(f"• {esc(p)}" for p in draft.matched_points[:5]))
    header.append(_("letter.hint_edit"))
    await message.answer("\n\n".join(header)[:4000])
    await message.answer(esc(letter_text(draft))[:4000], reply_markup=letter_kb(_))


@router.message(StateFilter(CoverLetterStates.editing))
async def letter_edit_text(
    message: Message, bot: Bot, user: User, _: Translator, session: AsyncSession, state: FSMContext
) -> None:
    text = await get_text_input(message, bot, _, user.interface_language)
    if text is None:
        return
    # A long new posting or a link starts a letter for another vacancy.
    if find_url(text) or len(text) > 600:
        await state.update_data(letter_id=None)
        await _handle_vacancy(message, user, _, session, state, text)
        return
    request = _request_from_state(await state.get_data())
    if request is None:
        await start_cover_letter(message, user, _, session, state)
        return
    request.instructions = (*request.instructions, text[:500])
    await _generate_and_send(message, user, _, session, state, request)


def letter_docx(draft: CoverLetterDraft) -> bytes:
    from docx import Document
    from docx.shared import Pt

    document = Document()
    style = document.styles["Normal"]
    style.font.name = "Calibri"
    style.font.size = Pt(11)
    for block in (draft.greeting, *draft.paragraphs, draft.closing):
        if block:
            document.add_paragraph(block)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


@router.callback_query(LetterCb.filter())
async def letter_action(
    call: CallbackQuery, callback_data: LetterCb, user: User, _: Translator, session: AsyncSession, state: FSMContext
) -> None:
    message = call.message
    if not isinstance(message, Message):
        await call.answer()
        return
    action, value = callback_data.action, callback_data.value
    if action == "new":
        await call.answer()
        await state.update_data(letter_id=None, letter_request=None, letter_draft=None)
        await start_cover_letter(message, user, _, session, state)
        return
    data = await state.get_data()
    request = _request_from_state(data)
    if request is None:
        await call.answer(_("letter.expired"), show_alert=True)
        return
    await call.answer()
    if action == "again":
        await _generate_and_send(message, user, _, session, state, request)
    elif action == "shorter":
        request.instructions = (*request.instructions, "Make the letter noticeably shorter (about 120-150 words).")
        await _generate_and_send(message, user, _, session, state, request)
    elif action == "tone":
        rows = [[_b(("• " if t == request.tone else "") + _(f"letter.tone_{t}"), "tone_set", t)] for t in TONES]
        await message.answer(_("letter.choose_tone"), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    elif action == "tone_set" and value in TONES:
        request.tone = value
        await _generate_and_send(message, user, _, session, state, request)
    elif action == "lang":
        rows = [[_b(_(f"languages.{c}"), "lang_set", c) for c in LETTER_LANGUAGES[:2]],
                [_b(_(f"languages.{c}"), "lang_set", c) for c in LETTER_LANGUAGES[2:]]]
        await message.answer(_("letter.choose_language"), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    elif action == "lang_set" and value in LETTER_LANGUAGES:
        request.language = value
        await _generate_and_send(message, user, _, session, state, request)
    elif action == "docx" and data.get("letter_draft"):
        draft = CoverLetterDraft.model_validate(data["letter_draft"])
        title = (request.vacancy.job_title or "letter").replace("/", "-")[:40]
        await message.answer_document(BufferedInputFile(letter_docx(draft), filename=f"Cover_letter_{title}.docx"))


__all__ = ["router", "start_cover_letter", "letter_docx"]
