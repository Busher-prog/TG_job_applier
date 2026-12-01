"""Job search: free-form request (text / voice) or "by my CV" → ranked vacancies → save / cover letter / open."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from urllib.parse import urlencode

from aiogram import Bot, Router
from aiogram.enums import ChatAction
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.handlers.menu import SECTION_HANDLERS
from app.bot.keyboards.callbacks import JobsCb, MenuCb, NavCb
from app.bot.middlewares.consent import ConsentRequiredMiddleware
from app.bot.states import JobSearchStates
from app.bot.utils import esc, get_text_input, show
from app.database.models import User
from app.database.models.jobs import JobListing, JobMatch, SavedJob
from app.database.repositories.profiles import ProfileRepository
from app.providers.job_sources import get_job_sources
from app.providers.job_sources.ats import ATS_KINDS
from app.schemas.cv import ParsedCV
from app.schemas.jobs import JobQuery
from app.services.cv.facts import profile_to_facts
from app.services.i18n import Translator
from app.services.jobs.filters import filters_from, get_preference
from app.services.jobs.query import build_query, expand_places, home_places
from app.services.jobs.search import search_jobs

logger = logging.getLogger(__name__)

router = Router(name="jobs")
router.message.middleware(ConsentRequiredMiddleware())
router.callback_query.middleware(ConsentRequiredMiddleware())

EXCERPT_CHARS = 450
FEED_NAMES = {"karriere_at": "karriere.at", "jobs_at": "jobs.at", "arbeitnow": "Arbeitnow", "mock": "Demo"}


def _btn(text: str, cb: JobsCb | NavCb) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=cb.pack())


async def _facts(session: AsyncSession, user: User) -> tuple[ParsedCV | None, list[str], list[str]]:
    """CV facts (None without a usable CV), target roles, and the candidate's home city / country."""
    profile = await ProfileRepository(session).get_full(user.id)
    if profile is None:
        return None, [], []
    facts = profile_to_facts(profile)
    has_data = facts.experience or facts.education or facts.skills.all() or facts.headline
    home = home_places(profile.city, profile.country)
    return (facts if has_data else None), list(profile.target_roles or []), home


# --- entry points ------------------------------------------------------------------------------------

async def start_job_search(
    target: Message | CallbackQuery, user: User, _: Translator, session: AsyncSession, state: FSMContext
) -> None:
    facts, _roles, _home = await _facts(session, user)
    await state.set_state(JobSearchStates.waiting_query)
    rows = []
    if facts is not None:
        rows.append([_btn(_("jobs.btn_by_cv"), JobsCb(action="cv"))])
    rows.append([_btn(_("menu.saved_jobs"), JobsCb(action="saved")),
                 InlineKeyboardButton(text=_("menu.search_settings"),
                                      callback_data=MenuCb(section="search_settings").pack())])
    rows.append([_btn(_("common.main_menu"), NavCb(to="menu"))])
    await show(target, _("jobs.ask_query"), InlineKeyboardMarkup(inline_keyboard=rows))


async def new_jobs(
    target: Message | CallbackQuery, user: User, _: Translator, session: AsyncSession, state: FSMContext
) -> None:
    data = await state.get_data()
    message = target.message if isinstance(target, CallbackQuery) else target
    assert isinstance(message, Message)
    facts, _roles, _home = await _facts(session, user)
    if not data.get("job_query") and facts is None:
        await start_job_search(target, user, _, session, state)
        return
    await run_search(message, user, _, session, state, data.get("job_query") or "", only_new=True)


async def saved_jobs(
    target: Message | CallbackQuery, user: User, _: Translator, session: AsyncSession, state: FSMContext
) -> None:
    await state.set_state(None)
    ids = list((await session.scalars(
        select(SavedJob.job_listing_id).where(SavedJob.user_id == user.id).order_by(SavedJob.id.desc()).limit(50)
    )).all())
    if not ids:
        await show(target, _("jobs.saved_empty"), InlineKeyboardMarkup(inline_keyboard=[
            [_btn(_("jobs.btn_new_search"), JobsCb(action="new"))],
            [_btn(_("common.main_menu"), NavCb(to="menu"))]]))
        return
    await state.update_data(job_results=ids)
    await _send_card(target, user, _, session, state, 0, edit=True)


SECTION_HANDLERS.update({"find_jobs": start_job_search, "new_jobs": new_jobs, "saved_jobs": saved_jobs})


@router.message(StateFilter(JobSearchStates.waiting_query))
async def query_received(
    message: Message, bot: Bot, user: User, _: Translator, session: AsyncSession, state: FSMContext
) -> None:
    text = await get_text_input(message, bot, _, user.interface_language)
    if not text:
        if not (message.voice or message.audio):
            await message.answer(_("jobs.ask_query"))
        return
    await run_search(message, user, _, session, state, text)


