"""⚙️ Search settings: roles, places, work format, employment type, minimum salary, excluded words, sources."""

from __future__ import annotations

import re

from aiogram import Bot, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.handlers.menu import SECTION_HANDLERS
from app.bot.keyboards.callbacks import JobsCb, NavCb, SearchCb
from app.bot.middlewares.consent import ConsentRequiredMiddleware
from app.bot.states import SearchSettingsStates
from app.bot.utils import esc, get_text_input, show
from app.database.models import User
from app.database.models.jobs import SearchPreference
from app.database.repositories.audit import audit
from app.providers.job_sources import SOURCE_CODES
from app.services.i18n import Translator
from app.services.jobs.filters import (
    EMPLOYMENT_TYPES,
    WORK_FORMATS,
    get_preference,
    parse_salary_input,
)

router = Router(name="search_settings")
router.message.middleware(ConsentRequiredMiddleware())
router.callback_query.middleware(ConsentRequiredMiddleware())

TEXT_FIELDS: tuple[str, ...] = ("roles", "cities", "salary", "exclusions")
TOGGLE_FIELDS: dict[str, tuple[str, ...]] = {
    "formats": WORK_FORMATS, "employment": EMPLOYMENT_TYPES, "sources": SOURCE_CODES,
}
MAX_ITEMS = 10


def _b(text: str, action: str, field: str = "", value: str = "") -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=SearchCb(action=action, field=field, value=value).pack())


def _list(values: list[str], _: Translator, empty_key: str) -> str:
    return esc(", ".join(values)) if values else _(empty_key)


def settings_text(_: Translator, pref: SearchPreference) -> str:
    salary = _("searchset.any")
    if pref.salary_min:
        amount = f"{int(pref.salary_min):,}".replace(",", " ")
        salary = _("searchset.salary_value", amount=amount, period=_(f"searchset.period_{pref.salary_period or 'month'}"))
    sources = [_(f"searchset.source_{s}") for s in pref.sources] if pref.sources else [_("searchset.all_sources")]
    return "\n".join([
        _("searchset.title"),
        "",
        _("searchset.row_roles", value=_list(pref.target_roles, _, "searchset.from_cv")),
        _("searchset.row_cities", value=_list(pref.cities, _, "searchset.anywhere")),
        _("searchset.row_formats", value=", ".join(_(f"searchset.format_{f}") for f in pref.work_formats)
          or _("searchset.any")),
        _("searchset.row_employment", value=", ".join(_(f"searchset.emp_{t}") for t in pref.employment_types)
          or _("searchset.any")),
        _("searchset.row_salary", value=salary),
        _("searchset.row_exclusions", value=_list(pref.exclusions, _, "searchset.none")),
        _("searchset.row_sources", value=", ".join(sources)),
    ])


def settings_kb(_: Translator) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_b(_("searchset.btn_roles"), "edit", "roles"), _b(_("searchset.btn_cities"), "edit", "cities")],
        [_b(_("searchset.btn_formats"), "edit", "formats"), _b(_("searchset.btn_employment"), "edit", "employment")],
        [_b(_("searchset.btn_salary"), "edit", "salary"), _b(_("searchset.btn_exclusions"), "edit", "exclusions")],
        [_b(_("searchset.btn_sources"), "edit", "sources")],
        [InlineKeyboardButton(text=_("searchset.btn_search"), callback_data=JobsCb(action="cv").pack())],
        [InlineKeyboardButton(text=_("common.main_menu"), callback_data=NavCb(to="menu").pack())],
    ])


async def show_search_settings(
    target: Message | CallbackQuery, user: User, _: Translator, session: AsyncSession, state: FSMContext
) -> None:
    await state.set_state(None)
    pref = await get_preference(session, user.id, create=True)
    assert pref is not None
    await show(target, settings_text(_, pref), settings_kb(_))


SECTION_HANDLERS["search_settings"] = show_search_settings


@router.message(Command("search"))
async def cmd_search(message: Message, user: User, _: Translator, session: AsyncSession, state: FSMContext) -> None:
    await show_search_settings(message, user, _, session, state)


