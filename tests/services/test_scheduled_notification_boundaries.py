from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.database.dao import reminder as reminder_module
from bot.database.dao.reminder import ReminderDAO
from bot.database.engine import Base
from bot.database.models import Reminder, User
from bot.lexicon import get_l10n
from bot.services import daily_briefs, missed_recovery, scheduler
from bot.utils import time_ext


@pytest.fixture
def clock(monkeypatch):
    class FixedDateTime(datetime):
        instant = datetime(2028, 2, 29, 6, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return cls.instant.replace(tzinfo=None)
            return cls.instant.astimezone(tz)

    for module in (daily_briefs, missed_recovery, reminder_module, scheduler, time_ext):
        monkeypatch.setattr(module, "datetime", FixedDateTime)
    return FixedDateTime


@pytest.fixture
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.fixture
def bot(monkeypatch, session_factory):
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=1), message_id=1)),
        delete_message=AsyncMock(),
    )
    context = SimpleNamespace(bot=bot, session_pool=session_factory)
    monkeypatch.setattr("bot.context.get_context", lambda: context)
    return bot


@pytest.mark.parametrize("limit", [0, 1, 3])
async def test_main_fire_schedules_only_the_allowed_number_of_nags(session_factory, bot, clock, limit) -> None:
    async with session_factory() as session:
        session.add(User(id=1, timezone="UTC", language="en"))
        task = await ReminderDAO(session).create_reminder(
            1, "Check mail", clock.now(), is_nagging=True, nagging_max_repeats=limit,
        )
        task_id = task.id
        await session.commit()

    jobs = AsyncIOScheduler()
    service = scheduler.SchedulerService(jobs, bot, session_factory)
    await service._execute_reminder(task_id)
    bot.send_message.assert_awaited_once()

    for sent in range(1, limit + 1):
        job = jobs.get_job(f"nag_{task_id}")
        assert job is not None
        assert job.trigger.run_date == clock.instant + timedelta(minutes=5)
        clock.instant = job.trigger.run_date
        job.remove()  # APScheduler removes a one-shot job when it fires.
        await service._execute_reminder(*job.args)
        assert bot.send_message.await_count == sent + 1

    assert jobs.get_job(f"nag_{task_id}") is None
    async with session_factory() as session:
        reminder = await session.get(Reminder, task_id)
        assert reminder.nagging_sent_count == limit


@pytest.mark.xfail(
    strict=True, raises=AssertionError,
    reason="The scheduler checks the nag limit only after sending an already dispatched follow-up",
)
async def test_already_dispatched_nag_honors_a_lowered_limit(session_factory, bot, clock) -> None:
    async with session_factory() as session:
        session.add(User(id=1, timezone="UTC", language="en"))
        task = await ReminderDAO(session).create_reminder(
            1, "Check mail", clock.now(), is_nagging=True, nagging_max_repeats=1,
        )
        task_id = task.id
        await session.commit()

    jobs = AsyncIOScheduler()
    service = scheduler.SchedulerService(jobs, bot, session_factory)
    await service._execute_reminder(task_id)
    bot.send_message.assert_awaited_once()
    job = jobs.get_job(f"nag_{task_id}")
    assert job is not None
    clock.instant = job.trigger.run_date
    job.remove()  # The one-shot job has already been handed to the executor.

    async with session_factory() as session:
        task = await session.get(Reminder, task_id)
        task.nagging_max_repeats = 0
        await session.commit()

    await service._execute_reminder(*job.args)

    async with session_factory() as session:
        reminder = await session.get(Reminder, task_id)
        assert (bot.send_message.await_count, reminder.nagging_sent_count) == (1, 0)


async def test_nag_deferred_until_quiet_end_keeps_its_budget(session_factory, bot, clock) -> None:
    # 06:00 UTC is 11:00 in Tashkent, inside the quiet window.
    async with session_factory() as session:
        session.add(User(
            id=1, timezone="Asia/Tashkent", language="en",
            quiet_hours_enabled=True, quiet_hours_start="10:00", quiet_hours_end="11:30",
        ))
        task = await ReminderDAO(session).create_reminder(
            1, "Check mail", clock.now() - timedelta(hours=2), is_nagging=True, nagging_max_repeats=2,
        )
        task.nagging_sent_count = 1
        task_id = task.id
        await session.commit()

    jobs = AsyncIOScheduler()
    service = scheduler.SchedulerService(jobs, bot, session_factory)
    await service._execute_reminder(task_id, is_nagging_execution=True)

    bot.send_message.assert_not_awaited()
    async with session_factory() as session:
        assert (await session.get(Reminder, task_id)).nagging_sent_count == 1
    job = jobs.get_job(f"nag_{task_id}")
    assert job is not None
    assert job.trigger.run_date == datetime(2028, 2, 29, 6, 30, tzinfo=timezone.utc)
    clock.instant = job.trigger.run_date
    job.remove()
    await service._execute_reminder(*job.args)

    bot.send_message.assert_awaited_once()
    assert jobs.get_job(f"nag_{task_id}") is None
    async with session_factory() as session:
        assert (await session.get(Reminder, task_id)).nagging_sent_count == 2


