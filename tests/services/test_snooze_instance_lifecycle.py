"""Audit 2026-11-18 #02 (T-02, backend): lifecycle of a recurring reminder's
postponed occurrence (snoozed_until + its own snz_<id> job). The separate-job
model itself landed earlier (B-11); this covers what was still open: the
same-minute coincidence rule, restoring a lost snz_ job after a restart, and
clearing the snooze on delete, pause and repeat-rule changes.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bot.context import clear_context
from bot.database import models  # noqa: F401
from bot.database.dao.habit_event import HabitEventDAO
from bot.database.dao.reminder import ReminderDAO
from bot.database.engine import Base
from bot.database.models import Reminder, User
from bot.handlers import reminders_snooze
from bot.handlers.habits import cb_not_today
from bot.handlers.reminders_completion import callback_done_undo, callback_task_done
from bot.handlers.reminders_shared import _apply_repeat_change, _save_and_show_edit, _soft_delete_reminder
from bot.keyboards.inline import get_task_done_keyboard
from bot.lexicon import get_l10n
from bot.services import daily_briefs
from bot.services import scheduler as scheduler_module
from bot.services.habit_pause import apply_pause
from bot.services.scheduler import SchedulerService
from bot.utils.time_ext import local_day_bounds_utc


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


@pytest.fixture
async def env():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        s.add(User(id=1, username="u", timezone="UTC", language="en"))
        await s.commit()
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=1), message_id=7)),
        delete_message=AsyncMock(),
    )
    scheduler = AsyncIOScheduler()
    service = SchedulerService(scheduler, bot=bot, session_pool=maker)
    yield service, scheduler, maker, bot
    await engine.dispose()
    clear_context()


@pytest.fixture
async def persisted_env(env):
    _, _, maker, bot = env
    scheduler = AsyncIOScheduler(jobstores={"default": SQLAlchemyJobStore(url="sqlite://")})
    scheduler.start(paused=True)
    try:
        yield SchedulerService(scheduler, bot=bot, session_pool=maker), scheduler, maker, bot
    finally:
        scheduler.shutdown()


async def _daily(maker, *, execution_time, snoozed_until=None, last_fired_at=None, habit=False):
    async with maker() as s:
        r = await ReminderDAO(s).create_reminder(
            1, "standup", execution_time, is_recurring=True, rrule_string="FREQ=DAILY", is_habit=habit,
        )
        r.snoozed_until = snoozed_until
        r.last_fired_at = last_fired_at
        await s.commit()
        return r.id


async def _load(maker, rid) -> Reminder:
    async with maker() as s:
        return await s.get(Reminder, rid)


def _callback(data):
    return SimpleNamespace(
        data=data, answer=AsyncMock(),
        message=SimpleNamespace(
            text="standup", caption=None, edit_text=AsyncMock(), delete=AsyncMock(),
            edit_reply_markup=AsyncMock(), answer=AsyncMock(),
        ),
    )


L10N = get_l10n("en")


def _ts(due_at):
    return int(due_at.replace(tzinfo=timezone.utc).timestamp())


async def _habit(maker, active, next_due, *, rule="FREQ=DAILY"):
    async with maker() as session:
        r = await ReminderDAO(session).create_reminder(
            1, "standup", active, is_recurring=True, is_habit=True, rrule_string=rule,
        )
        r.habit_active_due_at = r.last_fired_at = active
        r.execution_time = next_due
        await session.commit()
        return r.id


async def _press_snooze(session, service, rid, due, *, action="2h", state=None, legacy=False):
    cb = _callback(f"snooze_act_{rid}_{action}" + ("" if legacy else f"_{_ts(due)}"))
    if legacy:
        cb.message.reply_markup = get_task_done_keyboard(rid, L10N, cycle_due_ts=_ts(due))
    await reminders_snooze.callback_snooze_act(
        cb, ReminderDAO(session), service, state, await session.get(User, 1), L10N,
    )
    return cb


async def _fire(scheduler, job_id):
    job = scheduler.get_job(job_id)
    scheduler.remove_job(job_id)
    await job.func(*job.args, **job.kwargs)


def _latest_done(bot):
    return bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data


async def _press_done(session, service, data):
    cb = _callback(data)
    await callback_task_done(cb, ReminderDAO(session), HabitEventDAO(session), service, await session.get(User, 1), L10N)
    return cb


async def _record_cycle(session, rid, due, outcome, source="button"):
    await HabitEventDAO(session).record(
        reminder=await session.get(Reminder, rid), user_tz="UTC", outcome=outcome, source=source,
        due_at_utc_naive=due,
    )


def _snooze_state():
    return FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=1, user_id=1))


async def test_snooze_send_retry_keeps_the_original_cycle(env) -> None:
    service, scheduler, maker, bot = env
    cycle_b = _now()
    cycle_a = cycle_b - timedelta(days=1)
    rid = await _habit(maker, cycle_a, cycle_b + timedelta(days=1))
    async with maker() as session:
        await _press_snooze(session, service, rid, cycle_a)
        (await session.get(Reminder, rid)).habit_active_due_at = cycle_b
        await session.commit()
    bot.send_message.side_effect = [TimeoutError("Telegram timeout"), bot.send_message.return_value]

    await _fire(scheduler, f"snz_{rid}")
    await _fire(scheduler, f"snz_{rid}")

    assert int(_latest_done(bot).split("_")[3]) == _ts(cycle_a)


async def test_snooze_retry_keeps_the_newer_nag_chain(persisted_env) -> None:
    service, scheduler, maker, bot = persisted_env
    cycle_b = _now()
    cycle_a = cycle_b - timedelta(days=1)
    rid = await _habit(maker, cycle_a, cycle_b + timedelta(days=1))
    async with maker() as session:
        r = await session.get(Reminder, rid)
        r.is_nagging = True
        await _press_snooze(session, service, rid, cycle_a)
    bot.send_message.side_effect = [TimeoutError("Telegram timeout"), bot.send_message.return_value]
    await _fire(scheduler, f"snz_{rid}")
    async with maker() as session:
        r = await session.get(Reminder, rid)
        r.habit_active_due_at = cycle_b
        r.last_nag_chat_id, r.last_nag_message_id = 1, 42
        await session.commit()
    next_nag = (cycle_b + timedelta(minutes=3)).replace(tzinfo=timezone.utc)
    service._schedule_execution(rid, next_nag, True, False, cycle_due_ts=_ts(cycle_b))

    await _fire(scheduler, f"snz_{rid}")

    assert int(_latest_done(bot).split("_")[3]) == _ts(cycle_a)
    assert (await _load(maker, rid)).last_nag_message_id == 42
    assert scheduler.get_job(f"nag_{rid}").next_run_time == next_nag


@pytest.mark.parametrize("seconds_before", [30, 180])
@pytest.mark.parametrize("snooze_first", [False, True])
async def test_series_does_not_absorb_another_cycles_snooze(env, seconds_before, snooze_first) -> None:
    service, scheduler, maker, bot = env
    cycle_b = _now()
    cycle_a = cycle_b - timedelta(days=1)
    snoozed_at = cycle_b - timedelta(seconds=seconds_before)
    rid = await _habit(maker, cycle_a, cycle_b)
    async with maker() as session:
        (await session.get(Reminder, rid)).snoozed_until = snoozed_at
        await session.commit()
    service.schedule_snooze(rid, cycle_b + timedelta(minutes=3), cycle_due_ts=_ts(cycle_a))
    if snooze_first:
        await _fire(scheduler, f"snz_{rid}")
    await service._execute_reminder(rid)
    if not snooze_first:
        assert (await _load(maker, rid)).snoozed_until == snoozed_at
        await _fire(scheduler, f"snz_{rid}")
    assert [int(call.kwargs["reply_markup"].inline_keyboard[0][0].callback_data.split("_")[3])
            for call in bot.send_message.await_args_list] == [_ts(d) for d in (
                (cycle_a, cycle_b) if snooze_first else (cycle_b, cycle_a)
            )]


@pytest.mark.parametrize("custom", [False, True])
async def test_legacy_snooze_recovers_cycle_from_done_button(env, custom) -> None:
    service, scheduler, maker, _ = env
    cycle_b = _now()
    cycle_a = cycle_b - timedelta(days=1)
    rid = await _habit(maker, cycle_b, cycle_b + timedelta(days=1))
    async with maker() as session:
        state = _snooze_state()
        cb = await _press_snooze(session, service, rid, cycle_a, action="custom" if custom else "2h", state=state, legacy=True)
        if custom:
            await state.update_data(execution_time=(cycle_b + timedelta(hours=2)).isoformat())
            await _save_and_show_edit(cb.message, state, L10N, await session.get(User, 1), ReminderDAO(session), service)
    assert scheduler.get_job(f"snz_{rid}").kwargs["cycle_due_ts"] == _ts(cycle_a)


async def test_snoozed_last_occurrence_can_replace_its_auto_miss(env) -> None:
    service, scheduler, maker, bot = env
    due = _now() - timedelta(hours=26)
    rid = await _habit(maker, due, due, rule="FREQ=DAILY;COUNT=1")
    async with maker() as session:
        await _press_snooze(session, service, rid, due)
        await _record_cycle(session, rid, due, "missed", "auto")
        await session.commit()
    await _fire(scheduler, f"snz_{rid}")
    async with maker() as session:
        cb = await _press_done(session, service, _latest_done(bot))
        assert [(e.due_at, e.outcome) for e in await HabitEventDAO(session).get_events_for_reminder(rid)] == [(due, "done")]
        cb.answer.assert_awaited_once_with(L10N["btn_done"])


@pytest.mark.parametrize("outcome, source", [("not_today", "button"), ("missed", "auto")])
async def test_unsnoozed_stale_done_keeps_existing_event_and_streak(env, outcome, source) -> None:
    service, _, maker, _ = env
    cycle_b = _now()
    cycle_a = cycle_b - timedelta(hours=2)
    rid = await _habit(maker, cycle_b, cycle_b + timedelta(days=1))
    async with maker() as session:
        await _record_cycle(session, rid, cycle_a, outcome, source)
        await session.commit()
        r = await session.get(Reminder, rid)
        cb = await _press_done(session, service, f"done_task_{rid}_{_ts(cycle_a)}")
        cb.answer.assert_awaited_once_with(L10N["already_done"])
        assert r.habit_streak_current == 0
        assert [(e.outcome, e.source) for e in await HabitEventDAO(session).get_events_for_reminder(rid)] == [(outcome, source)]


@pytest.mark.parametrize("close_snoozed_cycle", [False, True])
async def test_not_today_only_cancels_the_matching_snooze(env, close_snoozed_cycle) -> None:
    service, scheduler, maker, _ = env
    cycle_b = _now()
    cycle_a = cycle_b - timedelta(days=1)
    rid = await _habit(maker, cycle_b, cycle_b + timedelta(days=1))
    async with maker() as session:
        await _press_snooze(session, service, rid, cycle_a)
        r = await session.get(Reminder, rid)
        pending_time = r.snoozed_until
        due = cycle_a if close_snoozed_cycle else cycle_b
        await cb_not_today(
            _callback(f"not_today_{rid}_{_ts(due)}"), ReminderDAO(session), HabitEventDAO(session),
            service, await session.get(User, 1), L10N,
        )
        await session.commit()
    assert (await _load(maker, rid)).snoozed_until == (None if close_snoozed_cycle else pending_time)
    assert (scheduler.get_job(f"snz_{rid}") is None) == close_snoozed_cycle


async def test_reconcile_rebuilds_lost_snooze_with_original_cycle(env) -> None:
    service, scheduler, maker, bot = env
    cycle_b = _now()
    cycle_a = cycle_b - timedelta(days=1)
    rid = await _habit(maker, cycle_a, cycle_b + timedelta(days=1))
    async with maker() as session:
        await _press_snooze(session, service, rid, cycle_a)
        (await session.get(Reminder, rid)).habit_active_due_at = cycle_b
        await session.commit()
    scheduler.remove_job(f"snz_{rid}")
    await service.reconcile_jobs_with_db()

    await _fire(scheduler, f"snz_{rid}")

    assert int(_latest_done(bot).split("_")[3]) == _ts(cycle_a)


async def test_failed_edit_retains_previous_snooze_retry(env, monkeypatch) -> None:
    service, scheduler, maker, _ = env
    cycle_b = _now()
    cycle_a = cycle_b - timedelta(days=1)
    rid = await _habit(maker, cycle_b, cycle_b + timedelta(days=1))
    async with maker() as session:
        await _press_snooze(session, service, rid, cycle_a)
        r = await session.get(Reminder, rid)
        pending = r.snoozed_until
        scheduler.remove_job(f"snz_{rid}")
        retry_at = (pending + timedelta(minutes=5)).replace(tzinfo=timezone.utc)
        service.schedule_snooze(rid, retry_at, cycle_due_ts=_ts(cycle_a))
        state = _snooze_state()
        await state.update_data(edit_reminder_id=rid, text="standup", execution_time=(cycle_b + timedelta(hours=4)).isoformat(), series_confirmed=True)
        user = SimpleNamespace(id=1, timezone="UTC", show_utc_offset=False)
        monkeypatch.setattr(session, "commit", AsyncMock(side_effect=RuntimeError("commit failed")))
        await _save_and_show_edit(_callback("").message, state, L10N, user, ReminderDAO(session), service)
    job = scheduler.get_job(f"snz_{rid}")
    assert job.trigger.run_date == retry_at
    assert job.kwargs["cycle_due_ts"] == _ts(cycle_a)


@pytest.mark.parametrize("custom", [False, True])
async def test_stale_snooze_after_repeat_disabled_cannot_move_remaining_run(env, custom) -> None:
    service, _, maker, _ = env
    due = _now()
    remaining = due + timedelta(days=1)
    rid = await _habit(maker, due, remaining)
    async with maker() as session:
        dao = ReminderDAO(session)
        r = await session.get(Reminder, rid)
        user = await session.get(User, 1)
        state = _snooze_state()
        if custom:
            cb = await _press_snooze(session, service, rid, due, action="custom", state=state)
        assert await _apply_repeat_change(r, user, service, dao, False, None)
        if custom:
            await state.update_data(execution_time=(due + timedelta(hours=2)).isoformat())
            await _save_and_show_edit(cb.message, state, L10N, user, dao, service)
            cb.message.answer.assert_awaited_once_with(L10N["context_expired"])
        else:
            cb = await _press_snooze(session, service, rid, due)
            cb.answer.assert_awaited_once_with(L10N["context_expired"], show_alert=True)
        assert r.execution_time == remaining


async def test_done_on_older_cycle_keeps_newer_nag_chain(env) -> None:
    service, scheduler, maker, _ = env
    cycle_b = _now()
    cycle_a = cycle_b - timedelta(hours=2)
    rid = await _habit(maker, cycle_b, cycle_b + timedelta(days=1))
    next_nag = (cycle_b + timedelta(minutes=5)).replace(tzinfo=timezone.utc)
    service._schedule_execution(rid, next_nag, True, False, cycle_due_ts=_ts(cycle_b))
    async with maker() as session:
        r = await session.get(Reminder, rid)
        r.last_nag_chat_id, r.last_nag_message_id = 1, 42
        await _press_done(session, service, f"done_task_{rid}_{_ts(cycle_a)}")
        assert (r.completed_at, r.last_nag_message_id, r.habit_streak_current) == (None, 42, 0)
        assert [(e.due_at, e.outcome) for e in await HabitEventDAO(session).get_events_for_reminder(rid)] == [(cycle_a, "done")]
    assert scheduler.get_job(f"nag_{rid}").trigger.run_date == next_nag


async def test_undo_on_older_cycle_keeps_newer_completion_and_schedule(env) -> None:
    service, scheduler, maker, _ = env
    cycle_b = _now()
    cycle_a = cycle_b - timedelta(days=1)
    next_due = cycle_b - timedelta(seconds=1)
    rid = await _habit(maker, cycle_b, next_due)
    service.schedule_reminder(rid, next_due)
    async with maker() as session:
        r = await session.get(Reminder, rid)
        r.completed_at = r.habit_last_completed_due_at = cycle_b
        await _record_cycle(session, rid, cycle_a, "done")
        await _record_cycle(session, rid, cycle_b, "done")
        undo = _callback(f"done_undo_{rid}_{_ts(cycle_a)}")
        await callback_done_undo(
            undo, ReminderDAO(session), HabitEventDAO(session), service, await session.get(User, 1), L10N,
        )
        assert r.completed_at == cycle_b
        assert r.execution_time == next_due
        assert [(e.due_at, e.outcome) for e in await HabitEventDAO(session).get_events_for_reminder(rid)] == [(cycle_b, "done")]
        undo.message.answer.assert_awaited_once_with("↩ Completion undone.")
    assert scheduler.get_job(str(rid)).trigger.run_date == next_due.replace(tzinfo=timezone.utc)


@pytest.mark.parametrize("auto_missed", [False, True], ids=["before_grace_ends", "after_auto_miss"])
async def test_done_on_snoozed_habit_after_next_repeat_credits_original_cycle(env, monkeypatch, auto_missed) -> None:
    service, scheduler, maker, bot = env
    if auto_missed:
        original_due = _now() - timedelta(hours=26, minutes=30)
        rule, interval = "FREQ=HOURLY;INTERVAL=23", timedelta(hours=23)
        press_at = original_due + timedelta(hours=2)
        snoozed_at = press_at + timedelta(days=1)
        snooze_label = "snooze_1d"
    else:
        original_due = _now() - timedelta(minutes=105)
        rule, interval = "FREQ=MINUTELY;INTERVAL=90", timedelta(minutes=90)
        press_at = original_due
        snoozed_at = press_at + timedelta(hours=2)
        snooze_label = "snooze_2h"
    next_due = original_due + interval
    clock = original_due
    l10n = get_l10n("en")

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.replace(tzinfo=timezone.utc).astimezone(tz) if tz else clock

    monkeypatch.setattr(scheduler_module, "datetime", FrozenDatetime)
    monkeypatch.setattr(reminders_snooze, "datetime", FrozenDatetime)
    async with maker() as session:
        reminder = await ReminderDAO(session).create_reminder(
            1, "standup", original_due, is_recurring=True, is_habit=True, rrule_string=rule,
        )
        rid = reminder.id
        await session.commit()

    await service._execute_reminder(rid)
    markup = bot.send_message.await_args.kwargs["reply_markup"]
    snooze = next(b.callback_data for row in markup.inline_keyboard for b in row if b.text == l10n[snooze_label])
    clock = press_at
    async with maker() as session:
        await reminders_snooze.callback_snooze_act(
            _callback(snooze), ReminderDAO(session), service, None, await session.get(User, 1), l10n,
        )

    clock = next_due
    series_job = scheduler.get_job(str(rid))
    scheduler.remove_job(series_job.id)
    await series_job.func(*series_job.args, **series_job.kwargs)
    assert (await _load(maker, rid)).habit_active_due_at == next_due

    if auto_missed:
        async with maker() as session:
            await HabitEventDAO(session).record(
                reminder=await session.get(Reminder, rid), user_tz="UTC", outcome="missed", source="auto",
                due_at_utc_naive=original_due,
            )
            await session.commit()

    clock = snoozed_at
    snooze_job = scheduler.get_job(f"snz_{rid}")
    scheduler.remove_job(snooze_job.id)
    await snooze_job.func(*snooze_job.args, **snooze_job.kwargs)
    markup = bot.send_message.await_args.kwargs["reply_markup"]
    done = markup.inline_keyboard[0][0].callback_data
    async with maker() as session:
        user = await session.get(User, 1)
        events = HabitEventDAO(session)
        await callback_task_done(_callback(done), ReminderDAO(session), events, service, user, l10n)
        assert [(e.due_at, e.outcome) for e in await events.get_events_for_reminder(rid)] == [(original_due, "done")]
        assert (await session.get(Reminder, rid)).habit_active_due_at == next_due


async def test_done_removes_pending_snooze_job_and_keeps_the_series(persisted_env) -> None:
    service, scheduler, maker, bot = persisted_env
    now = _now()
    rid = await _daily(maker, execution_time=now + timedelta(days=1), snoozed_until=now + timedelta(hours=2))
    service.schedule_reminder(rid, now + timedelta(days=1))
    service.schedule_snooze(rid, now + timedelta(hours=2))
    scheduled_time = scheduler.get_job(str(rid)).next_run_time

    async with maker() as session:
        user = await session.get(User, 1)
        await callback_task_done(
            _callback(f"done_task_{rid}"), ReminderDAO(session), HabitEventDAO(session), service, user, get_l10n("en"),
        )
        assert (await session.get(Reminder, rid)).snoozed_until is None
    assert scheduler.get_job(f"snz_{rid}") is None
    assert scheduler.get_job(str(rid)).next_run_time == scheduled_time
    await _fire(scheduler, str(rid))
    assert _latest_done(bot) == f"done_task_{rid}"


async def test_done_on_new_cycle_keeps_the_old_cycles_pending_snooze(persisted_env) -> None:
    service, scheduler, maker, bot = persisted_env
    now = _now()
    rid = await _daily(maker, execution_time=now + timedelta(days=1), habit=True)
    l10n = get_l10n("en")

    async with maker() as session:
        reminder = await session.get(Reminder, rid)
        user = await session.get(User, 1)
        dao = ReminderDAO(session)
        original_due = now - timedelta(days=1)
        reminder.habit_active_due_at = original_due
        await reminders_snooze.callback_snooze_act(_callback(f"snooze_act_{rid}_2h"), dao, service, None, user, l10n)
        later = reminder.snoozed_until
        assert later is not None
        reminder.habit_active_due_at = now
        due_ts = int(now.replace(tzinfo=timezone.utc).timestamp())
        await callback_task_done(_callback(f"done_task_{rid}_{due_ts}"), dao, HabitEventDAO(session), service, user, l10n)
        assert reminder.snoozed_until == later
        await session.commit()
    assert scheduler.get_job(f"snz_{rid}").next_run_time == later.replace(tzinfo=timezone.utc)
    await _fire(scheduler, f"snz_{rid}")
    assert int(_latest_done(bot).split("_")[3]) == _ts(original_due)


@pytest.mark.parametrize("other_task_count", [0, 20], ids=["only_snooze", "capped_brief"])
async def test_morning_brief_includes_snoozed_time_when_next_repeat_is_tomorrow(env, monkeypatch, other_task_count) -> None:
    _, _, maker, bot = env
    now = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(daily_briefs, "datetime", FrozenDatetime)
    monkeypatch.setattr(
        "bot.database.dao.reminder.local_day_bounds_utc", lambda tz: local_day_bounds_utc(tz, now_utc=now),
    )
    async with maker() as session:
        user = await session.get(User, 1)
        user.briefs_enabled = True
        for i in range(other_task_count):
            await ReminderDAO(session).create_reminder(1, f"Evening task {i}", datetime(2026, 12, 1, 18))
        await session.commit()
    await _daily(
        maker, execution_time=datetime(2026, 12, 2, 8), snoozed_until=datetime(2026, 12, 1, 11, 30),
    )

    await daily_briefs.process_daily_briefs()

    bot.send_message.assert_awaited_once()
    text = bot.send_message.await_args.kwargs["text"]
    assert "standup" in text and "11:30" in text and "08:00" not in text


# --- coincidence rule -------------------------------------------------------

async def test_series_run_that_is_also_the_snooze_sends_once_and_drops_snz(env) -> None:
    service, scheduler, maker, bot = env
    now = _now()
    rid = await _daily(maker, execution_time=now, snoozed_until=now + timedelta(seconds=30))
    service.schedule_snooze(rid, now + timedelta(seconds=30))

    await service._execute_reminder(rid)

    bot.send_message.assert_awaited_once()
    assert (await _load(maker, rid)).snoozed_until is None
    assert scheduler.get_job(f"snz_{rid}") is None
    assert scheduler.get_job(str(rid)) is not None  # next series occurrence scheduled


async def test_snooze_run_in_the_same_minute_as_a_pending_series_run_is_merged(env) -> None:
    service, _, maker, bot = env
    now = _now()
    rid = await _daily(maker, execution_time=now + timedelta(seconds=30), snoozed_until=now + timedelta(seconds=30))

    await service._execute_reminder(rid, is_snooze_execution=True)

    bot.send_message.assert_not_awaited()  # the series run will carry it
    assert (await _load(maker, rid)).snoozed_until is None


async def test_snooze_run_right_after_the_series_fired_is_merged(env) -> None:
    service, _, maker, bot = env
    now = _now()
    rid = await _daily(
        maker, execution_time=now + timedelta(hours=24), snoozed_until=now + timedelta(seconds=20), last_fired_at=now,
    )

    await service._execute_reminder(rid, is_snooze_execution=True)

    bot.send_message.assert_not_awaited()
    assert (await _load(maker, rid)).snoozed_until is None


async def test_later_snooze_lives_independently_of_the_series_run(env) -> None:
    service, scheduler, maker, bot = env
    now = _now()
    rid = await _daily(maker, execution_time=now, snoozed_until=now + timedelta(hours=2))
    service.schedule_snooze(rid, now + timedelta(hours=2))

    await service._execute_reminder(rid)

    bot.send_message.assert_awaited_once()
    assert (await _load(maker, rid)).snoozed_until == now + timedelta(hours=2)
    assert scheduler.get_job(f"snz_{rid}") is not None

    await service._execute_reminder(rid, is_snooze_execution=True)  # 2h later: sends its own notification
    assert bot.send_message.await_count == 2
    assert (await _load(maker, rid)).snoozed_until is None


async def test_series_commit_failure_keeps_the_pending_snooze_job(env, monkeypatch) -> None:
    service, scheduler, maker, _ = env
    now = _now()
    snoozed_until = now + timedelta(hours=2)
    rid = await _daily(maker, execution_time=now, snoozed_until=snoozed_until)
    service.schedule_snooze(rid, snoozed_until)
    snooze_job = scheduler.get_job(f"snz_{rid}")
    monkeypatch.setattr(AsyncSession, "commit", AsyncMock(side_effect=RuntimeError("commit failed")))

    with pytest.raises(RuntimeError, match="commit failed"):
        await service._execute_reminder(rid)

    assert (await _load(maker, rid)).snoozed_until == snoozed_until
    assert scheduler.get_job(f"snz_{rid}") is snooze_job
    assert scheduler.get_job(str(rid)) is None


# --- quiet hours ------------------------------------------------------------

async def test_quiet_hours_defer_the_snooze_job_and_leave_the_series_job_alone(env) -> None:
    service, scheduler, maker, bot = env
    now = _now()
    async with maker() as s:
        u = await s.get(User, 1)
        u.quiet_hours_enabled, u.quiet_hours_start, u.quiet_hours_end = True, "00:00", "00:00"  # always quiet
        await s.commit()
    rid = await _daily(maker, execution_time=now + timedelta(hours=20), snoozed_until=now - timedelta(minutes=5))
    service.schedule_reminder(rid, now + timedelta(hours=20))
    series_run = scheduler.get_job(str(rid)).trigger.run_date

    await service._execute_reminder(rid, is_snooze_execution=True)

    bot.send_message.assert_not_awaited()
    assert scheduler.get_job(f"snz_{rid}") is not None  # the deferred snooze
    assert scheduler.get_job(str(rid)).trigger.run_date == series_run


# --- reconcile --------------------------------------------------------------

async def test_reconcile_restores_a_lost_future_snooze_at_its_time(env) -> None:
    service, scheduler, maker, _ = env
    now = _now()
    rid = await _daily(maker, execution_time=now + timedelta(hours=20), snoozed_until=now + timedelta(hours=3))
    service.schedule_reminder(rid, now + timedelta(hours=20))

    await service.reconcile_jobs_with_db()

    job = scheduler.get_job(f"snz_{rid}")
    assert job is not None
    assert abs(job.trigger.run_date.replace(tzinfo=None) - (now + timedelta(hours=3))) < timedelta(seconds=2)


async def test_reconcile_sends_a_snooze_that_fell_due_during_downtime_once(env) -> None:
    service, scheduler, maker, bot = env
    now = _now()
    rid = await _daily(maker, execution_time=now + timedelta(hours=20), snoozed_until=now - timedelta(hours=1))
    service.schedule_reminder(rid, now + timedelta(hours=20))

    await service.reconcile_jobs_with_db()
    job = scheduler.get_job(f"snz_{rid}")
    assert job is not None
    assert timedelta(0) < job.trigger.run_date.replace(tzinfo=None) - now <= timedelta(minutes=2)

    await service._execute_reminder(rid, is_snooze_execution=True)
    bot.send_message.assert_awaited_once()
    assert (await _load(maker, rid)).snoozed_until is None

    await service.reconcile_jobs_with_db()  # nothing left to restore
    assert scheduler.get_job(f"snz_{rid}") is None or (await _load(maker, rid)).snoozed_until is None


async def test_reconcile_keeps_an_existing_snooze_job(env) -> None:
    service, scheduler, maker, _ = env
    now = _now()
    rid = await _daily(maker, execution_time=now + timedelta(hours=20), snoozed_until=now + timedelta(hours=3))
    service.schedule_reminder(rid, now + timedelta(hours=20))
    service.schedule_snooze(rid, now + timedelta(hours=3))
    before = scheduler.get_job(f"snz_{rid}").trigger.run_date

    await service.reconcile_jobs_with_db()

    assert scheduler.get_job(f"snz_{rid}").trigger.run_date == before


# --- clearing ---------------------------------------------------------------

async def test_soft_delete_clears_the_snooze(env) -> None:
    service, scheduler, maker, _ = env
    now = _now()
    rid = await _daily(maker, execution_time=now + timedelta(hours=20), snoozed_until=now + timedelta(hours=3))
    service.schedule_reminder(rid, now + timedelta(hours=20))
    service.schedule_snooze(rid, now + timedelta(hours=3))
    async with maker() as s:
        r = await s.get(Reminder, rid)
        assert await _soft_delete_reminder(r, ReminderDAO(s), service)

    assert (await _load(maker, rid)).snoozed_until is None
    assert scheduler.get_job(f"snz_{rid}") is None


@pytest.mark.parametrize("new_rule", [(True, "FREQ=WEEKLY"), (False, None)])
async def test_repeat_rule_change_or_off_clears_the_snooze(env, new_rule) -> None:
    service, scheduler, maker, _ = env
    now = _now()
    rid = await _daily(maker, execution_time=now + timedelta(hours=20), snoozed_until=now + timedelta(hours=3))
    service.schedule_reminder(rid, now + timedelta(hours=20))
    service.schedule_snooze(rid, now + timedelta(hours=3))
    async with maker() as s:
        r = await s.get(Reminder, rid)
        user = await s.get(User, 1)
        assert await _apply_repeat_change(r, user, service, ReminderDAO(s), *new_rule)

    assert (await _load(maker, rid)).snoozed_until is None
    assert scheduler.get_job(f"snz_{rid}") is None


async def test_pause_clears_the_snooze(env) -> None:
    service, scheduler, maker, _ = env
    now = _now()
    rid = await _daily(maker, execution_time=now + timedelta(hours=20), snoozed_until=now + timedelta(hours=3), habit=True)
    service.schedule_reminder(rid, now + timedelta(hours=20))
    service.schedule_snooze(rid, now + timedelta(hours=3))
    async with maker() as s:
        r = await s.get(Reminder, rid)
        until = (datetime.now(timezone.utc) + timedelta(days=3)).date()
        assert await apply_pause(r, "UTC", service, s, until)

    assert (await _load(maker, rid)).snoozed_until is None
    assert scheduler.get_job(f"snz_{rid}") is None


async def test_one_off_task_snooze_is_unchanged(env) -> None:
    """A non-recurring reminder never gets a snz_ job: the plain job moves."""
    service, scheduler, maker, _ = env
    now = _now()
    async with maker() as s:
        r = await ReminderDAO(s).create_reminder(1, "once", now + timedelta(hours=1))
        await s.commit()
        rid = r.id
    service.schedule_reminder(rid, now + timedelta(hours=2))
    await service.reconcile_jobs_with_db()
    assert scheduler.get_job(f"snz_{rid}") is None
    assert scheduler.get_job(str(rid)) is not None