async def run_search(
    message: Message, user: User, _: Translator, session: AsyncSession, state: FSMContext, text: str,
    *, only_new: bool = False,
) -> None:
    await state.set_state(None)
    facts, roles, home = await _facts(session, user)
    if not text.strip() and facts is None:
        await start_job_search(message, user, _, session, state)
        return
    status = await message.answer(_("jobs.searching"))
    await message.bot.send_chat_action(message.chat.id, ChatAction.TYPING)  # type: ignore[union-attr]
    pref = await get_preference(session, user.id)
    filters = filters_from(pref)
    query = await build_query(text, facts, ui_language=user.interface_language,
                              target_roles=(pref.target_roles if pref and pref.target_roles else roles))
    if not query.locations and pref and pref.cities:
        query = query.model_copy(update={"locations": expand_places(pref.cities)})
    if filters.remote_only:
        query = query.model_copy(update={"remote_only": True})
    sources = get_job_sources(pref.sources if pref and pref.sources else None)
    outcome = await search_jobs(session, user, facts, query, ui_language=user.interface_language, home=home,
                                sources=sources, filters=filters)
    jobs = [j for j in outcome.jobs if j.is_new] if only_new else outcome.jobs
    summary = esc(query.summary or ", ".join(query.titles[:3]))
    await state.update_data(job_query=text, job_results=[j.listing_id for j in jobs])
    linkedin = InlineKeyboardButton(text=_("jobs.btn_linkedin"), url=linkedin_search_url(query))
    retry_kb = InlineKeyboardMarkup(inline_keyboard=[
        [_btn(_("jobs.btn_new_search"), JobsCb(action="new")),
         InlineKeyboardButton(text=_("menu.search_settings"), callback_data=MenuCb(section="search_settings").pack())],
        [linkedin],
        [_btn(_("common.main_menu"), NavCb(to="menu"))]])
    if not jobs:
        key = "jobs.no_new" if only_new and outcome.jobs else "jobs.not_found"
        await status.edit_text(_(key, query=summary), reply_markup=retry_kb)
        return
    note = _("jobs.sources_failed", count=len(outcome.sources_failed)) if outcome.sources_failed else ""
    if filters.active or (pref and (pref.cities or pref.sources)):
        note += "\n" + _("jobs.with_settings")
    await status.edit_text(_("jobs.found", total=outcome.total_found, shown=len(jobs), query=summary) + note,
                           reply_markup=InlineKeyboardMarkup(inline_keyboard=[[linkedin]]),
                           disable_web_page_preview=True)
    await _send_card(message, user, _, session, state, 0, edit=False)


def linkedin_search_url(query: JobQuery) -> str:
    """A LinkedIn job search link with the same request (LinkedIn is opened by the user, not scraped)."""
    params = {"keywords": (query.titles or [""])[0]}
    places = [p for p in query.locations if p not in ("europe", "emea")]
    params["location"] = places[0].title() if places else "Austria"
    if query.remote_only:
        params["f_WT"] = "2"
    return "https://www.linkedin.com/jobs/search/?" + urlencode(params)


# --- cards ---------------------------------------------------------------------------------------------

def _source_label(_: Translator, source: str) -> str:
    kind = source.split(":", 1)[0]
    if kind in ATS_KINDS:
        return _("jobs.source_company", ats=kind.capitalize().replace("Smartrecruiters", "SmartRecruiters"))
    return FEED_NAMES.get(kind, kind)


def _salary(job: JobListing) -> str | None:
    if not job.salary_min and not job.salary_max:
        return None

    def fmt(v: object) -> str:
        return f"{int(float(v)):,}".replace(",", " ")  # type: ignore[arg-type]

    span = "–".join(fmt(v) for v in (job.salary_min, job.salary_max) if v)
    return " ".join(x for x in (span, job.salary_currency or "", f"/ {job.salary_period}" if job.salary_period else "") if x)


