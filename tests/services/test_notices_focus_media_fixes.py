"""Advance notices follow the due time, their buttons answer for the right
occurrence, a focus session gives back the repeats it paused, and reminders
with attachments work like plain ones."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.database.dao.habit_event import HabitEventDAO
from bot.database.dao.reminder import ReminderDAO
from bot.database.engine import Base
from bot.database.models import Reminder, User
from bot.handlers import (
    reminders_completion,
    reminders_focus,
    reminders_listing,
    reminders_shared,
    reminders_snooze,
    reminders_wizard,
)
from bot.lexicon import get_l10n
from bot.services.parser import InputParser
from bot.services.scheduler import NAGGING_INTERVAL_MINUTES, SchedulerService

L10N = get_l10n("en")
DAY = timedelta(days=1)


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
    sent = SimpleNamespace(chat=SimpleNamespace(id=1), message_id=1)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=sent), send_photo=AsyncMock(return_value=sent))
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
    values = dict(user_id=1, reminder_text="Call", execution_time=due, is_nagging=False)
    values.update(fields)
    reminder = Reminder(**values)
    env.session.add(reminder)
    await env.session.commit()
    return reminder


def _state() -> FSMContext:
    return FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=1, user_id=1))


def _callback(data: str, *, markup=None, text="Reminder", caption=None):
    return SimpleNamespace(
        data=data, from_user=SimpleNamespace(id=1), answer=AsyncMock(),
        message=SimpleNamespace(
            text=text, caption=caption, reply_markup=markup, date=None, chat=SimpleNamespace(id=1), message_id=5,
            edit_text=AsyncMock(), edit_caption=AsyncMock(), edit_reply_markup=AsyncMock(), answer=AsyncMock(),
        ),
    )


def _run(env, job_id) -> datetime | None:
    job = env.aps.get_job(str(job_id))
    return job.trigger.run_date.astimezone(timezone.utc).replace(tzinfo=None) if job else None


def _button(markup, prefix: str) -> str:
    return next(b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data.startswith(prefix))


async def _done(env, data, **kwargs):
    callback = _callback(data, **kwargs)
    await reminders_completion.callback_task_done(callback, env.dao, env.events, env.svc, env.user, L10N)
    return callback


# --- #2: Done ahead of time -------------------------------------------------

async def test_done_on_an_advance_notice_skips_that_occurrence(env) -> None:
    due = _now() + timedelta(minutes=10)
    reminder = await _add(
        env, due, is_recurring=True, rrule_string="FREQ=DAILY", rrule_dtstart=due, remind_before_minutes=10,
        last_fired_at=due - DAY,
    )
    await env.svc._execute_pre_reminder(reminder.id)
    data = _button(env.bot.send_message.await_args.kwargs["reply_markup"], "done_task_")
    assert data == f"done_task_{reminder.id}_{_ts(due)}"
    await env.session.refresh(reminder)
    await _done(env, data)
    await env.session.commit()
    assert reminder.completed_for_execution_time == due

    env.bot.send_message.reset_mock()
    await env.svc._execute_reminder(reminder.id)
    env.bot.send_message.assert_not_awaited()
    await env.session.refresh(reminder)
    assert reminder.execution_time == due + DAY
    assert _run(env, reminder.id) == due + DAY
    assert _run(env, f"pre_{reminder.id}") == due + DAY - timedelta(minutes=10)


async def test_done_on_yesterdays_notification_keeps_the_next_occurrence(env) -> None:
    due = _now() + timedelta(hours=2)
    reminder = await _add(
        env, due, is_recurring=True, rrule_string="FREQ=DAILY", rrule_dtstart=due, last_fired_at=due - DAY
    )
    await _done(env, f"done_task_{reminder.id}")
    assert reminder.completed_for_execution_time is None


async def test_focus_done_carries_the_occurrence(env) -> None:
    due = _now() + timedelta(minutes=30)
    reminder = await _add(env, due, is_recurring=True, rrule_string="FREQ=DAILY", rrule_dtstart=due)
    start = _callback(f"focus_start_{reminder.id}_25")
    await reminders_focus.callback_focus_start(start, env.dao, env.svc, env.user, L10N)
    label = f"done_task_{reminder.id}_{_ts(due)}"
    assert _button(start.message.answer.await_args.kwargs["reply_markup"], "done_task_") == label

    job = env.aps.get_job(f"focus_1_{reminder.id}")
    await env.svc._execute_focus_timer(*job.args, **job.kwargs)
    assert _button(env.bot.send_message.await_args.kwargs["reply_markup"], "done_task_") == label


async def test_focus_from_a_just_fired_notification_is_about_that_one(env) -> None:
    due = _now() + DAY - timedelta(minutes=5)
    reminder = await _add(
        env, due, is_recurring=True, rrule_string="FREQ=DAILY", rrule_dtstart=due, last_fired_at=due - DAY
    )
    start = _callback(f"focus_start_{reminder.id}_25")
    await reminders_focus.callback_focus_start(start, env.dao, env.svc, env.user, L10N)
    assert _button(start.message.answer.await_args.kwargs["reply_markup"], "done_task_") == f"done_task_{reminder.id}"


# --- #3: the notice follows the due time ------------------------------------

async def test_snoozing_moves_the_advance_notice(env) -> None:
    reminder = await _add(env, _now() + timedelta(minutes=5), remind_before_minutes=30)
    await reminders_snooze.callback_snooze_act(
        _callback(f"snooze_act_{reminder.id}_2h"), env.dao, env.svc, _state(), env.user, L10N
    )
    assert _run(env, f"pre_{reminder.id}") == reminder.execution_time - timedelta(minutes=30)


async def test_recovery_snooze_all_moves_the_advance_notice(env) -> None:
    reminder = await _add(env, _now() - timedelta(hours=2), remind_before_minutes=30)
    await reminders_listing.callback_recovery_snooze_all(
        _callback("recovery_snooze_all"), env.dao, env.svc, env.user, L10N
    )
    assert _run(env, f"pre_{reminder.id}") == reminder.execution_time - timedelta(minutes=30)


async def test_early_advance_notice_waits_for_its_time(env) -> None:
    due = _now() + timedelta(hours=5)
    reminder = await _add(env, due, remind_before_minutes=30)
    await env.svc._execute_pre_reminder(reminder.id)
    env.bot.send_message.assert_not_awaited()
    assert _run(env, f"pre_{reminder.id}") == due - timedelta(minutes=30)


async def test_failed_advance_notice_is_retried(env) -> None:
    reminder = await _add(env, _now() + timedelta(minutes=30), remind_before_minutes=30)
    env.bot.send_message.side_effect = TelegramNetworkError(method=None, message="timeout")
    await env.svc._execute_pre_reminder(reminder.id)
    assert _run(env, f"pre_{reminder.id}") < _now() + timedelta(minutes=3)

    env.bot.send_message.side_effect = None
    await env.svc._execute_pre_reminder(reminder.id)
    await env.svc._execute_pre_reminder(reminder.id)
    assert env.bot.send_message.await_count == 2


# --- #8: focus gives the repeats back ---------------------------------------

@pytest.mark.parametrize("recurring", [False, True])
@pytest.mark.parametrize("ending", ["stopped", "finished", "extended"])
async def test_repeats_resume_after_focus(env, recurring, ending) -> None:
    due = _now() - timedelta(minutes=1)
    fields = dict(is_recurring=True, rrule_string="FREQ=DAILY", rrule_dtstart=due) if recurring else {}
    reminder = await _add(env, due, is_nagging=True, nagging_max_repeats=3, **fields)
    await env.svc._execute_reminder(reminder.id)
    nag = f"nag_{reminder.id}"
    assert env.aps.get_job(nag) is not None
    await env.session.refresh(reminder)

    async def start():
        await reminders_focus.callback_focus_start(
            _callback(f"focus_start_{reminder.id}_25"), env.dao, env.svc, env.user, L10N
        )

    await start()
    assert env.aps.get_job(nag) is None
    if ending == "extended":
        await start()
    if ending == "stopped":
        await reminders_focus.callback_focus_cancel(
            _callback(f"focus_cancel_{reminder.id}"), env.dao, env.svc, env.user, L10N
        )
    else:
        job = env.aps.get_job(f"focus_1_{reminder.id}")
        await env.svc._execute_focus_timer(*job.args, **job.kwargs)
    minutes = (_run(env, nag) - _now()).total_seconds() / 60
    assert NAGGING_INTERVAL_MINUTES - 1 < minutes < NAGGING_INTERVAL_MINUTES + 2
    assert env.aps.get_job(nag).args[1] is True


@pytest.mark.parametrize("answer", ["done", "not_done", "deleted"])
async def test_answering_ends_the_focus_session(env, answer) -> None:
    due = _now() + timedelta(hours=1)
    reminder = await _add(env, due, is_recurring=True, rrule_string="FREQ=DAILY", rrule_dtstart=due)
    env.svc.schedule_focus_timer(1, reminder.id, 25)
    if answer == "done":
        await _done(env, f"done_task_{reminder.id}")
    elif answer == "not_done":
        await reminders_completion.callback_not_relevant(
            _callback(f"not_relevant_{reminder.id}"), env.dao, env.svc, env.user, L10N
        )
    else:
        assert await reminders_shared._soft_delete_reminder(reminder, env.dao, env.svc)
    assert env.aps.get_job(f"focus_1_{reminder.id}") is None


async def test_old_focus_job_without_new_arguments_still_runs(env) -> None:
    reminder = await _add(env, _now() - timedelta(hours=1), is_nagging=True)
    await env.svc._execute_focus_timer(1, reminder.id, 25)
    env.bot.send_message.assert_awaited_once()


# --- #9, #12: attachments ---------------------------------------------------

async def test_custom_snooze_on_an_attachment_asks_in_a_new_message(env) -> None:
    reminder = await _add(env, _now(), media_file_id="f", media_type="photo")
    callback = _callback(f"snooze_act_{reminder.id}_custom", text=None, caption="Reminder: Call")
    await reminders_snooze.callback_snooze_act(callback, env.dao, env.svc, _state(), env.user, L10N)
    callback.message.edit_text.assert_not_awaited()
    assert callback.message.answer.await_args.kwargs["reply_markup"] is not None


async def test_long_text_keeps_its_attachment(env) -> None:
    long_text = "x" * 1500
    reminder = await _add(
        env, _now(), reminder_text=long_text, media_file_id="f", media_type="photo",
        is_nagging=True, nagging_max_repeats=2,
    )
    await env.svc._execute_reminder(reminder.id)
    assert long_text in env.bot.send_message.await_args.kwargs["text"]
    assert env.bot.send_message.await_args.kwargs["reply_markup"] is not None
    assert env.bot.send_photo.await_args.kwargs["photo"] == "f"
    assert env.bot.send_photo.await_args.kwargs["caption"] is None

    env.bot.send_photo.side_effect = TelegramBadRequest(method=None, message="wrong file")
    await env.svc._execute_reminder(reminder.id, True)
    env.bot.send_photo.assert_awaited_once()


async def test_caption_too_long_after_done_still_clears_the_buttons() -> None:
    message = _callback("x", text=None, caption="c").message
    message.edit_caption.side_effect = TelegramBadRequest(method=None, message="caption is too long")
    await reminders_shared._edit_message_text_or_caption(message, "\\." * 1000, reply_markup=None)
    assert message.edit_caption.await_args.kwargs["caption"] == "\\." * 1000
    message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)


def _album_item(index: int, caption: str | None = None, group: str = "g1"):
    return SimpleNamespace(
        text=None, caption=caption, photo=[SimpleNamespace(file_id=f"photo{index}")], media_group_id=group,
        forward_origin=None, chat=SimpleNamespace(id=1), message_id=index, answer=AsyncMock(),
        from_user=SimpleNamespace(id=1),
    )


async def _deliver(env, state, message) -> None:
    handler = (
        reminders_wizard.handle_album_tail
        if await reminders_wizard._is_album_tail(message) else reminders_wizard.handle_media_task
    )
    await handler(message, state, env.user, L10N, env.dao, env.svc)


async def test_album_makes_one_reminder_and_says_so_once(env, monkeypatch) -> None:
    monkeypatch.setattr(reminders_wizard, "parser", InputParser())
    reminders_wizard._albums.clear()
    state = _state()
    items = [_album_item(1, "Pay tomorrow at 15:00"), _album_item(2), _album_item(3)]
    for item in items:
        await _deliver(env, state, item)
    assert await env.session.scalar(select(func.count()).select_from(Reminder)) == 1
    items[1].answer.assert_awaited_once_with(L10N["media_album_one_only"], parse_mode=None)
    items[2].answer.assert_not_awaited()


async def test_album_with_the_phrase_on_a_later_item(env, monkeypatch) -> None:
    monkeypatch.setattr(reminders_wizard, "parser", InputParser())
    reminders_wizard._albums.clear()
    state = _state()
    await _deliver(env, state, _album_item(1))
    assert await state.get_state() is not None
    await _deliver(env, state, _album_item(2, "Pay tomorrow at 15:00"))
    saved = (await env.session.scalars(select(Reminder))).all()
    assert [(r.reminder_text, r.media_file_id) for r in saved] == [("Pay", "photo2")]


@pytest.mark.parametrize(
    ("kind", "state", "to_diary"),
    [("audio", None, False), ("audio", "active", True), ("voice", None, True), ("voice", "active", True)],
)
async def test_audio_file_outside_the_diary_is_an_attachment(kind, state, to_diary) -> None:
    from aiogram.types import Audio, Chat, Message, Voice

    from bot.handlers import health
    from bot.states.health import HealthDiary

    media = {
        "audio": Audio(file_id="a", file_unique_id="a", duration=3),
        "voice": Voice(file_id="v", file_unique_id="v", duration=3),
    }[kind]
    message = Message(
        message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=1, type="private"), **{kind: media}
    )
    raw_state = HealthDiary.active.state if state else None
    voice_handlers = [h for h in health.router.message.handlers if h.callback is health.voice_in_diary]
    matched = [(await h.check(message, state=_state(), raw_state=raw_state))[0] for h in voice_handlers]
    assert any(matched) is to_diary


async def test_export_describes_attachments_and_new_settings(env) -> None:
    from bot.handlers.settings import build_data_export

    reminder = await _add(
        env, _now(), media_file_id="f", media_type="photo", remind_before_minutes=15,
        is_recurring=True, rrule_string="FREQ=DAILY", repeat_after_completion=True,
    )
    exported = build_data_export(env.user, [reminder], [])["reminders"][0]
    assert exported["media_type"] == "photo" and exported["media_file_id"] == "f"
    assert exported["remind_before_minutes"] == 15 and exported["repeat_after_completion"] is True
