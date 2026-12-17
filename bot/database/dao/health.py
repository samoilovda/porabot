"""HealthDAO — data access for the owner's health diary."""

from datetime import datetime
from typing import Optional, Sequence

from sqlalchemy import delete, func, select

from bot.database.dao.base import BaseDAO
from bot.database.models import HealthEntry, HealthExerciseSet


class HealthDAO(BaseDAO[HealthEntry]):
    model = HealthEntry

    async def add(self, entry: HealthEntry) -> HealthEntry:
        self.session.add(entry)
        await self.session.flush()
        return entry

    async def remove(self, entry: HealthEntry) -> None:
        await self.session.delete(entry)
        await self.session.flush()

    async def get_owned(self, entry_id: int, user_id: int) -> Optional[HealthEntry]:
        return (await self.session.execute(
            select(HealthEntry).where(HealthEntry.id == entry_id, HealthEntry.user_id == user_id)
        )).scalar_one_or_none()

    async def latest(self, user_id: int) -> Optional[HealthEntry]:
        """The record touched by the last add/close action — what "undo" means."""
        return (await self.session.execute(
            select(HealthEntry).where(HealthEntry.user_id == user_id)
            .order_by(HealthEntry.acted_at.desc(), HealthEntry.id.desc()).limit(1)
        )).scalar_one_or_none()

    async def for_dates(self, user_id: int, first: str, last: str) -> Sequence[HealthEntry]:
        return (await self.session.execute(
            select(HealthEntry)
            .where(HealthEntry.user_id == user_id, HealthEntry.local_date >= first, HealthEntry.local_date <= last)
            .order_by(HealthEntry.occurred_at, HealthEntry.id)
        )).scalars().all()

    async def all_for_user(self, user_id: int) -> Sequence[HealthEntry]:
        return (await self.session.execute(
            select(HealthEntry).where(HealthEntry.user_id == user_id)
            .order_by(HealthEntry.occurred_at, HealthEntry.id)
        )).scalars().all()

    async def has_entries(self, user_id: int) -> bool:
        return (await self.session.execute(
            select(HealthEntry.id).where(HealthEntry.user_id == user_id).limit(1)
        )).first() is not None

    async def delete_for_user(self, user_id: int) -> None:
        owned = select(HealthEntry.id).where(HealthEntry.user_id == user_id)
        await self.session.execute(
            delete(HealthExerciseSet).where(HealthExerciseSet.entry_id.in_(owned))
            .execution_options(synchronize_session=False)
        )
        await self.session.execute(
            delete(HealthEntry).where(HealthEntry.user_id == user_id).execution_options(synchronize_session=False)
        )

    # --- sleep -----------------------------------------------------------

    async def open_sleep(self, user_id: int, after: datetime, before: datetime) -> Optional[HealthEntry]:
        """Latest sleep without a wake-up that began in (after, before]."""
        return (await self.session.execute(
            select(HealthEntry)
            .where(
                HealthEntry.user_id == user_id, HealthEntry.kind == "sleep", HealthEntry.ended_at.is_(None),
                HealthEntry.occurred_at > after, HealthEntry.occurred_at <= before,
            )
            .order_by(HealthEntry.occurred_at.desc()).limit(1)
        )).scalar_one_or_none()

    async def sleep_ended_between(self, user_id: int, after: datetime, before: datetime) -> Optional[HealthEntry]:
        return (await self.session.execute(
            select(HealthEntry)
            .where(
                HealthEntry.user_id == user_id, HealthEntry.kind == "sleep",
                HealthEntry.ended_at > after, HealthEntry.ended_at <= before,
            )
            .order_by(HealthEntry.ended_at.desc()).limit(1)
        )).scalar_one_or_none()

    async def overlapping_sleep(self, user_id: int, start: datetime, end: datetime) -> Optional[HealthEntry]:
        """A finished sleep sharing time with [start, end] (two can't be real)."""
        return (await self.session.execute(
            select(HealthEntry)
            .where(
                HealthEntry.user_id == user_id, HealthEntry.kind == "sleep",
                HealthEntry.occurred_at < end, HealthEntry.ended_at > start,
            )
            .order_by(HealthEntry.ended_at.desc()).limit(1)
        )).scalar_one_or_none()

    # --- workouts --------------------------------------------------------

    async def last_exercise_day(
        self, user_id: int, title_key: str, before_date: Optional[str] = None
    ) -> Sequence[HealthEntry]:
        """Every record of this exercise on the last day it was done
        (strictly before *before_date*, so today's earlier sets don't count
        as "last time")."""
        where = [
            HealthEntry.user_id == user_id, HealthEntry.kind == "workout", HealthEntry.title_key == title_key,
        ]
        if before_date is not None:
            where.append(HealthEntry.local_date < before_date)
        day = (await self.session.execute(select(func.max(HealthEntry.local_date)).where(*where))).scalar_one_or_none()
        if day is None:
            return []
        return (await self.session.execute(
            select(HealthEntry).where(*where, HealthEntry.local_date == day)
            .order_by(HealthEntry.occurred_at, HealthEntry.id)
        )).scalars().all()

    async def exercise_days(self, user_id: int, title_key: str, since: str) -> int:
        return (await self.session.execute(
            select(func.count(func.distinct(HealthEntry.local_date))).where(
                HealthEntry.user_id == user_id, HealthEntry.kind == "workout",
                HealthEntry.title_key == title_key, HealthEntry.local_date >= since,
            )
        )).scalar_one()

    async def exercise_frequency(self, user_id: int, since: str, limit: int) -> list[tuple[str, int, int, str]]:
        """(title_key, days since *since*, days in total, last day), most recent first."""
        day = HealthEntry.local_date
        recent = func.count(func.distinct(day)).filter(day >= since)
        rows = await self.session.execute(
            select(HealthEntry.title_key, recent, func.count(func.distinct(day)), func.max(day))
            .where(
                HealthEntry.user_id == user_id, HealthEntry.kind == "workout", HealthEntry.title_key.is_not(None)
            )
            .group_by(HealthEntry.title_key)
            .order_by(recent.desc(), func.max(day).desc(), HealthEntry.title_key).limit(limit)
        )
        return [tuple(row) for row in rows]
