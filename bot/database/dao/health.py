"""HealthDAO — data access for the owner's health diary."""

from datetime import datetime
from typing import Optional, Sequence

from sqlalchemy import delete, func, select, update

from bot.database.dao.base import BaseDAO
from bot.database.models import (
    HealthEntry,
    HealthEntryProduct,
    HealthExerciseSet,
    HealthProduct,
    HealthProgramExercise,
    HealthProgramPart,
    HealthWorkout,
    HealthWorkoutItem,
)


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
        """Anything "Clear all" would take from the diary."""
        for model in (HealthEntry, HealthProduct, HealthProgramPart):
            if (await self.session.execute(select(model.id).where(model.user_id == user_id).limit(1))).first():
                return True
        return False

    async def delete_for_user(self, user_id: int) -> None:
        """Everything the diary holds: records, workouts, program, products."""
        # Children first, spelled out: it must not depend on FK enforcement.
        for child, column, parent in (
            (HealthWorkoutItem, HealthWorkoutItem.workout_id, HealthWorkout),
            (HealthExerciseSet, HealthExerciseSet.entry_id, HealthEntry),
            (HealthEntryProduct, HealthEntryProduct.entry_id, HealthEntry),
            (HealthProgramExercise, HealthProgramExercise.part_id, HealthProgramPart),
        ):
            owned = select(parent.id).where(parent.user_id == user_id)
            await self.session.execute(
                delete(child).where(column.in_(owned)).execution_options(synchronize_session=False)
            )
        for model in (HealthWorkout, HealthEntry, HealthProgramPart, HealthProduct):
            await self.session.execute(
                delete(model).where(model.user_id == user_id).execution_options(synchronize_session=False)
            )

    # --- meal plan, training program, workouts ---------------------------

    async def products(self, user_id: int) -> Sequence[HealthProduct]:
        return (await self.session.execute(
            select(HealthProduct).where(HealthProduct.user_id == user_id).order_by(HealthProduct.position)
        )).scalars().all()

    async def replace_products(self, user_id: int, products: Sequence[HealthProduct]) -> None:
        await self.session.execute(delete(HealthProduct).where(HealthProduct.user_id == user_id))
        self.session.add_all(products)
        await self.session.flush()

    async def program(self, user_id: int) -> Sequence[HealthProgramPart]:
        return (await self.session.execute(
            select(HealthProgramPart).where(HealthProgramPart.user_id == user_id).order_by(HealthProgramPart.position)
        )).scalars().all()

    async def active_workout(self, user_id: int, since: datetime) -> Optional[HealthWorkout]:
        # populate_existing: a deleted record is unlinked by the database.
        return (await self.session.execute(
            select(HealthWorkout)
            .where(
                HealthWorkout.user_id == user_id, HealthWorkout.finished_at.is_(None),
                HealthWorkout.started_at > since,
            )
            .order_by(HealthWorkout.started_at.desc(), HealthWorkout.id.desc()).limit(1)
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()

    async def finish_workouts(self, user_id: int, at: datetime) -> None:
        await self.session.execute(
            update(HealthWorkout).where(HealthWorkout.user_id == user_id, HealthWorkout.finished_at.is_(None))
            .values(finished_at=at)
        )

    async def last_workout_days(self, user_id: int) -> dict[str, str]:
        """{part title: last day with at least one recorded exercise}."""
        rows = await self.session.execute(
            select(HealthWorkout.title, func.max(HealthWorkout.local_date))
            .join(HealthWorkoutItem, HealthWorkoutItem.workout_id == HealthWorkout.id)
            .where(HealthWorkout.user_id == user_id, HealthWorkoutItem.entry_id.is_not(None))
            .group_by(HealthWorkout.title)
        )
        return {title: day for title, day in rows}

    async def workouts(self, user_id: int) -> Sequence[HealthWorkout]:
        return (await self.session.execute(
            select(HealthWorkout).where(HealthWorkout.user_id == user_id).order_by(HealthWorkout.started_at)
        )).scalars().all()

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
