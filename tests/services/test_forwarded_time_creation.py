from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.database.dao.reminder import ReminderDAO
from bot.database.engine import Base
from bot.database.models import User
from bot.handlers import reminders_wizard
from bot.lexicon import get_l10n
from bot.services.parser import InputParser


@pytest.mark.parametrize(
    ("language", "text", "title"),
    [
        ("ru", "позвонить маме завтра в 18:45", "позвонить маме"),
        ("en", "call mom tomorrow at 18:45", "call mom"),
        ("es", "llamar a mamá mañana a las 18:45", "llamar a mamá"),
        ("pt", "ligar para mãe amanhã às 18:45", "ligar para mãe"),
    ],
    ids=["ru", "en", "es", "pt"],
)
async def test_forwarded_caption_creates_reminder_at_local_time(monkeypatch, language, text, title) -> None:
    monkeypatch.setattr(reminders_wizard, "parser", InputParser())
    zone = ZoneInfo("America/Sao_Paulo")
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session:
            user = User(id=1, timezone="America/Sao_Paulo", language=language)
            session.add(user)
            await session.flush()
            state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=1, user_id=1))
            message = SimpleNamespace(
                text=None,
                caption=text,
                forward_origin=SimpleNamespace(type="hidden_user", sender_user_name="Alex"),
                chat=SimpleNamespace(id=1),
                answer=AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=1), message_id=1)),
            )
            scheduler = SimpleNamespace(schedule_reminder=Mock())
            dao = ReminderDAO(session)
            l10n = get_l10n(language)

            before = datetime.now(zone).date()
            await reminders_wizard.handle_forwarded_task(message, state, user, l10n, dao, scheduler)
            after = datetime.now(zone).date()

            [saved] = await dao.get_user_reminders(user.id)
            assert saved.reminder_text == f"👤 {l10n['forwarded_from']} Alex: {title}"
            # The dateparser backend uses the real clock. Allow either date
            # if the call crossed midnight in the user's zone.
            expected_utc = {
                datetime.combine(day + timedelta(days=1), time(18, 45), zone).astimezone(timezone.utc)
                for day in (before, after)
            }
            saved_utc = saved.execution_time.replace(tzinfo=timezone.utc)
            assert saved_utc in expected_utc
            scheduler.schedule_reminder.assert_called_once_with(saved.id, saved_utc, is_nagging=False)
    finally:
        await engine.dispose()
