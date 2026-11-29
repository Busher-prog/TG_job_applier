"""Premium features: CV translation and LinkedIn profile texts."""

from __future__ import annotations

import logging

from aiogram import Router
from aiogram.enums import ChatAction
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.keyboards.callbacks import LinkedInCb, MenuCb, NavCb, ResumeOptCb, TranslateCb
from app.bot.middlewares.consent import ConsentRequiredMiddleware
from app.bot.utils import esc, show
from app.config import get_settings
from app.database.models import Resume, User
from app.database.models.enums import ResumeKind, ResumeStatus
from app.database.repositories.profiles import ProfileRepository
from app.database.repositories.resumes import ResumeRepository
from app.providers.llm import LLMError
from app.schemas.resume import ResumeDocument
from app.services.cv.facts import exp_id, profile_to_facts
from app.services.cv.generator import generate_resume
from app.services.cv.versions import RenderingError, create_generated_resume, current_version
from app.services.i18n import Translator
from app.services.linkedin import generate_linkedin
from app.services.payments.entitlements import PremiumFeature, has_access

logger = logging.getLogger(__name__)

router = Router(name="premium")
router.message.middleware(ConsentRequiredMiddleware())
router.callback_query.middleware(ConsentRequiredMiddleware())

CV_LANGUAGES: tuple[str, ...] = ("en", "de", "uk", "ru")


def premium_note(_: Translator) -> str:
    """Shown on premium screens while the paywall is off."""
    return "" if get_settings().paywall_enabled else "\n\n" + _("premium.free_during_test")


async def ensure_access(
    target: Message | CallbackQuery, user: User, _: Translator, session: AsyncSession, feature: PremiumFeature
) -> bool:
    if await has_access(session, user, feature):
        return True
    await show(target, _("premium.locked", feature=_(f"premium.feature_{feature.value}")), InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=_("menu.subscription"), callback_data=MenuCb(section="subscription").pack())],
            [InlineKeyboardButton(text=_("common.main_menu"), callback_data=NavCb(to="menu").pack())],
        ]))
    return False


def _need_cv_kb(_: Translator) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=_("resume.btn_upload"), callback_data=ResumeOptCb(option="upload").pack())],
        [InlineKeyboardButton(text=_("resume.btn_create"), callback_data=ResumeOptCb(option="create").pack())],
        [InlineKeyboardButton(text=_("common.main_menu"), callback_data=NavCb(to="menu").pack())],
    ])


def _lang_rows(make: object, exclude: str | None = None) -> list[list[InlineKeyboardButton]]:
    codes = [c for c in CV_LANGUAGES if c != exclude]
    buttons = [make(c) for c in codes]  # type: ignore[operator]
    return [buttons[i:i + 2] for i in range(0, len(buttons), 2)]


# ---------------------------------------------------------------- CV translation

async def _base_resume(session: AsyncSession, user: User, resume_id: int = 0) -> Resume | None:
    repo = ResumeRepository(session)
    if resume_id:
        return await repo.get_for_user(user.id, resume_id)
    resumes = [r for r in await repo.list_for_user(user.id) if r.status == ResumeStatus.READY.value]
    primary = [r for r in resumes if r.is_primary]
    return (primary or resumes or [None])[0]


async def start_translation(
    target: Message | CallbackQuery, user: User, _: Translator, session: AsyncSession, state: FSMContext,
    resume_id: int = 0,
) -> None:
    await state.set_state(None)
    if not await ensure_access(target, user, _, session, PremiumFeature.CV_TRANSLATION):
        return
    profile = await ProfileRepository(session).get_full(user.id)
    resume = await _base_resume(session, user, resume_id)
    if profile is None or not profile.full_name or resume is None:
        await show(target, _("translate.need_cv"), _need_cv_kb(_))
        return
    rid = resume.id

    def make(code: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=_(f"languages.{code}"),
                                    callback_data=TranslateCb(action="lang", resume_id=rid, value=code).pack())

    rows = _lang_rows(make, exclude=resume.document_language)
    rows.append([InlineKeyboardButton(text=_("common.main_menu"), callback_data=NavCb(to="menu").pack())])
    await show(target, _("translate.choose_language", title=esc(resume.title)) + premium_note(_),
               InlineKeyboardMarkup(inline_keyboard=rows))


@router.message(Command("translate"))
async def cmd_translate(message: Message, user: User, _: Translator, session: AsyncSession, state: FSMContext) -> None:
    await start_translation(message, user, _, session, state)


