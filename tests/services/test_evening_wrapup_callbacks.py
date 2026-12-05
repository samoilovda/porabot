"""Tests for evening wrap-up inline callbacks (wrap_done_*, wrap_not_done_*, wrap_selected).

Reproduces the owner's bug report (Spanish UI, 23:45):
  - Evening brief shows 1 completed ("🛌 Rest") and 1 overdue ("Update Corriente").
  - Tapping "✅ Sí" (wrap_done_<id>) must mark the task done in DB, redraw the summary
    text (updated Done/Pending counters and checkmark), remove that task's button row,
    remove the keyboard completely once all items are resolved, and answer the callback
    with a short confirmation.
  - Same for "❌ No" (wrap_not_done_<id>) for habits and plain tasks.
  - Repeated taps, legacy wrap_selected buttons, and taps on deleted/foreign tasks
    must succeed without error and always answer the callback with short feedback.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.database.dao.habit_event import HabitEventDAO
from bot.database.dao.reminder import ReminderDAO
from bot.database.engine import Base
from bot.database.models import User
from bot.handlers.reminders_completion import (
    callback_wrapup_done,
    callback_wrapup_not_done,
    callback_wrapup_selected,
)
from bot.keyboards.inline import get_evening_wrapup_keyboard
from bot.lexicon import get_l10n


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


def _scheduler():
    return SimpleNamespace(
        remove_reminder_job=MagicMock(),
        remove_nagging_job=MagicMock(),
        remove_snooze_job=MagicMock(),
    )


def _callback(data: str, reply_markup, *, msg_date: datetime | None = None):
    message = SimpleNamespace(
        text="🌙 Resumen del día",
        date=msg_date or datetime.now(timezone.utc),
        reply_markup=reply_markup,
        edit_text=AsyncMock(),
        edit_reply_markup=AsyncMock(),
    )
    return SimpleNamespace(data=data, message=message, answer=AsyncMock())


async def test_wrapup_done_redraws_summary_and_removes_keyboard_when_last(session) -> None:
    """Owner bug scenario: Spanish brief with 1 done + 1 overdue; tapping Sí updates
    DB, redraws text (Hechas: 2, Pendientes/Perdidas: 0, ✅ ~Update Corriente~),
    removes the keyboard completely, and answers with a short confirmation."""
    l10n = get_l10n("es")
    user = User(id=1, timezone="UTC", language="es", show_utc_offset=False)
    session.add(user)
    await session.flush()

    dao = ReminderDAO(session)
    events = HabitEventDAO(session)
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    done_task = await dao.create_reminder(
        user_id=1, text="🛌 Rest", execution_time=now_naive - timedelta(minutes=45)
    )
    await dao.mark_done(done_task.id)
    overdue_task = await dao.create_reminder(
        user_id=1, text="Update Corriente", execution_time=now_naive - timedelta(minutes=30)
    )
    await session.commit()

    markup = get_evening_wrapup_keyboard([overdue_task], l10n)
    assert len(markup.inline_keyboard[0]) == 3

    cb = _callback(f"wrap_done_{overdue_task.id}", markup)
    sched = _scheduler()
    await callback_wrapup_done(cb, dao, events, sched, user, l10n)

    refreshed = await dao.get_by_id(overdue_task.id)
    assert refreshed.status == "completed"
    sched.remove_reminder_job.assert_called_once_with(overdue_task.id)
    sched.remove_nagging_job.assert_called_once_with(overdue_task.id)
    sched.remove_snooze_job.assert_called_once_with(overdue_task.id)

    # Message text MUST be redrawn (not just edit_reply_markup!)
    cb.message.edit_text.assert_awaited_once()
    new_text = cb.message.edit_text.await_args.args[0]
    new_markup = cb.message.edit_text.await_args.kwargs.get("reply_markup")
    assert l10n["brief_evening_done"].format(count=2) in new_text
    assert l10n["brief_evening_pending"].format(count=0).strip() in new_text
    assert "✅ Update Corriente (" in new_text
    assert "❌ Update Corriente" not in new_text
    # All items resolved -> keyboard removed completely (not replaced with 2 buttons!)
    assert new_markup is None

    cb.answer.assert_awaited_once()
    assert cb.answer.await_args.args[0] == l10n["wrapup_done_saved"]


async def test_wrapup_done_keeps_other_unresolved_task_buttons(session) -> None:
    """When 2 overdue tasks exist and user resolves 1, only that task's row disappears."""
    l10n = get_l10n("en")
    user = User(id=2, timezone="UTC", language="en", show_utc_offset=False)
    session.add(user)
    await session.flush()

    dao = ReminderDAO(session)
    events = HabitEventDAO(session)
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    t1 = await dao.create_reminder(user_id=2, text="Task A", execution_time=now_naive - timedelta(minutes=30))
    t2 = await dao.create_reminder(user_id=2, text="Task B", execution_time=now_naive - timedelta(minutes=20))
    await session.commit()

    markup = get_evening_wrapup_keyboard([t1, t2], l10n)
    cb = _callback(f"wrap_done_{t1.id}", markup)
    await callback_wrapup_done(cb, dao, events, _scheduler(), user, l10n)

    cb.message.edit_text.assert_awaited_once()
    new_text = cb.message.edit_text.await_args.args[0]
    new_markup = cb.message.edit_text.await_args.kwargs.get("reply_markup")
    assert l10n["brief_evening_done"].format(count=1) in new_text
    assert l10n["brief_evening_pending"].format(count=1).strip() in new_text
    assert new_markup is not None
    assert len(new_markup.inline_keyboard) == 1
    row_cbs = [btn.callback_data for btn in new_markup.inline_keyboard[0]]
    assert row_cbs == [f"wrap_task_{t2.id}", f"wrap_done_{t2.id}", f"wrap_not_done_{t2.id}"]


