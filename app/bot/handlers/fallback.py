"""Catch-all — registered last. Understands free-form text / voice / forwarded messages."""

from __future__ import annotations

from aiogram import Bot, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import keyboards as kb
from app.bot.keyboards.callbacks import NavCb, SmartCb
from app.bot.utils import esc, get_text_input
from app.database.models import User
from app.schemas.assistant import MessageIntent
from app.services.ai.message_router import classify_message, rule_based_intent
from app.services.i18n import Translator
from app.services.users.service import has_valid_consent

router = Router(name="fallback")

# intent -> main-menu section
INTENT_SECTIONS = {
    "create_cv": "create_cv",
    "improve_cv": "improve_cv",
    "translate_cv": "translate_cv",
    "linkedin": "linkedin",
    "my_cvs": "my_cvs",
    "profile": "profile",
    "settings": "settings",
    "find_jobs": "find_jobs",
    "cover_letter": "cover_letter",
}
MAX_SMART_TEXT = 15000


@router.message(StateFilter(None))
async def smart_message(
    message: Message, bot: Bot, user: User, _: Translator, session: AsyncSession, state: FSMContext
) -> None:
    has_input = message.text or message.caption or message.voice or message.audio
    if not has_input or not await has_valid_consent(session, user):
        await unknown_message(message, _)
        return
    text = await get_text_input(message, bot, _, user.interface_language)
    if not text:
        return
    # Cheap keyword pass for short commands; long texts (postings, forwarded posts) go to the AI.
    intent = rule_based_intent(text) if len(text) < 200 else MessageIntent(intent="unknown")
    if intent.intent == "unknown" and len(text) >= 3:
        intent = await classify_message(text, user.interface_language)

    if intent.intent == "vacancy":
        await state.update_data(smart_text=text[:MAX_SMART_TEXT])
        await message.answer(_("smart.looks_like_vacancy"), reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=_("smart.btn_letter"), callback_data=SmartCb(action="letter").pack())],
            [InlineKeyboardButton(text=_("common.main_menu"), callback_data=NavCb(to="menu").pack())],
        ]))
    elif intent.intent == "find_jobs" and len(text.split()) >= 3:
        # "find me a designer job in Berlin" — the request itself is the search query.
        from app.bot.handlers.jobs import run_search

        await run_search(message, user, _, session, state, text)
    elif intent.intent in INTENT_SECTIONS:
        from app.bot.handlers.menu import open_section

        await open_section(message, INTENT_SECTIONS[intent.intent], user, _, session, state)
    elif intent.intent == "question" and intent.reply:
        await message.answer(esc(intent.reply), reply_markup=kb.to_menu_kb(_))
    else:
        await unknown_message(message, _)


@router.callback_query(SmartCb.filter())
async def smart_action(
    call: CallbackQuery, callback_data: SmartCb, user: User, _: Translator, session: AsyncSession, state: FSMContext
) -> None:
    from app.bot.handlers.cover_letter import start_cover_letter

    text = (await state.get_data()).get("smart_text")
    await call.answer()
    if callback_data.action == "letter":
        await state.update_data(smart_text=None, letter_id=None)
        await start_cover_letter(call, user, _, session, state, vacancy_text=text)


@router.message()
async def unknown_message(message: Message, _: Translator) -> None:
    await message.answer(_("common.unknown_input"), reply_markup=kb.to_menu_kb(_))


@router.callback_query()
async def unknown_callback(call: CallbackQuery, _: Translator) -> None:
    await call.answer(_("common.not_found"))
