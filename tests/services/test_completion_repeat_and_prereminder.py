"""Tests for completion-based recurrence (repeat_after_completion) and
advance pre-reminders (remind_before_minutes) across parser, DB soft-migration,
scheduler, handlers, and ICS export."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.database.dao.habit_event import HabitEventDAO
from bot.database.dao.reminder import ReminderDAO
from bot.database.engine import Base, create_engine, dispose_engine, init_db
from bot.database.models import Reminder, User
from bot.handlers import reminders_completion, reminders_repeat
from bot.lexicon import get_l10n
from bot.services.ics_feed import build_ics_calendar
from bot.services.parser import InputParser, extract_completion_repeat, extract_remind_before
from bot.services.scheduler import SchedulerService
from bot.utils.time_ext import next_occurrence_after_completion_utc


@pytest.mark.parametrize(
    ("phrase", "expected_minutes"),
    [
        ("созвон завтра в 15:00 за 15 мин", 15),
        ("встреча в 14:00 за полчаса", 30),
        ("встреча в 14:00 за час", 60),
        ("встреча в 14:00 напомни за 1 день", 1440),
        ("meeting tomorrow at 15:00 30 min before", 30),
        ("dentist tomorrow at 10:00 an hour before", 60),
        ("reunión mañana a las 15:00 15 min antes", 15),
        ("reunião amanhã às 15:00 1 hora antes", 60),
        ("купить молоко за 100 рублей завтра в 10:00", None),
    ],
)
def test_extract_remind_before_phrases(phrase: str, expected_minutes: int | None) -> None:
    cleaned, minutes = extract_remind_before(phrase)
    assert minutes == expected_minutes
    if expected_minutes is not None:
        assert len(cleaned) < len(phrase)


@pytest.mark.parametrize(
    ("phrase", "clean"),
    [
        ("отправить отчет за 2 часа завтра в 10:00", "отправить отчет за 2 часа"),
        ("позвонить маме за час до поезда завтра в 18:00", "позвонить маме за час до поезда"),
        ("завтра в 18:00 позвонить маме за час до поезда", "позвонить маме за час до поезда"),
        ("Buy a gift 2 days before her birthday tomorrow at 10:00", "Buy a gift 2 days before her birthday"),
        ("пробежать 5 км за 30 минут завтра в 7:00", "пробежать 5 км за 30 минут"),
        ("llamar 15 min antes de comer mañana a las 15:00", "llamar 15 min antes de comer"),
    ],
)
async def test_ordinary_words_are_not_taken_for_advance_notice(phrase: str, clean: str) -> None:
    parsed = await InputParser().parse(phrase, "Europe/Moscow", "ru")
    assert parsed.clean_text == clean
    assert parsed.remind_before_minutes is None
    assert parsed.parsed_datetime is not None


@pytest.mark.parametrize(
    ("phrase", "clean", "minutes"),
    [
        ("напомни за 2 дня оплатить аренду 25 декабря", "оплатить аренду", 2880),
        ("remind me 30 min before the meeting tomorrow at 15:00", "the meeting", 30),
        ("встреча завтра в 9 утра за полчаса #работа", "встреча #работа", 30),
        ("встреча в 14:00 завтра за час", "встреча", 60),
    ],
)
async def test_explicit_advance_notice_is_still_understood(phrase: str, clean: str, minutes: int) -> None:
    parsed = await InputParser().parse(phrase, "Europe/Moscow", "ru")
    assert (parsed.clean_text, parsed.remind_before_minutes) == (clean, minutes)


@pytest.mark.parametrize(
    ("phrase", "expected_rrule"),
    [
        ("сменить фильтр через 30 дней после выполнения", "FREQ=DAILY;INTERVAL=30"),
        ("полить орхидею каждые 10 дней после выполнения", "FREQ=DAILY;INTERVAL=10"),
        ("change filter every 14 days after completion", "FREQ=DAILY;INTERVAL=14"),
        ("cambiar filtro cada 2 semanas tras completar", "FREQ=WEEKLY;INTERVAL=2"),
        ("trocar filtro a cada 14 dias após concluir", "FREQ=DAILY;INTERVAL=14"),
    ],
)
def test_extract_completion_repeat_phrases(phrase: str, expected_rrule: str) -> None:
    cleaned, rrule, after_done = extract_completion_repeat(phrase)
    assert rrule == expected_rrule
    assert after_done is True
    assert cleaned


async def test_parser_combines_prereminder_and_completion_repeat() -> None:
    parser = InputParser()
    parsed = await parser.parse("сменить фильтр завтра в 10:00 за 15 мин каждые 30 дней после выполнения", "UTC", "ru")
    assert parsed.parsed_datetime is not None
    assert parsed.remind_before_minutes == 15
    assert parsed.rrule_string == "FREQ=DAILY;INTERVAL=30"
    assert parsed.repeat_after_completion is True
    assert "сменить фильтр" in parsed.clean_text


def test_next_occurrence_after_completion_uses_completion_date_and_keeps_clock_time() -> None:
    # Due May 1 at 09:00 UTC, completed late on May 5 at 20:30 UTC, every 14 days -> May 19 at 09:00 UTC
    base_due = datetime(2026, 5, 1, 9, 0, 0)
    completed = datetime(2026, 5, 5, 20, 30, 0)
    nxt = next_occurrence_after_completion_utc("FREQ=DAILY;INTERVAL=14", base_due, "UTC", completed)
    assert nxt == datetime(2026, 5, 19, 9, 0, 0)

    # Completed early on May 5 at 07:00 UTC (same day, before 09:00) -> still May 19 at 09:00 UTC
    early_completed = datetime(2026, 5, 5, 7, 0, 0)
    nxt_early = next_occurrence_after_completion_utc("FREQ=DAILY;INTERVAL=14", base_due, "UTC", early_completed)
    assert nxt_early == datetime(2026, 5, 19, 9, 0, 0)


async def test_completion_based_reminder_does_not_advance_on_fire_but_advances_on_done() -> None:
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)

        due = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) - timedelta(days=3)
        async with maker() as session:
            user = User(id=10, timezone="UTC", language="en")
            session.add(user)
            await session.flush()
            dao = ReminderDAO(session)
            r = await dao.create_reminder(
                user_id=10,
                text="Replace water filter",
                execution_time=due,
                is_recurring=True,
                rrule_string="FREQ=DAILY;INTERVAL=30",
                repeat_after_completion=True,
                remind_before_minutes=15,
            )
            await session.commit()
            rid = r.id

        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=101))
        )
        apscheduler = SimpleNamespace(add_job=Mock(), remove_job=Mock(), get_job=Mock(return_value=None), get_jobs=Mock(return_value=[]))
        svc = SchedulerService(apscheduler, bot, maker)

        # Firing must NOT advance execution_time for repeat_after_completion=True.
        await svc._execute_reminder(rid)
        async with maker() as session:
            refreshed = await ReminderDAO(session).get_by_id(rid)
            assert refreshed.execution_time == due
            assert refreshed.last_fired_at is not None

        # Marking Done advances execution_time to ~30 days from today and schedules main + pre job.
        async with maker() as session:
            user = await session.get(User, 10)
            dao = ReminderDAO(session)
            cb = SimpleNamespace(
                data=f"done_task_{rid}",
                message=SimpleNamespace(
                    text="🔔 Reminder: Replace water filter",
                    caption=None,
                    edit_text=AsyncMock(),
                    edit_reply_markup=AsyncMock(),
                ),
                from_user=SimpleNamespace(id=10),
                answer=AsyncMock(),
            )
            await reminders_completion.callback_task_done(
                cb, dao, HabitEventDAO(session), svc, user, get_l10n("en")
            )
            updated = await dao.get_by_id(rid)
            assert updated.status == "pending"
            assert updated.execution_time > datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=28)
            assert updated.last_fired_at is None
            assert updated.pre_reminded_for_time is None
            scheduled_ids = [call.kwargs.get("id") for call in apscheduler.add_job.call_args_list]
            assert str(rid) in scheduled_ids
            assert f"pre_{rid}" in scheduled_ids
    finally:
        await engine.dispose()


async def test_pre_reminder_fires_once_and_ics_includes_valarm() -> None:
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)

        future_due = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) + timedelta(minutes=15)
        async with maker() as session:
            user = User(id=20, timezone="UTC", language="en")
            session.add(user)
            await session.flush()
            r = Reminder(
                user_id=20,
                reminder_text="Team standup",
                execution_time=future_due,
                is_recurring=True,
                rrule_string="FREQ=DAILY;INTERVAL=10",
                repeat_after_completion=True,
                remind_before_minutes=15,
            )
            session.add(r)
            await session.commit()
            rid = r.id

            # ICS feed: no RRULE for completion-based, and VALARM with -PT15M.
            ics = build_ics_calendar(user, [r])
            assert "RRULE:" not in ics
            assert "BEGIN:VALARM" in ics
            assert "TRIGGER:-PT15M" in ics

        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=20), message_id=201))
        )
        apscheduler = SimpleNamespace(add_job=Mock(), remove_job=Mock(), get_job=Mock(return_value=None))
        svc = SchedulerService(apscheduler, bot, maker)

        await svc._execute_pre_reminder(rid)
        assert bot.send_message.await_count == 1
        assert "15" in bot.send_message.call_args.kwargs["text"]
        assert "Team standup" in bot.send_message.call_args.kwargs["text"]

        # Second call for the same execution_time is idempotent (no duplicate).
        await svc._execute_pre_reminder(rid)
        assert bot.send_message.await_count == 1
    finally:
        await engine.dispose()


async def test_repeat_mode_toggle_and_pre_reminder_settings_handlers() -> None:
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session:
            user = User(id=30, timezone="UTC", language="ru")
            session.add(user)
            await session.flush()
            dao = ReminderDAO(session)
            r = await dao.create_reminder(
                user_id=30,
                text="Поменять щётку",
                execution_time=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=3),
                is_recurring=True,
                rrule_string="FREQ=DAILY;INTERVAL=14",
            )
            await session.commit()
            l10n = get_l10n("ru")
            scheduler = SimpleNamespace(schedule_pre_reminder=Mock(), remove_pre_reminder_job=Mock())

            cb_mode = SimpleNamespace(
                data=f"rrb_mode_{r.id}",
                message=SimpleNamespace(edit_text=AsyncMock(), chat=SimpleNamespace(id=30), message_id=1),
                answer=AsyncMock(),
            )
            await reminders_repeat.callback_rrb_toggle_mode(cb_mode, dao, user, l10n)
            refreshed = await dao.get_by_id(r.id)
            assert refreshed.repeat_after_completion is True

            cb_pre = SimpleNamespace(
                data=f"pre_set_{r.id}_30",
                message=SimpleNamespace(edit_text=AsyncMock(), chat=SimpleNamespace(id=30), message_id=1),
                answer=AsyncMock(),
            )
            await reminders_repeat.callback_pre_set(cb_pre, dao, scheduler, user, l10n)
            refreshed = await dao.get_by_id(r.id)
            assert refreshed.remind_before_minutes == 30
            scheduler.schedule_pre_reminder.assert_called_once()
    finally:
        await engine.dispose()


async def test_soft_migration_adds_new_columns_to_legacy_reminders_table() -> None:
    engine = create_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TABLE users (id BIGINT PRIMARY KEY, timezone VARCHAR DEFAULT 'UTC')"
                )
            )
            await conn.execute(
                text(
                    "CREATE TABLE reminders (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "user_id BIGINT NOT NULL, reminder_text VARCHAR NOT NULL, "
                    "execution_time DATETIME NOT NULL, status VARCHAR DEFAULT 'pending')"
                )
            )
        await init_db(engine)
        async with engine.begin() as conn:
            cols = {row[1] for row in (await conn.execute(text("PRAGMA table_info(reminders)"))).all()}
        assert "repeat_after_completion" in cols
        assert "remind_before_minutes" in cols
        assert "pre_reminded_for_time" in cols
    finally:
        await dispose_engine(engine)
