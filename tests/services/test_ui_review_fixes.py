"""Failing-first regression tests for every high and medium defect found in
docs/reviews/2026-12-05-ui-review.md."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.database.dao.habit_event import HabitEventDAO
from bot.database.dao.reminder import ReminderDAO
from bot.database.engine import Base
from bot.database.models import User
from bot.handlers.commands import callback_cancel, callback_set_lang
from bot.handlers.experience import habit_action, navigate, task_action
from bot.handlers.habits import (
    cb_fluid_done,
    cb_fluid_pick_custom,
    cb_fluid_pick_time,
    cb_habit_cancel,
    cb_not_today,
    change_habit_time,
    confirm_habit_time,
)
from bot.handlers.recovery_review import batch_action
from bot.handlers.reminders_completion import callback_not_relevant, callback_task_done
from bot.handlers.reminders_listing import (
    callback_close_tasks,
    callback_show_completed,
    callback_undo_delete,
)
from bot.handlers.reminders_repeat import callback_rrb_daily
from bot.handlers.reminders_shared import _save_and_show_edit
from bot.handlers.reminders_snooze import callback_snooze_act, callback_snooze_show
from bot.handlers.reminders_wizard import (
    callback_edit_scope,
    callback_parse_confirm_yes,
    callback_series_confirm,
    callback_time_selected,
)
from bot.handlers.settings.notifications import callback_quiet_toggle
from bot.keyboards.inline import get_fluid_completion_keyboard
from bot.lexicon import get_l10n
from bot.services.ui_context import create_context


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


def _sched():
    return SimpleNamespace(
        schedule_reminder=MagicMock(),
        schedule_snooze=MagicMock(),
        remove_reminder_job=MagicMock(),
        remove_nagging_job=MagicMock(),
        remove_snooze_job=MagicMock(),
        get_snooze_job=MagicMock(return_value=None),
        get_snooze_cycle_due_ts=MagicMock(return_value=None),
    )


def _state(initial: dict | None = None):
    data = dict(initial or {})
    st = SimpleNamespace(
        get_data=AsyncMock(side_effect=lambda: dict(data)),
        update_data=AsyncMock(side_effect=lambda **kw: data.update(kw)),
        set_state=AsyncMock(),
        get_state=AsyncMock(return_value=None),
        clear=AsyncMock(side_effect=lambda: data.clear()),
        _data=data,
    )
    return st


# --- Finding #2: snooze on already-completed one-off task --------------------


async def test_snooze_act_rejects_already_completed_one_off_and_clears_markup(session) -> None:
    l10n = get_l10n("en")
    user = User(id=10, timezone="UTC", language="en")
    session.add(user)
    await session.flush()
    dao = ReminderDAO(session)
    r = await dao.create_reminder(
        user_id=10, text="Buy milk", execution_time=datetime.now(timezone.utc).replace(tzinfo=None)
    )
    await dao.mark_done(r.id)
    await session.commit()

    sched = _sched()
    msg = SimpleNamespace(text="Buy milk", caption=None, reply_markup=None, edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
    cb = SimpleNamespace(data=f"snooze_act_{r.id}_15m", message=msg, answer=AsyncMock())

    await callback_snooze_act(cb, dao, sched, _state(), user, l10n)

    sched.schedule_reminder.assert_not_called()
    msg.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    cb.answer.assert_awaited_once_with(l10n["already_done"])


# --- Finding #3: repeat builder preset does not fail on message not modified -


async def test_repeat_builder_preset_updates_text_and_tolerates_not_modified(session) -> None:
    l10n = get_l10n("en")
    user = User(id=11, timezone="UTC", language="en")
    session.add(user)
    await session.flush()
    dao = ReminderDAO(session)
    future = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=2)
    r = await dao.create_reminder(user_id=11, text="Standup", execution_time=future)
    await session.commit()

    # First tap: text includes current rule (not just static title)
    msg1 = SimpleNamespace(
        message_id=1,
        chat=SimpleNamespace(id=11),
        edit_text=AsyncMock(),
    )
    cb1 = SimpleNamespace(data=f"rrb_daily_{r.id}", message=msg1, answer=AsyncMock())
    await callback_rrb_daily(cb1, dao, _sched(), user, l10n)
    assert l10n["repeat_day"] in msg1.edit_text.await_args.args[0]
    cb1.answer.assert_awaited_once_with(l10n["repeat_saved"])

    # Second tap on same preset: Telegram raises "message is not modified" -> must still answer cleanly
    msg2 = SimpleNamespace(
        message_id=1,
        chat=SimpleNamespace(id=11),
        edit_text=AsyncMock(side_effect=TelegramBadRequest(method=None, message="Bad Request: message is not modified")),
    )
    cb2 = SimpleNamespace(data=f"rrb_daily_{r.id}", message=msg2, answer=AsyncMock())
    await callback_rrb_daily(cb2, dao, _sched(), user, l10n)
    cb2.answer.assert_awaited_once_with(l10n["repeat_saved"])


# --- Finding #4: cb_fluid_done keeps other pending fluid habit buttons -------


async def test_fluid_done_removes_only_tapped_habit_button(session) -> None:
    l10n = get_l10n("en")
    user = User(id=12, timezone="UTC", language="en")
    session.add(user)
    await session.flush()
    dao = ReminderDAO(session)
    events = HabitEventDAO(session)
    due = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=365)
    h1 = await dao.create_reminder(user_id=12, text="Read", execution_time=due, is_fluid_habit=True)
    h2 = await dao.create_reminder(user_id=12, text="Walk", execution_time=due, is_fluid_habit=True)
    await session.commit()

    markup = get_fluid_completion_keyboard([h1, h2], l10n)
    msg = SimpleNamespace(reply_markup=markup, edit_reply_markup=AsyncMock())
    cb = SimpleNamespace(data=f"fluid_done_{h1.id}", message=msg, answer=AsyncMock())

    await cb_fluid_done(cb, dao, events, user, l10n)

    msg.edit_reply_markup.assert_awaited_once()
    remaining = msg.edit_reply_markup.await_args.kwargs["reply_markup"]
    assert remaining is not None
    assert len(remaining.inline_keyboard) == 1
    assert remaining.inline_keyboard[0][0].callback_data == f"fluid_done_{h2.id}"


# --- Finding #5: experience Refresh button tolerates message not modified ----


async def test_experience_navigate_tolerates_message_not_modified(session) -> None:
    l10n = get_l10n("en")
    user = User(id=13, timezone="UTC", language="en")
    session.add(user)
    await session.flush()
    dao = ReminderDAO(session)
    ctx = await create_context(session, 13, "list", {"kind": "all", "query": None})
    await session.commit()

    msg = SimpleNamespace(
        message_id=10,
        edit_text=AsyncMock(side_effect=TelegramBadRequest(method=None, message="Bad Request: message is not modified")),
    )
    cb = SimpleNamespace(data=f"nav:{ctx.token}:0", message=msg, answer=AsyncMock())
    await navigate(cb, dao, user, l10n, _state())
    cb.answer.assert_awaited_once()


# --- Finding #6: habit_action undo answers with undo text, not btn_done ------


async def test_habit_action_undo_answers_with_undo_message(session) -> None:
    l10n = get_l10n("en")
    user = User(id=14, timezone="UTC", language="en")
    session.add(user)
    await session.flush()
    dao = ReminderDAO(session)
    events = HabitEventDAO(session)
    due = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=365)
    h = await dao.create_reminder(user_id=14, text="Journal", execution_time=due, is_fluid_habit=True)
    today_iso = datetime.now(timezone.utc).date().isoformat()
    await session.commit()

    # Mark done first
    cb_done = SimpleNamespace(answer=AsyncMock())
    await habit_action(cb_done, h, [today_iso], "habitdone", dao, events, _sched(), user, l10n)
    cb_done.answer.assert_awaited_once_with(l10n["btn_done"])

    # Undo -> must NOT answer with btn_done ("✅ Done!")
    cb_undo = SimpleNamespace(answer=AsyncMock())
    await habit_action(cb_undo, h, [today_iso], "habitundo", dao, events, _sched(), user, l10n)
    cb_undo.answer.assert_awaited_once_with(l10n["done_undo_done"])


# --- Finding #7: task_action redraws list when task is deleted/already done --


async def test_experience_task_action_redraws_list_on_deleted_or_completed_task(session) -> None:
    l10n = get_l10n("en")
    user = User(id=15, timezone="UTC", language="en")
    session.add(user)
    await session.flush()
    dao = ReminderDAO(session)
    events = HabitEventDAO(session)
    ctx = await create_context(session, 15, "list", {"kind": "all", "query": None})
    await session.commit()

    msg = SimpleNamespace(message_id=20, edit_text=AsyncMock())
    cb = SimpleNamespace(data=f"ux:{ctx.token}:0:detail:99999", message=msg, answer=AsyncMock())
    await task_action(cb, _state(), dao, events, _sched(), user, l10n)

    cb.answer.assert_awaited_once_with(l10n["item_not_found"], show_alert=True)
    msg.edit_text.assert_awaited_once()  # list redrawn without stale entry


# --- Finding #8: quiet_toggle updates message text too -----------------------


async def test_quiet_toggle_updates_settings_text_and_markup() -> None:
    l10n = get_l10n("en")
    user = SimpleNamespace(
        id=16,
        timezone="UTC",
        quiet_hours_enabled=False,
        quiet_hours_start="23:00",
        quiet_hours_end="07:00",
        quiet_hours_weekend_enabled=False,
        quiet_hours_weekend_start="23:00",
        quiet_hours_weekend_end="10:00",
        quiet_hours_habits_exempt=False,
    )
    user_dao = SimpleNamespace(update_settings=AsyncMock())
    msg = SimpleNamespace(message_id=30, edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
    cb = SimpleNamespace(data="quiet_toggle", message=msg, answer=AsyncMock())

    await callback_quiet_toggle(cb, user, user_dao, l10n, _state())

    msg.edit_text.assert_awaited_once()
    assert l10n["status_on"] in msg.edit_text.await_args.args[0]
    cb.answer.assert_awaited_once()


# --- Finding #9: recovery batch repeat-tap shows right action & not "processing"


async def test_recovery_batch_repeat_tap_uses_snooze_message_and_handles_processing(session) -> None:
    l10n = get_l10n("en")
    user = User(id=17, timezone="UTC", language="en")
    session.add(user)
    await session.flush()
    dao = ReminderDAO(session)
    events = HabitEventDAO(session)

    ctx_snooze = await create_context(session, 17, "batch", {"items": [], "action": "snooze"})
    ctx_snooze.result = "3"
    ctx_proc = await create_context(session, 17, "batch", {"items": [], "action": "done"})
    ctx_proc.result = "processing"
    await session.commit()

    cb1 = SimpleNamespace(data=f"batch:{ctx_snooze.token}:apply:0", message=SimpleNamespace(), answer=AsyncMock())
    await batch_action(cb1, dao, events, _sched(), user, l10n)
    cb1.answer.assert_awaited_once_with(l10n["recovery_snooze_all_done"].format(count="3"), show_alert=True)

    cb2 = SimpleNamespace(data=f"batch:{ctx_proc.token}:apply:0", message=SimpleNamespace(), answer=AsyncMock())
    await batch_action(cb2, dao, events, _sched(), user, l10n)
    cb2.answer.assert_awaited_once_with(l10n["already_done"], show_alert=True)


# --- Finding #10: stale notification keyboard removed on already_done/deleted -


async def test_notification_done_and_not_today_strip_keyboard_when_already_resolved(session) -> None:
    l10n = get_l10n("en")
    user = User(id=18, timezone="UTC", language="en")
    session.add(user)
    await session.flush()
    dao = ReminderDAO(session)
    events = HabitEventDAO(session)
    due = datetime.now(timezone.utc).replace(tzinfo=None)
    r = await dao.create_reminder(user_id=18, text="Take pills", execution_time=due)
    await dao.mark_done(r.id)
    await session.commit()

    msg = SimpleNamespace(text="Take pills", edit_reply_markup=AsyncMock())
    cb = SimpleNamespace(data=f"done_task_{r.id}", message=msg, answer=AsyncMock())
    await callback_task_done(cb, dao, events, _sched(), user, l10n)
    msg.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    cb.answer.assert_awaited_once_with(l10n["already_done"])

    # Deleted habit on not_today_
    msg2 = SimpleNamespace(text="Habit", edit_reply_markup=AsyncMock())
    cb2 = SimpleNamespace(data="not_today_99999", message=msg2, answer=AsyncMock())
    await cb_not_today(cb2, dao, events, _sched(), user, l10n)
    msg2.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    cb2.answer.assert_awaited_once_with(l10n["item_not_found"], show_alert=True)


# --- Finding #11: callback_snooze_show checks ownership & completed status ---


async def test_snooze_show_checks_owner_and_completed_status(session) -> None:
    l10n = get_l10n("en")
    u1 = User(id=19, timezone="UTC", language="en")
    u2 = User(id=20, timezone="UTC", language="en")
    session.add_all([u1, u2])
    await session.flush()
    dao = ReminderDAO(session)
    r = await dao.create_reminder(
        user_id=19, text="Private", execution_time=datetime.now(timezone.utc).replace(tzinfo=None)
    )
    await session.commit()

    msg = SimpleNamespace(edit_reply_markup=AsyncMock())
    cb = SimpleNamespace(data=f"snooze_show_{r.id}", message=msg, answer=AsyncMock())
    await callback_snooze_show(cb, l10n, reminder_dao=dao, user=u2)
    cb.answer.assert_awaited_once_with(l10n["item_not_found"], show_alert=True)
    # Must NOT attach snooze keyboard for another user's task!
    assert msg.edit_reply_markup.await_args is None or msg.edit_reply_markup.await_args.kwargs.get("reply_markup") is None


# --- Finding #12: cb_fluid_pick_custom checks ownership before FSM -----------


async def test_fluid_pick_custom_checks_ownership_before_entering_fsm(session) -> None:
    l10n = get_l10n("en")
    user = User(id=21, timezone="UTC", language="en")
    session.add(user)
    await session.commit()
    dao = ReminderDAO(session)
    st = _state()
    msg = SimpleNamespace(answer=AsyncMock(), edit_reply_markup=AsyncMock())
    cb = SimpleNamespace(data="fluid_pick_custom_99999", message=msg, answer=AsyncMock())

    await cb_fluid_pick_custom(cb, st, l10n, reminder_dao=dao, user=user)

    st.set_state.assert_not_awaited()
    msg.answer.assert_not_awaited()
    msg.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    cb.answer.assert_awaited_once_with(l10n["item_not_found"], show_alert=True)


# --- Finding #13: cb_fluid_pick_time checks already_done & updates text ------


async def test_fluid_pick_time_rejects_already_done_today(session) -> None:
    l10n = get_l10n("en")
    user = User(id=22, timezone="UTC", language="en")
    session.add(user)
    await session.flush()
    dao = ReminderDAO(session)
    h = await dao.create_reminder(
        user_id=22,
        text="Stretch",
        execution_time=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=365),
        is_fluid_habit=True,
        fluid_mode="ask_time",
    )
    await dao.mark_owned_fluid_habit_done_today(h, "UTC")
    await session.commit()

    sched = _sched()
    msg = SimpleNamespace(text="Pick time", edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
    cb = SimpleNamespace(data=f"fluid_pick_{h.id}_2359", message=msg, answer=AsyncMock())

    await cb_fluid_pick_time(cb, dao, sched, user, l10n)

    sched.schedule_reminder.assert_not_called()
    msg.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    cb.answer.assert_awaited_once_with(l10n["already_done"])


# --- Finding #14: confirmation keyboards stripped after action ---------------


async def test_habit_and_wizard_confirmations_strip_inline_keyboard(session) -> None:
    l10n = get_l10n("en")
    user = User(id=23, timezone="UTC", language="en")
    session.add(user)
    await session.flush()
    dao = ReminderDAO(session)

    # change_habit_time strips keyboard
    msg_ch = SimpleNamespace(answer=AsyncMock(), edit_reply_markup=AsyncMock())
    cb_ch = SimpleNamespace(data="habit_time_change", message=msg_ch, answer=AsyncMock())
    await change_habit_time(cb_ch, _state(), l10n)
    msg_ch.edit_reply_markup.assert_awaited_once_with(reply_markup=None)

    # confirm_habit_time strips keyboard
    ctx = await create_context(session, 23, "habit_create", {})
    await session.commit()
    future_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    st = _state({"habit_text": "Drink", "habit_pending_time": future_iso, "habit_confirm_token": ctx.token})
    msg_cf = SimpleNamespace(answer=AsyncMock(), edit_reply_markup=AsyncMock())
    cb_cf = SimpleNamespace(data=f"habit_time_confirm:{ctx.token}", message=msg_cf, answer=AsyncMock())
    await confirm_habit_time(cb_cf, st, user, dao, _sched(), l10n)
    msg_cf.edit_reply_markup.assert_awaited_once_with(reply_markup=None)

    # callback_edit_scope & callback_series_confirm strip keyboard
    r = await dao.create_reminder(
        user_id=23,
        text="Weekly",
        execution_time=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=3),
        is_recurring=True,
        rrule_string="FREQ=DAILY",
    )
    await session.commit()
    st_scope = _state({"scope_nonce": "abcd", "edit_reminder_id": r.id})
    msg_sc = SimpleNamespace(answer=AsyncMock(), edit_reply_markup=AsyncMock())
    cb_sc = SimpleNamespace(data="edit_scope:abcd:one", message=msg_sc, answer=AsyncMock())
    await callback_edit_scope(cb_sc, st_scope, user, dao, _sched(), l10n)
    msg_sc.edit_reply_markup.assert_awaited_once_with(reply_markup=None)

    st_ser = _state({
        "series_nonce": "efgh",
        "edit_reminder_id": r.id,
        "series_rule": "FREQ=DAILY",
        "series_zone": "UTC",
        "text": "Weekly",
        "execution_time": (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat(),
    })
    msg_sr = SimpleNamespace(answer=AsyncMock(), edit_reply_markup=AsyncMock())
    cb_sr = SimpleNamespace(data="series_confirm:efgh", message=msg_sr, answer=AsyncMock())
    await callback_series_confirm(cb_sr, st_ser, user, dao, _sched(), l10n)
    msg_sr.edit_reply_markup.assert_awaited_once_with(reply_markup=None)


# --- Finding #15: guarded delete() / edit_reply_markup() on >48h / double-tap


async def test_delete_and_edit_markup_survive_telegram_bad_request() -> None:
    l10n = get_l10n("en")
    bad = TelegramBadRequest(method=None, message="Bad Request: message can't be deleted")

    # close_tasks
    msg1 = SimpleNamespace(delete=AsyncMock(side_effect=bad), edit_reply_markup=AsyncMock())
    cb1 = SimpleNamespace(data="close_tasks", message=msg1, answer=AsyncMock())
    await callback_close_tasks(cb1)
    msg1.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    cb1.answer.assert_awaited_once()

    # cb_habit_cancel
    msg2 = SimpleNamespace(delete=AsyncMock(side_effect=bad), edit_reply_markup=AsyncMock())
    cb2 = SimpleNamespace(data="habit_cancel", message=msg2, answer=AsyncMock())
    await cb_habit_cancel(cb2, _state(), l10n)
    msg2.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    cb2.answer.assert_awaited_once_with(l10n["habit_cancelled"])

    # callback_cancel
    msg3 = SimpleNamespace(
        edit_reply_markup=AsyncMock(side_effect=TelegramBadRequest(method=None, message="message is not modified")),
        answer=AsyncMock(),
    )
    cb3 = SimpleNamespace(data="cancel_wizard", message=msg3, answer=AsyncMock())
    await callback_cancel(cb3, _state(), l10n)
    cb3.answer.assert_awaited_once()

    # callback_set_lang
    user = SimpleNamespace(id=24, language="ru")
    user_dao = SimpleNamespace(update_language=AsyncMock(), session=SimpleNamespace(commit=AsyncMock()))
    msg4 = SimpleNamespace(delete=AsyncMock(side_effect=bad), edit_reply_markup=AsyncMock(), answer=AsyncMock())
    cb4 = SimpleNamespace(
        data="set_lang_en",
        from_user=SimpleNamespace(first_name="Alex"),
        message=msg4,
        answer=AsyncMock(),
    )
    await callback_set_lang(cb4, user_dao, user, _state(), l10n)
    msg4.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    cb4.answer.assert_awaited_once()

    # callback_time_selected & callback_parse_confirm_yes survive delete() failure
    st_t = _state({"draft_id": "d1", "text": "Ping"})
    msg5 = SimpleNamespace(delete=AsyncMock(side_effect=bad), edit_reply_markup=AsyncMock(), answer=AsyncMock())
    cb5 = SimpleNamespace(data="td:d1:15", message=msg5, answer=AsyncMock())
    dao_mock = SimpleNamespace(
        create_reminder=AsyncMock(
            return_value=SimpleNamespace(id=55, reminder_text="Ping", execution_time=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=15), is_recurring=False, is_nagging=False)
        ),
        session=SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock()),
    )
    await callback_time_selected(cb5, st_t, SimpleNamespace(id=24, timezone="UTC", show_utc_offset=False), l10n, dao_mock, _sched())
    msg5.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    dao_mock.create_reminder.assert_awaited_once()

    st_p = _state({"draft_id": "d2", "text": "Pong", "execution_time": (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()})
    msg6 = SimpleNamespace(delete=AsyncMock(side_effect=bad), edit_reply_markup=AsyncMock(), answer=AsyncMock())
    cb6 = SimpleNamespace(data="pc:d2:y", message=msg6, answer=AsyncMock())
    dao_mock2 = SimpleNamespace(
        create_reminder=AsyncMock(
            return_value=SimpleNamespace(id=56, reminder_text="Pong", execution_time=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=30), is_recurring=False, is_nagging=False)
        ),
        session=SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock()),
    )
    await callback_parse_confirm_yes(cb6, st_p, SimpleNamespace(id=24, timezone="UTC", show_utc_offset=False), l10n, dao_mock2, _sched())
    msg6.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    dao_mock2.create_reminder.assert_awaited_once()


# --- Finding #16: completed tasks inline-code timestamp has no literal \. ----


async def test_completed_tasks_inline_code_timestamp_not_double_escaped() -> None:
    l10n = get_l10n("en")
    now = datetime(2026, 12, 5, 18, 30)
    task = SimpleNamespace(
        id=1, reminder_text="Buy_milk", execution_time=now, completed_at=now, last_completion_note=None
    )
    dao = SimpleNamespace(get_recent_completed_tasks=AsyncMock(return_value=[task]))
    user = SimpleNamespace(id=25, timezone="UTC", show_utc_offset=True)
    msg = SimpleNamespace(edit_text=AsyncMock())
    cb = SimpleNamespace(message=msg, answer=AsyncMock())

    await callback_show_completed(cb, dao, user, l10n)

    text = msg.edit_text.await_args.args[0]
    assert "`05.12 18:30 (UTC+00:00)`" in text
    assert "\\." not in text.split("`")[1]


# --- Finding #17: _save_and_show_edit clears FSM and notifies if deleted -----


async def test_save_and_show_edit_clears_fsm_and_notifies_when_deleted(session) -> None:
    l10n = get_l10n("en")
    user = User(id=26, timezone="UTC", language="en")
    session.add(user)
    await session.commit()
    dao = ReminderDAO(session)
    st = _state({
        "edit_reminder_id": 99999,
        "text": "Ghost",
        "execution_time": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
    })
    msg = SimpleNamespace(answer=AsyncMock())

    await _save_and_show_edit(msg, st, l10n, user, dao, _sched())

    st.clear.assert_awaited_once()
    msg.answer.assert_awaited_once_with(l10n["item_not_found"])


# --- Finding #18: callback_undo_delete strips stale button on expired window -


async def test_undo_delete_strips_keyboard_when_window_expired(session) -> None:
    l10n = get_l10n("en")
    user = User(id=27, timezone="UTC", language="en")
    session.add(user)
    await session.flush()
    dao = ReminderDAO(session)
    r = await dao.create_reminder(
        user_id=27, text="Old", execution_time=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)
    )
    r.pending_delete_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=10)
    await session.commit()

    msg = SimpleNamespace(chat=SimpleNamespace(id=27), message_id=99, edit_reply_markup=AsyncMock())
    cb = SimpleNamespace(data=f"undo_del_{r.id}", message=msg, answer=AsyncMock())
    await callback_undo_delete(cb, dao, _sched(), user, l10n)

    cb.answer.assert_awaited_once_with(l10n["undo_too_late"], show_alert=True)
    msg.edit_reply_markup.assert_awaited_once_with(reply_markup=None)


# --- Finding #19: callback_not_relevant checks completed & clears stale markup


async def test_not_relevant_handles_completed_and_deleted_tasks_and_clears_markup(session) -> None:
    l10n = get_l10n("en")
    user = User(id=28, timezone="UTC", language="en")
    session.add(user)
    await session.flush()
    dao = ReminderDAO(session)
    r = await dao.create_reminder(
        user_id=28, text="Daily report", execution_time=datetime.now(timezone.utc).replace(tzinfo=None)
    )
    await dao.mark_done(r.id)
    await session.commit()

    msg = SimpleNamespace(text="Daily report", edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
    cb = SimpleNamespace(data=f"not_relevant_{r.id}", message=msg, answer=AsyncMock())
    await callback_not_relevant(cb, dao, _sched(), user, l10n)

    msg.edit_text.assert_not_awaited()
    msg.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    cb.answer.assert_awaited_once_with(l10n["already_done"])

    # Deleted task
    msg2 = SimpleNamespace(text="Gone", edit_reply_markup=AsyncMock())
    cb2 = SimpleNamespace(data="not_relevant_99999", message=msg2, answer=AsyncMock())
    await callback_not_relevant(cb2, dao, _sched(), user, l10n)
    msg2.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    cb2.answer.assert_awaited_once_with(l10n["item_not_found"], show_alert=True)