@router.callback_query(TranslateCb.filter())
async def translate_action(
    call: CallbackQuery, callback_data: TranslateCb, user: User, _: Translator, session: AsyncSession,
    state: FSMContext,
) -> None:
    from app.bot.handlers.cv_preview import send_preview

    message = call.message
    if not isinstance(message, Message):
        await call.answer()
        return
    if callback_data.action == "pick":
        await call.answer()
        await start_translation(call, user, _, session, state, callback_data.resume_id)
        return
    language = callback_data.value
    if callback_data.action != "lang" or language not in CV_LANGUAGES:
        await call.answer()
        return
    if not await has_access(session, user, PremiumFeature.CV_TRANSLATION):
        await call.answer()
        await ensure_access(call, user, _, session, PremiumFeature.CV_TRANSLATION)
        return
    base = await _base_resume(session, user, callback_data.resume_id)
    profile = await ProfileRepository(session).get_full(user.id)
    if base is None or profile is None:
        await call.answer(_("common.not_found"), show_alert=True)
        return
    await call.answer()
    version = await current_version(session, base)
    base_doc = ResumeDocument.model_validate(version.content) if version else None
    target_roles = base_doc.target_roles if base_doc else list(profile.target_roles or [])
    status = await message.answer(_("translate.working", language=_(f"languages.{language}")))
    await message.bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_DOCUMENT)  # type: ignore[union-attr]
    extra = (base.analysis or {}).get("extra_facts")
    try:
        doc, plan = await generate_resume(
            profile_to_facts(profile), target_roles=target_roles, language=language,
            template=base_doc.template if base_doc else (base.template_code or "classic_ats"),
            page_limit=base_doc.page_limit if base_doc else None, extra=extra,
            instructions=[f"Translate and adapt the CV for the {language} job market."],
        )
        if base_doc is not None:
            doc.candidate = base_doc.candidate
            doc.section_order = [s for s in base_doc.section_order if doc.has_content(s)] or doc.section_order
        result = await create_generated_resume(
            session, user.id, doc, kind=ResumeKind.GENERATED.value, plan=plan,
            meta={"extra_facts": extra, "source": "translation", "translated_from": base.id},
            parent_resume_id=base.id,
        )
    except (ValidationError, LLMError, RenderingError) as exc:
        logger.warning("cv translation failed: %s", type(exc).__name__)
        await status.edit_text(_("builder.generation_failed"))
        return
    try:
        await status.delete()
    except Exception:  # pragma: no cover
        pass
    await send_preview(message, _, state, result.resume, result.version, result.render, first=True)


# ---------------------------------------------------------------- LinkedIn

async def start_linkedin(
    target: Message | CallbackQuery, user: User, _: Translator, session: AsyncSession, state: FSMContext
) -> None:
    await state.set_state(None)
    if not await ensure_access(target, user, _, session, PremiumFeature.LINKEDIN_PROFILE):
        return
    profile = await ProfileRepository(session).get_full(user.id)
    if profile is None or not profile.full_name or not (profile.experiences or profile.skills):
        await show(target, _("linkedin.need_cv"), _need_cv_kb(_))
        return

    def make(code: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=_(f"languages.{code}"), callback_data=LinkedInCb(action="lang", value=code).pack())

    rows = _lang_rows(make)
    rows.append([InlineKeyboardButton(text=_("common.main_menu"), callback_data=NavCb(to="menu").pack())])
    await show(target, _("linkedin.choose_language") + premium_note(_), InlineKeyboardMarkup(inline_keyboard=rows))


@router.message(Command("linkedin"))
async def cmd_linkedin(message: Message, user: User, _: Translator, session: AsyncSession, state: FSMContext) -> None:
    await start_linkedin(message, user, _, session, state)


@router.callback_query(LinkedInCb.filter())
async def linkedin_action(
    call: CallbackQuery, callback_data: LinkedInCb, user: User, _: Translator, session: AsyncSession
) -> None:
    message = call.message
    language = callback_data.value
    if not isinstance(message, Message) or language not in CV_LANGUAGES:
        await call.answer()
        return
    if not await has_access(session, user, PremiumFeature.LINKEDIN_PROFILE):
        await call.answer()
        await ensure_access(call, user, _, session, PremiumFeature.LINKEDIN_PROFILE)
        return
    profile = await ProfileRepository(session).get_full(user.id)
    if profile is None:
        await call.answer(_("common.not_found"), show_alert=True)
        return
    await call.answer()
    status = await message.answer(_("linkedin.working"))
    await message.bot.send_chat_action(message.chat.id, ChatAction.TYPING)  # type: ignore[union-attr]
    facts = profile_to_facts(profile)
    try:
        result = await generate_linkedin(facts, language=language, ui_language=user.interface_language,
                                         target_roles=list(profile.target_roles or []))
    except (LLMError, ValidationError) as exc:
        logger.warning("linkedin generation failed: %s", type(exc).__name__)
        await status.edit_text(_("linkedin.failed"))
        return
    try:
        await status.delete()
    except Exception:  # pragma: no cover
        pass
    # Each block is a separate message so it can be copied with one long-press.
    if result.headline:
        await message.answer(_("linkedin.headline") + "\n\n" + esc(result.headline))
    if result.about:
        await message.answer(_("linkedin.about") + "\n\n" + esc(result.about)[:3800])
    titles = {exp_id(i): f"{e.job_title} — {e.company}" for i, e in enumerate(facts.experience)}
    blocks = [f"<b>{esc(titles.get(e.id, ''))}</b>\n{esc(e.description)}" for e in result.experience]
    if blocks:
        await message.answer((_("linkedin.experience") + "\n\n" + "\n\n".join(blocks))[:4000])
    if result.top_skills:
        await message.answer(_("linkedin.skills") + "\n\n" + esc(", ".join(result.top_skills)))
    footer = [f"• {esc(t)}" for t in result.tips]
    again = [[InlineKeyboardButton(text=_("linkedin.btn_again"), callback_data=LinkedInCb(action="lang", value=language).pack())],
             [InlineKeyboardButton(text=_("common.main_menu"), callback_data=NavCb(to="menu").pack())]]
    await message.answer(
        (_("linkedin.tips") + "\n" + "\n".join(footer) if footer else _("linkedin.done")),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=again),
    )


__all__ = ["router", "start_translation", "start_linkedin", "ensure_access", "premium_note"]
