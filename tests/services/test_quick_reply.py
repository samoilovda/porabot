"""Quick text replies to a fired reminder ("+" = done, "+30" = snooze),
typed from the phone notification's Reply field."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import bot.handlers.reminders_quick_reply as quick
from bot.handlers import reminders
from bot.keyboards.inline import get_task_done_keyboard
from bot.lexicon import get_l10n
from bot.services.scheduler import _remember_last_reminder

L10N = get_l10n("ru")
CYCLE = 1_800_000_000


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("+", ("done", None)),
        (" + ", ("done", None)),
        ("Готово", ("done", None)),
        ("готово!", ("done", None)),
        ("done", ("done", None)),
        ("hecho", ("done", None)),
        ("feito", ("done", None)),
        ("✅", ("done", None)),
        ("+30", ("snooze", "30m")),
        ("30", ("snooze", "30m")),
        ("+ 15", ("snooze", "15m")),
        ("15 мин", ("snooze", "15m")),
        ("1ч", ("snooze", "1h")),
        ("+2h", ("snooze", "2h")),
        ("60", ("snooze", "1h")),
        ("отложить", ("snooze", "30m")),
        ("snooze", ("snooze", "30m")),
    ],
)
def test_parse_quick_reply_commands(text, expected) -> None:
    assert quick.parse_quick_reply(text) == expected


@pytest.mark.parametrize("text", ["++", "+45", "7", "купить молоко", "готово к вечеру", "через 30 минут", ""])
def test_parse_quick_reply_ignores_other_text(text) -> None:
    assert quick.parse_quick_reply(text) is None


def test_scheduler_remembers_last_notification() -> None:
    user = SimpleNamespace(last_reminder_message_id=None, last_reminder_sent_at=None, last_reminder_done_data=None)
    keyboard = get_task_done_keyboard(7, L10N, cycle_due_ts=CYCLE, is_recurring=True)
    sent_at = _now()
    _remember_last_reminder(user, SimpleNamespace(message_id=55), keyboard, sent_at)
    assert user.last_reminder_message_id == 55
    assert user.last_reminder_sent_at == sent_at
    assert user.last_reminder_done_data == f"done_task_7_{CYCLE}"


def test_scheduler_does_not_remember_failed_send() -> None:
    user = SimpleNamespace(last_reminder_message_id=None, last_reminder_sent_at=None, last_reminder_done_data=None)
    _remember_last_reminder(user, None, get_task_done_keyboard(7, L10N), _now())
    assert user.last_reminder_message_id is None


def test_quick_reply_router_runs_before_task_creation() -> None:
    names = [r.name for r in reminders.router.sub_routers]
    assert names.index("reminders_quick_reply") < names.index("reminders_wizard")


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------

def _user(**stored):
    base = dict(
        id=1, timezone="UTC", show_utc_offset=False,
        last_reminder_message_id=None, last_reminder_sent_at=None, last_reminder_done_data=None,
    )
    base.update(stored)
    return SimpleNamespace(**base)


def _reminder(**kw):
    base = dict(
        id=7, reminder_text="Español", is_recurring=False, status="pending",
        completed_for_execution_time=None, snoozed_until=None,
        execution_time=_now() - timedelta(minutes=5),
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _notification(reminder_id=7, cycle=None):
    data = f"done_task_{reminder_id}" + (f"_{cycle}" if cycle else "")
    markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅", callback_data=data)]])
    return SimpleNamespace(reply_markup=markup, text="🔔 Español")


def _message(text, replied=None):
    return SimpleNamespace(
        text=text, reply_to_message=replied, chat=SimpleNamespace(id=1),
        from_user=SimpleNamespace(id=1), bot=Bot("123456:" + "A" * 35), reply=AsyncMock(),
    )


def _dao(reminder):
    return SimpleNamespace(get_owned=AsyncMock(return_value=reminder))


async def _call(message, action, user, dao):
    await quick.handle_quick_reply(
        message, action, state=None, user=user, l10n=L10N,
        reminder_dao=dao, habit_event_dao=None, scheduler_service=None,
    )


async def test_plus_as_reply_to_notification_marks_done(monkeypatch) -> None:
    calls = []

    async def fake_done(callback, *args):
        calls.append(callback)
        await callback.answer(L10N["btn_done"])

    monkeypatch.setattr(quick, "callback_task_done", fake_done)
    notification = _notification(cycle=CYCLE)
    message = _message("+", notification)

    await _call(message, ("done", None), _user(), _dao(_reminder()))

    assert calls[0].data == f"done_task_7_{CYCLE}"
    assert calls[0].message is notification
    message.reply.assert_awaited_once_with(L10N["quick_done_ok"].format(text="Español"), parse_mode=None)


async def test_plus_without_quote_uses_last_notification(monkeypatch) -> None:
    calls = []

    async def fake_done(callback, *args):
        calls.append(callback)
        await callback.answer(L10N["btn_done"])

    monkeypatch.setattr(quick, "callback_task_done", fake_done)
    user = _user(
        last_reminder_message_id=55, last_reminder_sent_at=_now() - timedelta(minutes=10),
        last_reminder_done_data="done_task_7",
    )
    message = _message("готово")

    await _call(message, ("done", None), user, _dao(_reminder()))

    target = calls[0].message
    assert calls[0].data == "done_task_7"
    assert target.message_id == 55 and target.chat.id == 1
    assert target.text == f"{L10N['reminder_prefix']}Español"
    # The stand-in edits the real notification by id.
    edit = target.edit_text("x")
    assert (edit.chat_id, edit.message_id) == (1, 55)
    # Consumed: a second "+" must not act on it again.
    assert user.last_reminder_message_id is None and user.last_reminder_done_data is None
    message.reply.assert_awaited_once()


async def test_old_notification_is_not_used(monkeypatch) -> None:
    monkeypatch.setattr(quick, "callback_task_done", AsyncMock())
    user = _user(
        last_reminder_message_id=55, last_reminder_sent_at=_now() - quick.QUICK_REPLY_WINDOW - timedelta(minutes=1),
        last_reminder_done_data="done_task_7",
    )
    with pytest.raises(SkipHandler):
        await _call(_message("+"), ("done", None), user, _dao(_reminder()))
    quick.callback_task_done.assert_not_awaited()


async def test_no_recent_notification_falls_through_to_task_creation() -> None:
    with pytest.raises(SkipHandler):
        await _call(_message("+30"), ("snooze", "30m"), _user(), _dao(_reminder()))


async def test_reply_to_non_reminder_message_falls_through() -> None:
    card = SimpleNamespace(
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="x", callback_data="del_task_7")]])
    )
    with pytest.raises(SkipHandler):
        await _call(_message("+", card), ("done", None), _user(), _dao(_reminder()))


async def test_deleted_task_falls_through_and_forgets_it() -> None:
    user = _user(last_reminder_message_id=55, last_reminder_sent_at=_now(), last_reminder_done_data="done_task_7")
    with pytest.raises(SkipHandler):
        await _call(_message("+"), ("done", None), user, _dao(None))
    assert user.last_reminder_done_data is None


async def test_plus30_snoozes_recurring_cycle(monkeypatch) -> None:
    reminder = _reminder(is_recurring=True)
    calls = []

    async def fake_snooze(callback, *args):
        calls.append(callback)
        reminder.snoozed_until = datetime(2026, 12, 8, 18, 30)
        await callback.answer(L10N["snoozed_toast"])

    monkeypatch.setattr(quick, "callback_snooze_act", fake_snooze)
    message = _message("+30", _notification(cycle=CYCLE))

    await _call(message, ("snooze", "30m"), _user(), _dao(reminder))

    assert calls[0].data == f"snooze_act_7_30m_{CYCLE}"
    message.reply.assert_awaited_once_with(
        L10N["quick_snooze_ok"].format(time="18:30", text="Español"), parse_mode=None
    )


async def test_one_off_snooze_has_no_cycle_suffix(monkeypatch) -> None:
    reminder = _reminder()
    calls = []

    async def fake_snooze(callback, *args):
        calls.append(callback)
        await callback.answer(L10N["snoozed_toast"])

    monkeypatch.setattr(quick, "callback_snooze_act", fake_snooze)
    await _call(_message("1ч", _notification()), ("snooze", "1h"), _user(), _dao(reminder))
    assert calls[0].data == "snooze_act_7_1h"


async def test_snooze_of_already_done_cycle_says_so(monkeypatch) -> None:
    monkeypatch.setattr(quick, "callback_snooze_act", AsyncMock())
    due = _now() - timedelta(minutes=5)
    reminder = _reminder(is_recurring=True, execution_time=due, completed_for_execution_time=due)
    message = _message("+30", _notification(cycle=CYCLE))

    await _call(message, ("snooze", "30m"), _user(), _dao(reminder))

    quick.callback_snooze_act.assert_not_awaited()
    message.reply.assert_awaited_once_with(L10N["already_done"], parse_mode=None)


async def test_handler_refusal_is_passed_on(monkeypatch) -> None:
    async def fake_done(callback, *args):
        await callback.answer(L10N["already_done"])

    monkeypatch.setattr(quick, "callback_task_done", fake_done)
    message = _message("+", _notification())
    await _call(message, ("done", None), _user(), _dao(_reminder()))
    message.reply.assert_awaited_once_with(L10N["already_done"], parse_mode=None)


# ---------------------------------------------------------------------------
# End to end through the real button handlers and a real (in-memory) DB
# ---------------------------------------------------------------------------

@pytest.fixture
async def session_factory():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from bot.database.engine import Base

    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _scheduler():
    from unittest.mock import MagicMock

    from bot.services.scheduler import SchedulerService

    service = SchedulerService.__new__(SchedulerService)
    for name in ("remove_reminder_job", "remove_nagging_job", "remove_snooze_job", "schedule_reminder", "schedule_snooze",
                 "remove_pre_reminder_job", "cancel_focus_timer"):
        setattr(service, name, MagicMock())
    service.get_snooze_job = MagicMock(return_value=None)
    return service


async def _one_off(session_factory, *, sent_minutes_ago=5):
    from bot.database.dao.reminder import ReminderDAO
    from bot.database.models import User

    async with session_factory() as session:
        session.add(User(
            id=1, timezone="UTC", last_reminder_message_id=55,
            last_reminder_sent_at=_now() - timedelta(minutes=sent_minutes_ago),
        ))
        await session.flush()
        reminder = await ReminderDAO(session).create_reminder(
            user_id=1, text="Plan Readings", execution_time=_now() - timedelta(minutes=sent_minutes_ago),
        )
        user = await session.get(User, 1)
        user.last_reminder_done_data = f"done_task_{reminder.id}"
        await session.commit()
        return reminder.id


async def test_e2e_plus_marks_last_one_off_done(session_factory, monkeypatch) -> None:
    from bot.database.dao.habit_event import HabitEventDAO
    from bot.database.dao.reminder import ReminderDAO
    from bot.database.models import Reminder, User

    sent = AsyncMock()
    monkeypatch.setattr(Bot, "__call__", sent)
    reminder_id = await _one_off(session_factory)
    scheduler = _scheduler()
    message = _message("+")

    async with session_factory() as session:
        user = await session.get(User, 1)
        await quick.handle_quick_reply(
            message, ("done", None), state=None, user=user, l10n=L10N,
            reminder_dao=ReminderDAO(session), habit_event_dao=HabitEventDAO(session),
            scheduler_service=scheduler,
        )
        await session.commit()

    async with session_factory() as session:
        assert (await session.get(Reminder, reminder_id)).status == "completed"
        assert (await session.get(User, 1)).last_reminder_done_data is None
    scheduler.remove_reminder_job.assert_called_with(reminder_id)
    # The notification itself was edited in place (message 55).
    edited = sent.await_args_list[0].args[0]
    assert (edited.chat_id, edited.message_id) == (1, 55)
    message.reply.assert_awaited_once_with(L10N["quick_done_ok"].format(text="Plan Readings"), parse_mode=None)


async def test_e2e_plus30_snoozes_last_one_off(session_factory, monkeypatch) -> None:
    from bot.database.dao.habit_event import HabitEventDAO
    from bot.database.dao.reminder import ReminderDAO
    from bot.database.models import Reminder, User

    monkeypatch.setattr(Bot, "__call__", AsyncMock())
    reminder_id = await _one_off(session_factory)
    scheduler = _scheduler()
    message = _message("+30")
    before = _now()

    async with session_factory() as session:
        user = await session.get(User, 1)
        await quick.handle_quick_reply(
            message, ("snooze", "30m"), state=None, user=user, l10n=L10N,
            reminder_dao=ReminderDAO(session), habit_event_dao=HabitEventDAO(session),
            scheduler_service=scheduler,
        )
        await session.commit()

    async with session_factory() as session:
        reminder = await session.get(Reminder, reminder_id)
        assert reminder.status != "completed"
        assert before + timedelta(minutes=29) < reminder.execution_time < before + timedelta(minutes=31)
    scheduler.schedule_reminder.assert_called_once()
    message.reply.assert_awaited_once()
    assert message.reply.await_args.args[0].startswith("⏰")