def _toggle_kb(_: Translator, field: str, selected: list[str]) -> InlineKeyboardMarkup:
    prefix = {"formats": "format", "employment": "emp", "sources": "source"}[field]
    rows = [[_b(("✅ " if v in selected else "▫️ ") + _(f"searchset.{prefix}_{v}"), "toggle", field, v)]
            for v in TOGGLE_FIELDS[field]]
    rows.append([_b(_("common.done"), "show")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _selected(pref: SearchPreference, field: str) -> list[str]:
    return list({"formats": pref.work_formats, "employment": pref.employment_types, "sources": pref.sources}[field])


def _set_selected(pref: SearchPreference, field: str, values: list[str]) -> None:
    ordered = [v for v in TOGGLE_FIELDS[field] if v in values]
    if field == "formats":
        pref.work_formats = ordered
    elif field == "employment":
        pref.employment_types = ordered
    else:
        pref.sources = ordered


@router.callback_query(SearchCb.filter())
async def settings_action(
    call: CallbackQuery, callback_data: SearchCb, user: User, _: Translator, session: AsyncSession, state: FSMContext
) -> None:
    pref = await get_preference(session, user.id, create=True)
    assert pref is not None
    action, field = callback_data.action, callback_data.field
    if action == "show":
        await call.answer()
        await show_search_settings(call, user, _, session, state)
    elif action == "edit" and field in TOGGLE_FIELDS:
        await call.answer()
        await show(call, _(f"searchset.ask_{field}"), _toggle_kb(_, field, _selected(pref, field)))
    elif action == "toggle" and field in TOGGLE_FIELDS and callback_data.value in TOGGLE_FIELDS[field]:
        values = _selected(pref, field)
        value = callback_data.value
        values = [v for v in values if v != value] if value in values else [*values, value]
        if field == "sources" and set(values) == set(SOURCE_CODES):
            values = []  # all selected = default "all sources"
        _set_selected(pref, field, values)
        await session.flush()
        await call.answer()
        await show(call, _(f"searchset.ask_{field}"), _toggle_kb(_, field, _selected(pref, field)))
    elif action == "edit" and field in TEXT_FIELDS:
        await call.answer()
        await state.set_state(SearchSettingsStates.waiting_value)
        await state.update_data(search_field=field)
        await show(call, _(f"searchset.ask_{field}"), InlineKeyboardMarkup(inline_keyboard=[
            [_b(_("searchset.btn_clear"), "clear", field)], [_b(_("common.back"), "show")]]))
    elif action == "clear" and field in TEXT_FIELDS:
        _clear(pref, field)
        await session.flush()
        await call.answer(_("common.saved"))
        await show_search_settings(call, user, _, session, state)
    else:
        await call.answer()


def _clear(pref: SearchPreference, field: str) -> None:
    if field == "roles":
        pref.target_roles = []
    elif field == "cities":
        pref.cities = []
    elif field == "exclusions":
        pref.exclusions = []
    elif field == "salary":
        pref.salary_min, pref.salary_period, pref.salary_currency = None, None, None


def split_items(text: str) -> list[str]:
    items = [re.sub(r"\s+", " ", x).strip(" .;") for x in re.split(r"[,;\n]| или | oder | or | або ", text)]
    out: list[str] = []
    for item in items:
        if item and len(item) <= 60 and item.lower() not in (o.lower() for o in out):
            out.append(item)
    return out[:MAX_ITEMS]


@router.message(StateFilter(SearchSettingsStates.waiting_value))
async def settings_value(
    message: Message, bot: Bot, user: User, _: Translator, session: AsyncSession, state: FSMContext
) -> None:
    field = (await state.get_data()).get("search_field")
    text = await get_text_input(message, bot, _, user.interface_language)
    if not text or field not in TEXT_FIELDS:
        return
    pref = await get_preference(session, user.id, create=True)
    assert pref is not None
    if field == "salary":
        parsed = parse_salary_input(text)
        if parsed is None:
            await message.answer(_("searchset.salary_invalid"))
            return
        pref.salary_min, pref.salary_period = parsed
        pref.salary_currency = "EUR"
    elif field == "roles":
        pref.target_roles = split_items(text)
    elif field == "cities":
        pref.cities = split_items(text)
    elif field == "exclusions":
        pref.exclusions = split_items(text)
    await session.flush()
    await audit(session, "search_settings.updated", user_id=user.id, entity_type="search_preference",
                entity_id=pref.id, field=field)
    await state.set_state(None)
    await message.answer(_("common.saved"))
    await message.answer(settings_text(_, pref), reply_markup=settings_kb(_))
