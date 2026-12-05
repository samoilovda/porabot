from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.database.dao.habit_event import HabitEventDAO
from bot.database.dao.reminder import ReminderDAO
from bot.database.engine import Base
from bot.database.models import Reminder, User
from bot.handlers.habits import cb_fluid_done


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


@pytest.mark.parametrize("replace_after_check", [False, True])
async def test_fluid_done_uses_checked_owner(session, monkeypatch, replace_after_check) -> None:
    owner = User(id=1, timezone="UTC")
    other_user = User(id=2, timezone="UTC")
    session.add_all([owner, other_user])
    await session.flush()
    dao = ReminderDAO(session)
    events = HabitEventDAO(session)
    due = datetime(2026, 1, 1)
    habit = await dao.create_reminder(
        user_id=owner.id, text="Walk", execution_time=due, is_fluid_habit=True,
    )
    habit_id = habit.id
    table = Reminder.__table__
    get_owned = dao.get_owned

    async def check_owner(reminder_id, user_id):
        reminder = await get_owned(reminder_id, user_id)
        assert reminder is habit
        if replace_after_check:
            await session.execute(table.delete().where(table.c.id == habit_id))
            await session.execute(table.insert().values(
                id=habit_id, user_id=other_user.id, reminder_text="Stretch",
                execution_time=due, is_habit=True, is_fluid_habit=True,
            ))
        return reminder

    get_by_id = AsyncMock(wraps=dao.get_by_id)
    monkeypatch.setattr(dao, "get_by_id", get_by_id)
    monkeypatch.setattr(dao, "get_owned", check_owner)
    callback = SimpleNamespace(
        data=f"fluid_done_{habit_id}",
        answer=AsyncMock(),
        message=SimpleNamespace(edit_reply_markup=AsyncMock()),
    )
    await cb_fluid_done(callback, dao, events, owner, {"fluid_done_saved": "saved"})

    stored = (await session.execute(select(table).where(table.c.id == habit_id))).one()
    history = await events.get_events_for_reminders([habit_id])
    if replace_after_check:
        assert stored.user_id == other_user.id
        assert stored.fluid_last_completed_date is None
        assert stored.fluid_streak_current == 0
        assert not history.get(habit_id)
    else:
        assert stored.fluid_streak_current == 1
        event, = history[habit_id]
        assert (event.user_id, event.outcome, event.local_date) == (
            owner.id, "done", stored.fluid_last_completed_date,
        )
        callback.answer.assert_awaited_once_with("saved")
    get_by_id.assert_awaited_once_with(habit_id)