async def test_recovery_waits_for_quiet_end_then_retries_failed_send(session_factory, bot, clock) -> None:
    resume = clock.now()
    clock.instant -= timedelta(hours=1)
    cutoff = resume - timedelta(minutes=30)
    async with session_factory() as session:
        session.add(User(
            id=1, timezone="Asia/Tashkent", language="en",
            missed_recovery_enabled=True, missed_recovery_time="10:00",
            quiet_hours_enabled=True, quiet_hours_start="09:00", quiet_hours_end="11:00",
        ))
        dao = ReminderDAO(session)
        await dao.create_reminder(1, "Earlier task", cutoff - timedelta(hours=1))
        await dao.create_reminder(1, "Exactly due", cutoff)
        await dao.create_reminder(1, "One second short", cutoff + timedelta(seconds=1))
        await session.commit()

    await missed_recovery.process_missed_task_recovery()
    bot.send_message.assert_not_awaited()
    async with session_factory() as session:
        assert (await session.get(User, 1)).last_missed_recovery_date is None

    clock.instant += timedelta(hours=1)
    bot.send_message.side_effect = [TimeoutError("send timed out"), bot.send_message.return_value]
    await missed_recovery.process_missed_task_recovery()
    bot.send_message.assert_awaited_once()
    async with session_factory() as session:
        assert (await session.get(User, 1)).last_missed_recovery_date is None

    await missed_recovery.process_missed_task_recovery()
    await missed_recovery.process_missed_task_recovery()
    assert bot.send_message.await_count == 2
    for call in bot.send_message.await_args_list:
        assert "Earlier task" in call.kwargs["text"]
        assert "Exactly due" in call.kwargs["text"]
        assert "One second short" not in call.kwargs["text"]
    async with session_factory() as session:
        assert (await session.get(User, 1)).last_missed_recovery_date == "2028-02-29"


async def test_evening_brief_buttons_match_only_the_visible_overdue_tasks(session_factory, bot, clock) -> None:
    async with session_factory() as session:
        session.add(User(id=1, timezone="UTC", language="en", briefs_enabled=True, evening_brief_time="06:00"))
        dao = ReminderDAO(session)
        overdue = [
            await dao.create_reminder(1, f"Task {i:02d}", clock.now() - timedelta(hours=2, minutes=21 - i))
            for i in range(21)
        ]
        await dao.create_reminder(1, "Later today", clock.now() + timedelta(hours=1))
        await session.commit()

    await daily_briefs.process_daily_briefs()

    bot.send_message.assert_awaited_once()
    sent = bot.send_message.await_args.kwargs
    assert all(t.reminder_text in sent["text"] for t in overdue[:20])
    assert overdue[20].reminder_text not in sent["text"]
    assert "Later today" in sent["text"]
    assert get_l10n("en")["brief_items_more"].format(count=1) in sent["text"]
    callbacks = [button.callback_data for row in sent["reply_markup"].inline_keyboard for button in row]
    assert callbacks == [
        f"wrap_{action}_{task.id}" for task in overdue[:20] for action in ("task", "done", "not_done")
    ]


@pytest.mark.parametrize(
    "period",
    [
        pytest.param(
            "morning",
            marks=pytest.mark.xfail(
                strict=True, raises=AssertionError, reason="Morning brief includes untrimmed fluid habit titles",
            ),
        ),
        pytest.param(
            "evening",
            marks=pytest.mark.xfail(
                strict=True, raises=AssertionError,
                reason="The three independently capped evening sections can exceed the Telegram message limit together",
            ),
        ),
    ],
)
async def test_daily_brief_fits_telegram_message_limit(session_factory, bot, clock, period) -> None:
    morning = period == "morning"
    async with session_factory() as session:
        session.add(User(
            id=1, timezone="UTC", language="en", briefs_enabled=True,
            morning_brief_time="06:00" if morning else "05:00", evening_brief_time="23:00" if morning else "06:00",
        ))
        dao = ReminderDAO(session)
        if morning:
            for text in ("A" * 3000, "B" * 3000):
                await dao.create_reminder(
                    1, text, clock.now(), is_fluid_habit=True, fluid_mode="brief_only",
                )
        else:
            for i in range(20):
                completed = await dao.create_reminder(1, "C" * 100, clock.now() - timedelta(hours=2))
                completed.status = "completed"
                completed.completed_at = clock.now() - timedelta(hours=1)
                await dao.create_reminder(1, "O" * 100, clock.now() - timedelta(hours=1, minutes=i))
                await dao.create_reminder(1, "U" * 100, clock.now() + timedelta(hours=1, minutes=i))
        await session.commit()

    await daily_briefs.process_daily_briefs()

    bot.send_message.assert_awaited_once()
    assert len(bot.send_message.await_args.kwargs["text"]) <= 4096
