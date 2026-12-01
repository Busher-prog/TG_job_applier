"""Job search in the bot (MOCK_MODE job source): request → cards → save → cover letter; isolation."""

import pytest
from sqlalchemy import select

from app.bot.keyboards.callbacks import JobsCb
from app.database.models import User
from app.database.models.jobs import JobListing, JobMatch, SavedJob
from tests.bot_harness import BotHarness

pytestmark = pytest.mark.integration


@pytest.fixture
def harness(dispatcher, session_factory):  # type: ignore[no-untyped-def]
    dispatcher.storage.storage.clear()
    return BotHarness(dispatcher, user_id=951, language_code="ru")


async def _with_cv(harness, sample_pdf):  # type: ignore[no-untyped-def]
    await harness.send("/start")
    await harness.click("cns:agree")
    await harness.send_document(sample_pdf, "cv.pdf", "application/pdf")
    await harness.click("nav:menu")


async def test_search_save_and_letter(harness, session_factory, sample_pdf):  # type: ignore[no-untyped-def]
    await _with_cv(harness, sample_pdf)
    calls = await harness.click("m:find_jobs")
    assert "Какую работу ищем" in harness.texts(calls)[-1]
    assert JobsCb(action="cv").pack() in harness.buttons(calls).values()

    calls = await harness.send("content creator в Берлине")
    texts = harness.texts(calls)
    assert any("Нашёл вакансий" in t for t in texts)
    card = texts[-1]
    assert "Content Creator" in card and "Совпадение с CV" in card
    assert "Senior Backend Engineer" not in "\n".join(texts)     # other professions are filtered out
    buttons = harness.buttons(calls)
    assert any(v.startswith("https://jobs.example.com/") for v in buttons.values())

    save = next(v for k, v in buttons.items() if "Сохранить" in k)
    calls = await harness.click(save)
    assert "Сохранено ⭐" in harness.alerts(calls)
    async with session_factory() as s:
        saved = (await s.scalars(select(SavedJob))).all()
        assert len(saved) == 1
        match = await s.scalar(select(JobMatch).where(JobMatch.job_listing_id == saved[0].job_listing_id))
        assert match.shown_at is not None and match.score > 0

    calls = await harness.click("m:saved_jobs")
    assert "1/1" in harness.texts(calls)[-1]

    letter = next(v for k, v in buttons.items() if "Сопроводительное" in k)
    calls = await harness.click(letter)
    assert "Anna Berger" in harness.texts(calls)[-1]


async def test_free_text_search_and_new_jobs(harness, sample_pdf):  # type: ignore[no-untyped-def]
    await _with_cv(harness, sample_pdf)
    calls = await harness.send("найди мне работу content creator удалённо")
    texts = harness.texts(calls)
    assert any("Нашёл вакансий" in t for t in texts) and "Remote Media Co" in texts[-1]
    calls = await harness.click("m:new_jobs")
    assert "Новых вакансий" in harness.texts(calls)[-1]  # the only match was already shown


async def test_nothing_found(harness, sample_pdf):  # type: ignore[no-untyped-def]
    await _with_cv(harness, sample_pdf)
    await harness.click("m:find_jobs")
    calls = await harness.send("astronaut")
    assert "ничего не нашёл" in harness.texts(calls)[-1]


async def test_saving_foreign_listing_is_per_user(dispatcher, session_factory, sample_pdf):  # type: ignore[no-untyped-def]
    owner = BotHarness(dispatcher, user_id=961, language_code="en")
    await _with_cv(owner, sample_pdf)
    await owner.click("m:find_jobs")
    await owner.send("video editor")
    async with session_factory() as s:
        listing_id = await s.scalar(select(JobListing.id).limit(1))
    other = BotHarness(dispatcher, user_id=962, language_code="en")
    await other.send("/start")
    await other.click("cns:agree")
    await other.click(JobsCb(action="save", listing_id=listing_id).pack())
    async with session_factory() as s:
        users = {u.telegram_id: u.id for u in (await s.scalars(select(User))).all()}
        owners = {row.user_id for row in (await s.scalars(select(SavedJob))).all()}
    assert owners == {users[962]}  # saving only ever affects the caller's own list


async def test_search_settings_are_applied(harness, session_factory, sample_pdf):  # type: ignore[no-untyped-def]
    from app.bot.keyboards.callbacks import SearchCb
    from app.database.models.jobs import SearchPreference

    await _with_cv(harness, sample_pdf)
    calls = await harness.click("m:search_settings")
    assert "Настройки поиска" in harness.texts(calls)[-1]

    await harness.click(SearchCb(action="edit", field="roles").pack())
    await harness.send("Content Creator, Video Editor")
    await harness.click(SearchCb(action="edit", field="cities").pack())
    await harness.send("Berlin")
    await harness.click(SearchCb(action="edit", field="exclusions").pack())
    await harness.send("Social Media")
    await harness.click(SearchCb(action="edit", field="salary").pack())
    calls = await harness.send("сколько-то")
    assert "Не понял сумму" in harness.texts(calls)[-1]
    calls = await harness.send("2800")
    screen = harness.texts(calls)[-1]
    assert "Content Creator, Video Editor" in screen and "Berlin" in screen and "2 800 €" in screen
    calls = await harness.click(SearchCb(action="toggle", field="formats", value="onsite").pack())
    assert "✅ в офисе" in harness.buttons(calls)

    async with session_factory() as s:
        pref = await s.scalar(select(SearchPreference))
    assert pref.target_roles == ["Content Creator", "Video Editor"] and pref.work_formats == ["onsite"]
    assert pref.salary_period == "month" and pref.exclusions == ["Social Media"]

    calls = await harness.click(JobsCb(action="cv").pack())
    joined = "\n".join(harness.texts(calls))
    assert "С учётом твоих настроек поиска" in joined
    assert "Sunny Apps GmbH" in joined            # Content Creator, Berlin
    assert "Remote Media Co" not in joined         # excluded word + remote while only on-site is wanted
    assert "Clip Studio" not in joined             # Munich is not in the chosen cities

    calls = await harness.click(SearchCb(action="clear", field="cities").pack())
    assert "вся Австрия + удалённо" in harness.texts(calls)[-1]
