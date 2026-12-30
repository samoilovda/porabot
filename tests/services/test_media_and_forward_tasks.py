"""Tests for direct & forwarded media attachments (photo/document/video/audio)
and media delivery/editing when a reminder fires."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.database.dao.habit_event import HabitEventDAO
from bot.database.dao.reminder import ReminderDAO
from bot.database.engine import Base
from bot.database.models import Reminder, User
from bot.handlers import reminders_completion, reminders_snooze, reminders_wizard
from bot.lexicon import get_l10n
from bot.services.parser import InputParser
from bot.services.scheduler import SchedulerService


async def _make_session_pool():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def test_direct_photo_with_caption_creates_media_reminder(monkeypatch) -> None:
    monkeypatch.setattr(reminders_wizard, "parser", InputParser())
    engine, maker = await _make_session_pool()
    try:
        async with maker() as session:
            user = User(id=1, timezone="UTC", language="ru")
            session.add(user)
            await session.flush()

            state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=1, user_id=1))
            message = SimpleNamespace(
                text=None,
                caption="завтра в 10:00 оплатить квитанцию",
                photo=[SimpleNamespace(file_id="small_id"), SimpleNamespace(file_id="photo_hd_123")],
                document=None,
                video=None,
                audio=None,
                voice=None,
                chat=SimpleNamespace(id=1),
                answer=AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=1), message_id=10)),
            )
            scheduler = SimpleNamespace(schedule_reminder=Mock())
            dao = ReminderDAO(session)
            l10n = get_l10n("ru")

            await reminders_wizard.handle_media_task(message, state, user, l10n, dao, scheduler)

            [saved] = await dao.get_user_reminders(user.id)
            assert saved.media_file_id == "photo_hd_123"
            assert saved.media_type == "photo"
            assert "оплатить квитанцию" in saved.reminder_text
            scheduler.schedule_reminder.assert_called_once()
            preview_text = message.answer.call_args.args[0]
            assert "📎" in preview_text
    finally:
        await engine.dispose()


async def test_direct_document_without_caption_opens_time_picker() -> None:
    engine, maker = await _make_session_pool()
    try:
        async with maker() as session:
            user = User(id=2, timezone="UTC", language="en")
            session.add(user)
            await session.flush()

            state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=2, user_id=2))
            message = SimpleNamespace(
                text=None,
                caption=None,
                photo=None,
                document=SimpleNamespace(file_id="doc_456", file_name="invoice.pdf"),
                video=None,
                audio=None,
                voice=None,
                chat=SimpleNamespace(id=2),
                answer=AsyncMock(),
            )
            scheduler = SimpleNamespace(schedule_reminder=Mock())
            dao = ReminderDAO(session)
            l10n = get_l10n("en")

            await reminders_wizard.handle_media_task(message, state, user, l10n, dao, scheduler)

            fsm_data = await state.get_data()
            assert fsm_data["media_file_id"] == "doc_456"
            assert fsm_data["media_type"] == "document"
            assert "invoice.pdf" in fsm_data["text"]
            message.answer.assert_awaited_once()
    finally:
        await engine.dispose()


async def test_forwarded_photo_without_caption_opens_time_picker_with_media() -> None:
    engine, maker = await _make_session_pool()
    try:
        async with maker() as session:
            user = User(id=3, timezone="UTC", language="en")
            session.add(user)
            await session.flush()

            state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=3, user_id=3))
            message = SimpleNamespace(
                text=None,
                caption=None,
                photo=[SimpleNamespace(file_id="fwd_photo_9")],
                document=None,
                video=None,
                audio=None,
                voice=None,
                forward_origin=SimpleNamespace(type="user", sender_user=SimpleNamespace(full_name="Maria")),
                chat=SimpleNamespace(id=3),
                answer=AsyncMock(),
            )
            scheduler = SimpleNamespace(schedule_reminder=Mock())
            dao = ReminderDAO(session)
            l10n = get_l10n("en")

            await reminders_wizard.handle_forwarded_task(message, state, user, l10n, dao, scheduler)

            fsm_data = await state.get_data()
            assert fsm_data["media_file_id"] == "fwd_photo_9"
            assert fsm_data["media_type"] == "photo"
            assert "Maria" in fsm_data["text"]
            message.answer.assert_awaited_once()
    finally:
        await engine.dispose()


async def test_scheduler_sends_photo_and_falls_back_to_text_on_bad_request() -> None:
    engine, maker = await _make_session_pool()
    try:
        async with maker() as session:
            user = User(id=4, timezone="UTC", language="en")
            session.add(user)
            await session.flush()
            r = Reminder(
                user_id=4,
                reminder_text="Pay electricity bill",
                execution_time=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=10),
                media_file_id="file_photo_ok",
                media_type="photo",
            )
            session.add(r)
            await session.commit()
            rid = r.id

        bot = SimpleNamespace(
            send_photo=AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=4), message_id=77)),
            send_message=AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=4), message_id=78)),
        )
        apscheduler = SimpleNamespace(add_job=Mock(), remove_job=Mock(), get_job=Mock(return_value=None))
        svc = SchedulerService(apscheduler, bot, maker)

        await svc._execute_reminder(rid)
        bot.send_photo.assert_awaited_once()
        bot.send_message.assert_not_awaited()

        # Now verify fallback to text when Telegram rejects the media file_id.
        async with maker() as session:
            r2 = Reminder(
                user_id=4,
                reminder_text="Check receipt",
                execution_time=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=10),
                media_file_id="expired_id",
                media_type="photo",
            )
            session.add(r2)
            await session.commit()
            rid2 = r2.id

        bot.send_photo = AsyncMock(side_effect=TelegramBadRequest(method=Mock(), message="wrong file identifier"))
        await svc._execute_reminder(rid2)
        bot.send_photo.assert_awaited_once()
        bot.send_message.assert_awaited_once()
    finally:
        await engine.dispose()


async def test_done_and_snooze_edit_caption_for_media_notifications() -> None:
    engine, maker = await _make_session_pool()
    try:
        async with maker() as session:
            user = User(id=5, timezone="UTC", language="en")
            session.add(user)
            await session.flush()
            dao = ReminderDAO(session)
            r = await dao.create_reminder(
                user_id=5,
                text="Send receipt",
                execution_time=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1),
                media_file_id="ph_5",
                media_type="photo",
            )
            await session.commit()

            # Snooze on a media notification (text=None, caption set)
            media_msg = SimpleNamespace(
                text=None,
                caption="🔔 Reminder: Send receipt",
                chat=SimpleNamespace(id=5),
                message_id=55,
                reply_markup=None,
                edit_text=AsyncMock(),
                edit_caption=AsyncMock(),
                edit_reply_markup=AsyncMock(),
            )
            cb_snooze = SimpleNamespace(
                data=f"snooze_act_{r.id}_15m",
                message=media_msg,
                from_user=SimpleNamespace(id=5),
                answer=AsyncMock(),
            )
            scheduler = SimpleNamespace(
                schedule_reminder=Mock(),
                remove_nagging_job=Mock(),
                remove_reminder_job=Mock(),
                remove_snooze_job=Mock(),
                get_snooze_cycle_due_ts=Mock(return_value=None),
            )
            state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=5, user_id=5))
            l10n = get_l10n("en")

            await reminders_snooze.callback_snooze_act(cb_snooze, dao, scheduler, state, user, l10n)
            media_msg.edit_caption.assert_awaited_once()
            media_msg.edit_text.assert_not_awaited()

            # Done on a media notification
            media_msg.edit_caption.reset_mock()
            cb_done = SimpleNamespace(
                data=f"done_task_{r.id}",
                message=media_msg,
                from_user=SimpleNamespace(id=5),
                answer=AsyncMock(),
            )
            await reminders_completion.callback_task_done(
                cb_done, dao, HabitEventDAO(session), scheduler, user, l10n
            )
            media_msg.edit_caption.assert_awaited_once()
            media_msg.edit_text.assert_not_awaited()
    finally:
        await engine.dispose()
