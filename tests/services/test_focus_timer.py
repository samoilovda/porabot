"""Tests for the 25-minute task focus timer (Pomodoro check-in)."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.database.dao.reminder import ReminderDAO
from bot.database.engine import Base
from bot.database.models import Reminder, User
from bot.handlers import reminders_focus
from bot.handlers.reminders_wizard import _reminder_id_from_card
from bot.keyboards.inline import get_edit_keyboard, get_focus_running_keyboard, get_task_done_keyboard
from bot.lexicon import get_l10n
from bot.services.scheduler import SchedulerService


async def _make_session_pool():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def test_focus_button_present_on_notification_and_edit_keyboards() -> None:
    l10n = get_l10n("ru")
    done_kb = get_task_done_keyboard(42, l10n, show_not_done=True, show_focus=True)
    done_datas = [b.callback_data for row in done_kb.inline_keyboard for b in row]
    assert "focus_start_42_25" in done_datas
    assert _reminder_id_from_card(SimpleNamespace(reply_markup=done_kb)) == 42

    edit_kb = get_edit_keyboard(42, l10n, is_recurring=False, is_nagging=False, nagging_max_repeats=3)
    edit_datas = [b.callback_data for row in edit_kb.inline_keyboard for b in row]
    assert "focus_start_42_25" in edit_datas
    assert "edit_pre_menu_42" in edit_datas

    running_kb = get_focus_running_keyboard(42, l10n)
    assert _reminder_id_from_card(SimpleNamespace(reply_markup=running_kb)) == 42


async def test_focus_start_schedules_job_pauses_nagging_and_can_be_cancelled() -> None:
    engine, maker = await _make_session_pool()
    try:
        async with maker() as session:
            user = User(id=7, timezone="UTC", language="en")
            session.add(user)
            await session.flush()
            dao = ReminderDAO(session)
            r = await dao.create_reminder(
                user_id=7,
                text="Write quarterly report",
                execution_time=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1),
                is_nagging=True,
            )
            await session.commit()

            apscheduler = SimpleNamespace(add_job=Mock(), remove_job=Mock(), get_job=Mock(return_value=None))
            bot = SimpleNamespace(send_message=AsyncMock())
            svc = SchedulerService(apscheduler, bot, maker)
            l10n = get_l10n("en")

            cb_start = SimpleNamespace(
                data=f"focus_start_{r.id}_25",
                message=SimpleNamespace(answer=AsyncMock()),
                answer=AsyncMock(),
            )
            await reminders_focus.callback_focus_start(cb_start, dao, svc, user, l10n)

            # Focus job scheduled and nagging job removed while focusing.
            apscheduler.add_job.assert_called_once()
            assert apscheduler.add_job.call_args.kwargs["id"] == f"focus_7_{r.id}"
            apscheduler.remove_job.assert_any_call(f"nag_{r.id}")
            cb_start.message.answer.assert_awaited_once()
            assert "Write quarterly report" in cb_start.message.answer.call_args.args[0]

            # Cancel stops the timer job and edits the running message.
            cb_cancel = SimpleNamespace(
                data=f"focus_cancel_{r.id}",
                message=SimpleNamespace(edit_text=AsyncMock()),
                answer=AsyncMock(),
            )
            await reminders_focus.callback_focus_cancel(cb_cancel, dao, svc, user, l10n)
            apscheduler.remove_job.assert_any_call(f"focus_7_{r.id}")
            cb_cancel.message.edit_text.assert_awaited_once()
    finally:
        await engine.dispose()


async def test_focus_finished_job_notifies_active_task_and_skips_completed() -> None:
    engine, maker = await _make_session_pool()
    try:
        async with maker() as session:
            user = User(id=8, timezone="UTC", language="ru")
            session.add(user)
            await session.flush()
            active = Reminder(
                user_id=8,
                reminder_text="Разобрать почту",
                execution_time=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1),
                status="pending",
            )
            done = Reminder(
                user_id=8,
                reminder_text="Уже сделано",
                execution_time=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1),
                status="completed",
            )
            session.add_all([active, done])
            await session.commit()
            active_id, done_id = active.id, done.id

        bot = SimpleNamespace(send_message=AsyncMock())
        apscheduler = SimpleNamespace(add_job=Mock(), remove_job=Mock(), get_job=Mock(return_value=None))
        svc = SchedulerService(apscheduler, bot, maker)

        await svc._execute_focus_timer(8, active_id, 25)
        bot.send_message.assert_awaited_once()
        sent_kwargs = bot.send_message.call_args.kwargs
        assert "Разобрать почту" in sent_kwargs["text"]
        btn_datas = [b.callback_data for row in sent_kwargs["reply_markup"].inline_keyboard for b in row]
        assert f"done_task_{active_id}" in btn_datas
        assert f"focus_start_{active_id}_25" in btn_datas
        assert f"snooze_show_{active_id}" in btn_datas

        # Completed task must not send a stale focus-finished ping.
        bot.send_message.reset_mock()
        await svc._execute_focus_timer(8, done_id, 25)
        bot.send_message.assert_not_awaited()
    finally:
        await engine.dispose()
