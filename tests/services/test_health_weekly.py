"""The owner's weekly health summary: its text, when it is due, and the
scheduled send (made-up data only)."""

from datetime import datetime
from unittest.mock import AsyncMock

import pytest
import pytz
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_health_diary import TZ, add, db, diary  # noqa: F401
from test_health_handlers import L10N, app  # noqa: F401

import bot.services.health_weekly as weekly
from bot.config import config
from bot.context import AppContext, clear_context, set_context
from bot.database.models import User
from bot.lexicon import get_l10n
from bot.services.health_morning import MorningExercise
from bot.services.health_weekly import WeeklySummary, is_due

SUNDAY = "2026-12-20"


async def _week(db) -> None:  # noqa: F811
    # The week before: the starting points.
    await add(db, "2026-12-10 18:00", "жим 55 3х8")
    await add(db, "2026-12-10 18:10", "подтягивания 3х6")
    await add(db, "2026-12-11 18:00", "тяга 40 3х10")
    # The week of 14.12–20.12 (Mon–Sun).
    await add(db, "2026-12-15 18:00", "жим 57.5 3х8")
    await add(db, "2026-12-15 18:10", "подтягивания 3х8")
    await add(db, "2026-12-15 18:20", "тяга 40 3х10")
    await add(db, "2026-12-18 18:00", "жим 60 3х8")
    await add(db, "2026-12-18 18:10", "присед 80 5х5")
    await add(db, "2026-12-15 08:00", "спал с 23 до 7")
    await add(db, "2026-12-16 08:00", "спал с 0 до 7")
    await add(db, "2026-12-16 12:00", "2 стакана воды")
    await add(db, "2026-12-18 13:00", "гречка")
    for day in ("2026-12-15", "2026-12-16", "2026-12-18"):
        await MorningExercise(await diary(db, f"{day} 07:30")).mark(L10N)


async def test_summary_of_a_week(db) -> None:  # noqa: F811
    await _week(db)
    text = await WeeklySummary(await diary(db, f"{SUNDAY} 20:00")).text(L10N)
    for part in (
        "Итог недели 14.12–20.12",
        "🤸 Зарядка: 3 из 7 дней",
        "🏋️ Зал: 2 тренировки",
        "жим: 55 кг → 60 кг",
        "подтягивания: ×6 → ×8",
        "тяга: 40 кг (=)",
        "присед: 80 кг (впервые)",
        "😴 В среднем 7 ч 30 мин за ночь (2 ночи)",
        "💧 Вода: в среднем стаканов в день 2.0 (1 из 7 дней с записями)",
        "🍽 Еда: 1 запись, 1 из 7 дней",
        "Без записей: пн 14.12, чт 17.12, сб 19.12, вс 20.12",
        "→ Чаще всего записано: зарядка (3 из 7), реже всего: вода (1 из 7); рабочий вес вырос: 2 упражнения.",
    ):
        assert part in text, part
    # Weights that moved come first, then the unchanged, then the new ones.
    assert text.index("жим:") < text.index("тяга:") < text.index("присед:")


async def test_an_empty_week_says_nothing(db) -> None:  # noqa: F811
    await add(db, "2026-12-01 12:00", "гречка")  # long before
    assert await WeeklySummary(await diary(db, f"{SUNDAY} 20:00")).text(L10N) is None


async def test_assisted_machine_less_help_is_progress(db) -> None:  # noqa: F811
    await add(db, "2026-12-11 18:00", "гравитрон -30 3х8")
    await add(db, "2026-12-16 18:00", "гравитрон -20 3х8")
    text = await WeeklySummary(await diary(db, f"{SUNDAY} 20:00")).text(L10N)
    assert "гравитрон: помощь 30 кг → помощь 20 кг" in text
    assert "рабочий вес вырос: 1 упражнение" in text


@pytest.mark.parametrize("lang", ["ru", "en", "es", "pt"])
async def test_summary_renders_in_every_language(db, lang) -> None:  # noqa: F811
    await _week(db)
    text = await WeeklySummary(await diary(db, f"{SUNDAY} 20:00")).text(get_l10n(lang))
    assert "{" not in text and len(text) <= 4096


def _at(local: str) -> datetime:
    return pytz.timezone(TZ).localize(datetime.fromisoformat(local))


@pytest.fixture
def slot(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_ID", 1)
    monkeypatch.setattr(config, "HEALTH_SUMMARY_WEEKDAY", 6)
    monkeypatch.setattr(config, "HEALTH_SUMMARY_TIME", "20:00")


def test_due_on_its_weekday_after_its_time_once(slot, monkeypatch) -> None:
    assert not is_due(_at("2026-12-20 19:59"), None)
    assert is_due(_at("2026-12-20 20:00"), None)
    assert is_due(_at("2026-12-20 23:30"), "2026-12-13")  # a restart over 20:00 loses nothing
    assert not is_due(_at("2026-12-20 20:01"), "2026-12-20")
    assert not is_due(_at("2026-12-19 20:00"), None)
    monkeypatch.setattr(config, "HEALTH_SUMMARY_TIME", "")
    assert not is_due(_at("2026-12-20 20:00"), None)


async def test_the_job_sends_once_to_the_owner(db, slot) -> None:  # noqa: F811
    await _week(db)
    bot = AsyncMock()
    set_context(AppContext(bot=bot, session_pool=async_sessionmaker(db.bind, expire_on_commit=False), scheduler=None))
    try:
        await weekly.process_health_summary(_at("2026-12-20 19:59"))
        assert bot.send_message.await_count == 0
        await weekly.process_health_summary(_at("2026-12-20 20:00"))
        await weekly.process_health_summary(_at("2026-12-20 20:01"))
    finally:
        clear_context()
    bot.send_message.assert_awaited_once()
    kwargs = bot.send_message.await_args.kwargs
    assert kwargs["chat_id"] == 1 and "жим: 55 кг → 60 кг" in kwargs["text"]
    await db.refresh(await db.get(User, 1))
    assert (await db.get(User, 1)).last_health_summary_date == SUNDAY


async def test_a_failed_send_is_retried_next_minute(db, slot) -> None:  # noqa: F811
    await _week(db)
    bot = AsyncMock()
    bot.send_message.side_effect = [RuntimeError("network"), None]
    set_context(AppContext(bot=bot, session_pool=async_sessionmaker(db.bind, expire_on_commit=False), scheduler=None))
    try:
        await weekly.process_health_summary(_at("2026-12-20 20:00"))
        await weekly.process_health_summary(_at("2026-12-20 20:01"))
        await weekly.process_health_summary(_at("2026-12-20 20:02"))
    finally:
        clear_context()
    assert bot.send_message.await_count == 2


async def test_summary_button_on_the_week_screen(app) -> None:  # noqa: F811
    await app.text("/health жим 60 3х8")
    await app.tap("hd:week")
    [summary] = [data for data in app.buttons() if data.startswith("hd:sum:")]
    assert "Итог недели" in await app.tap(summary)
    assert any(data.startswith("hd:week:") for data in app.buttons())