async def test_wrapup_not_done_habit_and_plain_task_redraw_and_clear_keyboard(session) -> None:
    l10n = get_l10n("ru")
    user = User(id=3, timezone="UTC", language="ru", show_utc_offset=False)
    session.add(user)
    await session.flush()

    dao = ReminderDAO(session)
    events = HabitEventDAO(session)
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    habit = await dao.create_reminder(
        user_id=3,
        text="Медитация",
        execution_time=now_naive - timedelta(minutes=40),
        is_recurring=True,
        rrule_string="FREQ=DAILY",
        is_habit=True,
    )
    plain = await dao.create_reminder(
        user_id=3,
        text="Позвонить маме",
        execution_time=now_naive - timedelta(minutes=20),
    )
    await session.commit()

    markup = get_evening_wrapup_keyboard([habit, plain], l10n)
    sched = _scheduler()
    cb1 = _callback(f"wrap_not_done_{habit.id}", markup)
    await callback_wrapup_not_done(cb1, dao, events, user, l10n, scheduler_service=sched)

    # Habit recorded as not_today and hidden from today's pending
    habit_events = await events.get_events_for_reminder(habit.id)
    assert len(habit_events) == 1 and habit_events[0].outcome == "not_today"
    cb1.message.edit_text.assert_awaited_once()
    new_text1 = cb1.message.edit_text.await_args.args[0]
    new_markup1 = cb1.message.edit_text.await_args.kwargs.get("reply_markup")
    assert l10n["brief_evening_pending"].format(count=1).strip() in new_text1
    assert "Медитация" not in new_text1
    assert new_markup1 is not None and len(new_markup1.inline_keyboard) == 1
    assert new_markup1.inline_keyboard[0][1].callback_data == f"wrap_done_{plain.id}"
    cb1.answer.assert_awaited_once_with(l10n["wrapup_not_done_saved"])

    # Now tap "Not done" for the plain task -> row removed, keyboard becomes None
    cb2 = _callback(f"wrap_not_done_{plain.id}", new_markup1)
    await callback_wrapup_not_done(cb2, dao, events, user, l10n, scheduler_service=sched)
    cb2.message.edit_text.assert_awaited_once()
    assert cb2.message.edit_text.await_args.kwargs.get("reply_markup") is None
    cb2.answer.assert_awaited_once_with(l10n["wrapup_not_done_saved"])


async def test_wrapup_repeat_tap_deleted_task_and_legacy_wrap_selected_no_error(session) -> None:
    l10n = get_l10n("es")
    user = User(id=4, timezone="UTC", language="es", show_utc_offset=False)
    session.add(user)
    await session.flush()

    dao = ReminderDAO(session)
    events = HabitEventDAO(session)
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    task = await dao.create_reminder(
        user_id=4, text="Already done", execution_time=now_naive - timedelta(minutes=25)
    )
    await dao.mark_done(task.id)
    await session.commit()

    # 1. Repeat tap on already-completed task
    markup = get_evening_wrapup_keyboard([task], l10n)
    cb_dup = _callback(f"wrap_done_{task.id}", markup)
    await callback_wrapup_done(cb_dup, dao, events, _scheduler(), user, l10n)
    cb_dup.message.edit_text.assert_awaited_once()
    assert cb_dup.message.edit_text.await_args.kwargs.get("reply_markup") is None
    cb_dup.answer.assert_awaited_once_with(l10n["already_done"])

    # 2. Tap on deleted task (non-existent ID)
    fake_markup = get_evening_wrapup_keyboard([SimpleNamespace(id=99999, reminder_text="Ghost")], l10n)
    cb_del = _callback("wrap_done_99999", fake_markup)
    await callback_wrapup_done(cb_del, dao, events, _scheduler(), user, l10n)
    cb_del.message.edit_text.assert_awaited_once()
    assert cb_del.message.edit_text.await_args.kwargs.get("reply_markup") is None
    cb_del.answer.assert_awaited_once_with(l10n["item_not_found"])

    # 3. Tap on wrap_not_done for deleted task
    cb_del_nd = _callback("wrap_not_done_99999", fake_markup)
    await callback_wrapup_not_done(cb_del_nd, dao, events, user, l10n)
    cb_del_nd.message.edit_text.assert_awaited_once()
    assert cb_del_nd.message.edit_text.await_args.kwargs.get("reply_markup") is None
    cb_del_nd.answer.assert_awaited_once_with(l10n["item_not_found"])

    # 4. Legacy wrap_selected button (the 2-button screenshot state from before this fix)
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    legacy_markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Already done", callback_data=f"wrap_task_{task.id}"),
                InlineKeyboardButton(text=l10n["btn_done_short"], callback_data="wrap_selected"),
            ]
        ]
    )
    cb_legacy = _callback("wrap_selected", legacy_markup)
    await callback_wrapup_selected(cb_legacy, dao, user, l10n)
    cb_legacy.message.edit_text.assert_awaited_once()
    assert cb_legacy.message.edit_text.await_args.kwargs.get("reply_markup") is None
    cb_legacy.answer.assert_awaited_once()
    assert cb_legacy.answer.await_args.args[0]  # non-empty short confirmation