def _excerpt(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= EXCERPT_CHARS else text[:EXCERPT_CHARS].rsplit(" ", 1)[0] + "…"


def card_text(_: Translator, job: JobListing, match: JobMatch | None, pos: int, total: int) -> str:
    lines = [f"<b>{pos + 1}/{total} · {esc(job.title)}</b>", f"🏢 {esc(job.company)}"]
    place = job.location or ""
    if job.work_format == "remote" and "remote" not in place.lower():
        place = (place + " · " if place else "") + _("jobs.remote")
    if place:
        lines.append(f"📍 {esc(place)}")
    if salary := _salary(job):
        lines.append(f"💰 {esc(salary)}")
    if match is not None:
        lines.append(_("jobs.match", score=match.score, category=_("jobs.cat_" + match.category)))
        lines += [f"✅ {esc(r)}" for r in match.reasons[:3]]
        lines += [f"⚠️ {esc(m)}" for m in match.missing_requirements[:3]]
    if job.description:
        lines += ["", f"<i>{esc(_excerpt(job.description))}</i>"]
    meta = [_source_label(_, job.source)]
    if job.published_at:
        meta.append(job.published_at.strftime("%d.%m.%Y"))
    lines += ["", "· ".join(meta)]
    return "\n".join(lines)


async def _send_card(
    target: Message | CallbackQuery, user: User, _: Translator, session: AsyncSession, state: FSMContext,
    pos: int, *, edit: bool = True,
) -> None:
    ids: list[int] = (await state.get_data()).get("job_results") or []
    if not ids:
        await show(target, _("common.not_found"), InlineKeyboardMarkup(inline_keyboard=[
            [_btn(_("jobs.btn_new_search"), JobsCb(action="new"))]]))
        return
    pos = max(0, min(pos, len(ids) - 1))
    job = await session.get(JobListing, ids[pos])
    if job is None:
        await show(target, _("common.not_found"), None)
        return
    match = await session.scalar(select(JobMatch).where(JobMatch.user_id == user.id, JobMatch.job_listing_id == job.id))
    if match is not None and match.shown_at is None:
        match.shown_at = datetime.now(UTC)
    saved = await session.scalar(select(SavedJob.id).where(SavedJob.user_id == user.id, SavedJob.job_listing_id == job.id))
    rows = [[InlineKeyboardButton(text=_("jobs.btn_open"), url=job.application_url or job.original_url)],
            [_btn(_("jobs.btn_letter"), JobsCb(action="letter", listing_id=job.id, pos=pos)),
             _btn(_("jobs.btn_saved") if saved else _("jobs.btn_save"), JobsCb(action="save", listing_id=job.id, pos=pos))]]
    nav = []
    if pos > 0:
        nav.append(_btn("◀️", JobsCb(action="card", pos=pos - 1)))
    if pos < len(ids) - 1:
        nav.append(_btn("▶️", JobsCb(action="card", pos=pos + 1)))
    if nav:
        rows.append(nav)
    rows.append([_btn(_("jobs.btn_new_search"), JobsCb(action="new")), _btn(_("common.main_menu"), NavCb(to="menu"))])
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    text = card_text(_, job, match, pos, len(ids))
    if isinstance(target, CallbackQuery) and edit:
        await show(target, text, markup)
    else:
        message = target.message if isinstance(target, CallbackQuery) else target
        await message.answer(text, reply_markup=markup, disable_web_page_preview=True)  # type: ignore[union-attr]


@router.callback_query(JobsCb.filter())
async def jobs_action(
    call: CallbackQuery, callback_data: JobsCb, user: User, _: Translator, session: AsyncSession, state: FSMContext
) -> None:
    action = callback_data.action
    if action == "cv":
        await call.answer()
        assert isinstance(call.message, Message)
        await run_search(call.message, user, _, session, state, "")
    elif action == "new":
        await call.answer()
        await start_job_search(call, user, _, session, state)
    elif action == "saved":
        await call.answer()
        await saved_jobs(call, user, _, session, state)
    elif action == "card":
        await call.answer()
        await _send_card(call, user, _, session, state, callback_data.pos)
    elif action == "save":
        job = await session.get(JobListing, callback_data.listing_id)
        if job is None:
            await call.answer(_("common.not_found"))
            return
        removed = (await session.execute(delete(SavedJob).where(
            SavedJob.user_id == user.id, SavedJob.job_listing_id == job.id))).rowcount
        if not removed:
            session.add(SavedJob(user_id=user.id, job_listing_id=job.id))
            await session.flush()
        await call.answer(_("jobs.unsaved") if removed else _("jobs.saved"))
        await _send_card(call, user, _, session, state, callback_data.pos)
    elif action == "letter":
        job = await session.get(JobListing, callback_data.listing_id)
        await call.answer()
        if job is None:
            return
        from app.bot.handlers.cover_letter import start_cover_letter

        vacancy = f"{job.title}\n{job.company}" + (f", {job.location}" if job.location else "")
        vacancy += "\n\n" + (job.description or "") + f"\n\n{job.original_url}"
        await state.update_data(letter_id=None)
        await start_cover_letter(call, user, _, session, state, vacancy_text=vacancy)
    else:
        await call.answer()
