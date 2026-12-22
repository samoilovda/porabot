"""A "repeat after completion" reminder stays on the fired occurrence until it
is answered, so every way of answering has to move it on — and Undo has to
bring exactly the previous state back."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.database.dao.habit_event import HabitEventDAO
from bot.database.dao.reminder import ReminderDAO
from bot.database.engine import Base
from bot.database.models import HabitEvent, Reminder, User
from bot.handlers import habits, reminders_completion, reminders_listing, reminders_repeat
from bot.handlers.reminders_shared import _reschedule_current_execution
from bot.lexicon import get_l10n
from bot.services.completion_cycle import reopen_cycle
from bot.services.habit_completion import set_daily_completion
from bot.services.habit_sweeper import _sweep_fixed_habits
from bot.services.scheduler import SchedulerService
from bot.services.tz_migration import apply_migration, build_migration_plan
from bot.utils.time_ext import next_occurrence_after_completion_utc

L10N = get_l10n("en")


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, second=0, microsecond=0)


def _ts(moment: datetime) -> int:
    return int(moment.replace(tzinfo=timezone.utc).timestamp())


@pytest.fixture
async def env():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    aps = AsyncIOScheduler(timezone="UTC")
    aps.start(paused=True)
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=1), message_id=1))
    )
    async with maker() as session:
        user = User(id=1, timezone="UTC", language="en")
        session.add(user)
        await session.commit()
        yield SimpleNamespace(
            session=session, maker=maker, user=user, aps=aps, bot=bot,
            svc=SchedulerService(aps, bot, maker), dao=ReminderDAO(session), events=HabitEventDAO(session),
        )
    aps.shutdown(wait=False)
    await engine.dispose()


async def _add(env, due: datetime, **fields) -> Reminder:
    values = dict(
        user_id=1, reminder_text="Change the filter", execution_time=due, is_recurring=True, is_nagging=False,
        rrule_string="FREQ=DAILY;INTERVAL=10", rrule_dtstart=due, repeat_after_completion=True, last_fired_at=due,
    )
    values.update(fields)
    reminder = Reminder(**values)
    env.session.add(reminder)
    await env.session.commit()
    return reminder


def _callback(data: str):
    return SimpleNamespace(
        data=data, from_user=SimpleNamespace(id=1), answer=AsyncMock(),
        message=SimpleNamespace(
            text="Reminder", caption=None, reply_markup=None, date=None, chat=SimpleNamespace(id=1), message_id=5,
            edit_text=AsyncMock(), edit_reply_markup=AsyncMock(), answer=AsyncMock(),
        ),
    )


async def _done(env, reminder, suffix=""):
    callback = _callback(f"done_task_{reminder.id}{suffix}")
    await reminders_completion.callback_task_done(callback, env.dao, env.events, env.svc, env.user, L10N)
    return callback


async def _undo(env, reminder, suffix=""):
    callback = _callback(f"done_undo_{reminder.id}{suffix}")
    await reminders_completion.callback_done_undo(callback, env.dao, env.events, env.svc, env.user, L10N)
    return callback


def _job_time(env, job_id) -> datetime | None:
    job = env.aps.get_job(str(job_id))
    return job.trigger.run_date.astimezone(timezone.utc).replace(tzinfo=None) if job else None


def _assert_next_in_ten_days(env, reminder, due) -> None:
    expected = datetime.combine((_now() + timedelta(days=10)).date(), due.time())
    assert reminder.status == "pending"
    assert reminder.execution_time == expected
    assert _job_time(env, reminder.id) == expected


# --- #1: every answer moves the reminder on -------------------------------

async def test_not_done_moves_on_without_a_completion(env) -> None:
    due = _now() - timedelta(hours=1)
    reminder = await _add(env, due, remind_before_minutes=60)
    await reminders_completion.callback_not_relevant(
        _callback(f"not_relevant_{reminder.id}_{_ts(due)}"), env.dao, env.svc, env.user, L10N
    )
    _assert_next_in_ten_days(env, reminder, due)
    assert reminder.completed_at is None
    assert _job_time(env, f"pre_{reminder.id}") == reminder.execution_time - timedelta(hours=1)


@pytest.mark.parametrize("via", ["not_today", "wrapup"])
async def test_habit_not_today_moves_on(env, via) -> None:
    due = _now() - timedelta(hours=1)
    habit = await _add(env, due, is_habit=True, habit_active_due_at=due, habit_streak_current=3)
    if via == "not_today":
        await habits.cb_not_today(
            _callback(f"not_today_{habit.id}_{_ts(due)}"), env.dao, env.events, env.svc, env.user, L10N
        )
    else:
        await reminders_completion.callback_wrapup_not_done(
            _callback(f"wrap_not_done_{habit.id}"), env.dao, env.events, env.user, L10N, env.svc
        )
    _assert_next_in_ten_days(env, habit, due)
    assert habit.habit_streak_current == 0
    assert habit.completed_at is None


async def test_wrapup_done_and_daily_habit_done_move_on(env) -> None:
    due = _now() - timedelta(minutes=5)
    task = await _add(env, due)
    status, _ = await reminders_completion._mark_wrapup_task_done(
        task.id, reminder_dao=env.dao, habit_event_dao=env.events, scheduler_service=env.svc, user_id=1, user_tz="UTC"
    )
    assert status == "marked"
    _assert_next_in_ten_days(env, task, due)

    habit = await _add(env, due, is_habit=True, habit_active_due_at=due)
    assert await set_daily_completion(env.dao, env.events, habit, env.user, due)
    assert habit.execution_time > _now() + timedelta(days=9)
    assert habit.habit_streak_current == 1
    assert await set_daily_completion(env.dao, env.events, habit, env.user, due, undo=True)
    assert habit.execution_time == due
    assert habit.habit_streak_current == 0


async def test_recovery_done_all_moves_on(env) -> None:
    due = _now() - timedelta(hours=2)
    reminder = await _add(env, due, remind_before_minutes=30)
    await reminders_listing.callback_recovery_done_all(
        _callback("recovery_done_all"), env.dao, env.events, env.svc, env.user, L10N
    )
    _assert_next_in_ten_days(env, reminder, due)
    assert env.aps.get_job(f"pre_{reminder.id}") is not None


async def test_sweeper_does_not_miss_an_open_cycle(env) -> None:
    due = _now() - timedelta(days=11)
    habit = await _add(
        env, due, is_habit=True, habit_active_due_at=due, created_at=due - timedelta(days=1), habit_streak_current=2,
        rrule_string="FREQ=DAILY;INTERVAL=10",
    )
    await _sweep_fixed_habits(env.session, env.dao, env.events, env.user)
    await env.session.commit()
    assert (await env.session.scalars(select(HabitEvent))).all() == []
    await _done(env, habit, f"_{_ts(due)}")
    _assert_next_in_ten_days(env, habit, due)


async def test_failed_commit_leaves_the_jobs_alone(env, monkeypatch) -> None:
    due = _now() - timedelta(hours=1)
    reminder = await _add(env, due)
    monkeypatch.setattr(env.session, "commit", AsyncMock(side_effect=RuntimeError("disk full")))
    with pytest.raises(RuntimeError):
        await _done(env, reminder, f"_{_ts(due)}")
    assert env.aps.get_job(str(reminder.id)) is None


# --- #5: undo and buttons of earlier notifications --------------------------

async def test_undo_restores_the_overdue_cycle(env) -> None:
    due = _now() - timedelta(hours=1)
    reminder = await _add(env, due, remind_before_minutes=30)
    done = await _done(env, reminder, f"_{_ts(due)}")
    buttons = [
        b.callback_data for row in done.message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard for b in row
    ]
    assert f"done_undo_{reminder.id}_{_ts(due)}" in buttons

    await _undo(env, reminder, f"_{_ts(due)}")
    assert reminder.execution_time == due
    assert reminder.completed_at is None
    assert _now() + timedelta(minutes=13) < _job_time(env, reminder.id) < _now() + timedelta(minutes=16)
    assert env.aps.get_job(f"pre_{reminder.id}") is None

    await _done(env, reminder, f"_{_ts(due)}")
    _assert_next_in_ten_days(env, reminder, due)


async def test_undo_changes_nothing_once_the_schedule_moved(env) -> None:
    due = _now() - timedelta(hours=1)
    reminder = await _add(env, due)
    await _done(env, reminder, f"_{_ts(due)}")
    reminder.execution_time = edited = _now() + timedelta(days=3)
    await env.session.commit()
    callback = await _undo(env, reminder, f"_{_ts(due)}")
    assert reminder.execution_time == edited
    callback.answer.assert_awaited_once_with(L10N["context_expired"], show_alert=True)


async def test_habit_undo_removes_its_event(env) -> None:
    due = _now() - timedelta(hours=1)
    habit = await _add(env, due, is_habit=True, habit_active_due_at=due)
    await _done(env, habit, f"_{_ts(due)}")
    _assert_next_in_ten_days(env, habit, due)
    await _undo(env, habit, f"_{_ts(due)}")
    assert habit.execution_time == due
    assert habit.habit_streak_current == 0
    assert (await env.session.scalars(select(HabitEvent))).all() == []


async def test_old_notification_does_not_close_the_next_cycle(env) -> None:
    due = _now() - timedelta(hours=1)
    reminder = await _add(env, due)
    await _done(env, reminder, f"_{_ts(due)}")
    after = reminder.execution_time
    callback = await _done(env, reminder, f"_{_ts(due)}")
    assert reminder.execution_time == after
    callback.answer.assert_awaited_once_with(L10N["already_done"])

    stale = _callback(f"not_relevant_{reminder.id}_{_ts(due) - 86400}")
    await reminders_completion.callback_not_relevant(stale, env.dao, env.svc, env.user, L10N)
    assert reminder.execution_time == after
    stale.answer.assert_awaited_once_with(L10N["context_expired"], show_alert=True)


async def test_fired_notification_labels_its_cycle(env) -> None:
    due = _now() - timedelta(minutes=1)
    reminder = await _add(env, due, last_fired_at=None)
    await env.svc._execute_reminder(reminder.id)
    data = [
        b.callback_data for row in env.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard for b in row
    ]
    assert f"done_task_{reminder.id}_{_ts(due)}" in data
    assert f"not_relevant_{reminder.id}_{_ts(due)}" in data


# --- #6: the end of the series and month arithmetic -------------------------

async def test_count_runs_out(env) -> None:
    due = _now() - timedelta(hours=1)
    reminder = await _add(env, due, rrule_string="FREQ=DAILY;INTERVAL=10;COUNT=2")
    await _done(env, reminder, f"_{_ts(due)}")
    _assert_next_in_ten_days(env, reminder, due)
    assert reminder.rrule_string.endswith("COUNT=1")

    last = reminder.execution_time
    await _done(env, reminder, f"_{_ts(last)}")
    assert reminder.status == "completed"
    assert env.aps.get_job(str(reminder.id)) is None

    await _undo(env, reminder, f"_{_ts(last)}")
    assert reminder.status == "pending"
    assert reminder.execution_time == last
    assert _job_time(env, reminder.id) == last


async def test_until_completes_the_series(env) -> None:
    due = _now() - timedelta(hours=1)
    until = (_now() + timedelta(days=5)).strftime("%Y%m%dT%H%M%S")
    reminder = await _add(env, due, rrule_string=f"FREQ=DAILY;INTERVAL=10;UNTIL={until}")
    await _done(env, reminder, f"_{_ts(due)}")
    assert reminder.status == "completed"


@pytest.mark.parametrize(
    ("rule", "due", "done", "expected"),
    [
        ("FREQ=MONTHLY", datetime(2027, 1, 31, 9), datetime(2027, 1, 31, 10), datetime(2027, 2, 28, 9)),
        ("FREQ=MONTHLY;INTERVAL=3", datetime(2026, 11, 30, 9), datetime(2026, 11, 30, 9, 5), datetime(2027, 2, 28, 9)),
        ("FREQ=YEARLY", datetime(2028, 2, 29, 9), datetime(2028, 2, 29, 9, 5), datetime(2029, 2, 28, 9)),
        ("FREQ=MONTHLY;UNTIL=20270215T000000", datetime(2027, 1, 31, 9), datetime(2027, 1, 31, 10), None),
        ("FREQ=DAILY;INTERVAL=2", datetime(2027, 1, 10, 9), datetime(2027, 1, 7, 10), datetime(2027, 1, 11, 9)),
    ],
)
def test_next_after_completion(rule, due, done, expected) -> None:
    assert next_occurrence_after_completion_utc(rule, due, "UTC", done) == expected


async def test_switching_the_mode_on_keeps_the_remaining_count(env) -> None:
    start = _now() + timedelta(hours=1) - timedelta(days=3)
    reminder = await _add(
        env, start + timedelta(days=3), rrule_string="FREQ=DAILY;COUNT=5", rrule_dtstart=start,
        repeat_after_completion=False,
    )
    await reminders_repeat.callback_rrb_toggle_mode(
        _callback(f"rrb_mode_{reminder.id}"), env.dao, env.user, L10N, env.svc
    )
    assert reminder.repeat_after_completion is True
    assert reminder.rrule_string == "FREQ=DAILY;COUNT=2"


# --- #7: settings and moving house do not swallow an open cycle -------------

async def test_settings_do_not_move_an_unanswered_cycle(env) -> None:
    due = _now() - timedelta(hours=1)
    reminder = await _add(env, due, is_nagging=True, nagging_max_repeats=3)
    _reschedule_current_execution(reminder, env.user, env.svc)
    assert reminder.execution_time == due
    assert env.aps.get_job(str(reminder.id)) is None
    assert env.aps.get_job(f"nag_{reminder.id}") is not None


@pytest.mark.parametrize("new_tz", ["America/New_York", "Asia/Tokyo"])
async def test_timezone_change_keeps_an_unanswered_habit_open(env, new_tz) -> None:
    due = _now() - timedelta(hours=1)
    habit = await _add(env, due, is_habit=True, habit_active_due_at=due)
    plan = build_migration_plan([habit], "UTC", new_tz)
    migrated, kept = await apply_migration(plan, {habit.id}, env.dao, env.svc, new_tz)
    await env.session.commit()
    assert len(migrated) == 1 and kept == []
    assert habit.execution_time <= _now()
    assert habit.last_fired_at >= habit.execution_time
    assert env.aps.get_job(str(habit.id)) is None
    # A restart must not ring for it again either.
    await env.svc.reconcile_jobs_with_db()
    assert env.aps.get_job(str(habit.id)) is None


async def test_nothing_to_reopen(env) -> None:
    reminder = await _add(env, _now() - timedelta(hours=1))
    assert await reopen_cycle(env.dao, reminder) is False
