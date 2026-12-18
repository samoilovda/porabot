"""Morning exercise: one "done" button in the diary on top of an ordinary
day-based habit. The habit, its events, streak, undo, briefs and reports are
all Porabot's own; the diary only finds the habit, marks it and counts days.
"""

import asyncio
from datetime import timedelta
from typing import Any, Optional

from bot.database.dao.habit_event import HabitEventDAO, cycle_key_for_fluid
from bot.database.dao.reminder import ReminderDAO
from bot.database.models import Reminder
from bot.lexicon import get_l10n
from bot.services.habit_completion import set_daily_completion
from bot.services.health_diary import HealthDiaryService

# Two quick first taps must not create the habit twice.
_lock = asyncio.Lock()


def _titles() -> set[str]:
    """The habit keeps its name when the interface language changes."""
    return {get_l10n(lang)["health_habit_morning"] for lang in ("ru", "en", "es", "pt")}


class MorningExercise:
    def __init__(self, diary: HealthDiaryService) -> None:
        self.diary = diary
        self.user = diary.user
        self.reminders = ReminderDAO(diary.dao.session)
        self.events = HabitEventDAO(diary.dao.session)

    async def _habit(self) -> Optional[Reminder]:
        titles = _titles()
        habits = await self.reminders.get_active_fluid_habits(self.user.id)
        return next((h for h in habits if h.reminder_text in titles), None)

    async def done_today(self) -> bool:
        habit = await self._habit()
        return habit is not None and await self.events.has_event_for_cycle(
            habit.id, cycle_key_for_fluid(self.diary.today.isoformat())
        )

    async def mark(self, l10n: dict[str, Any], *, undo: bool = False) -> bool:
        """Commits. False if nothing changed (already so, or paused).
        Raises ReminderValidationError if there is no room for another habit."""
        async with _lock:
            habit = await self._habit()
            if habit is None:
                if undo:
                    return False
                habit = await self.reminders.create_reminder(
                    user_id=self.user.id, text=l10n["health_habit_morning"],
                    # Same parameters as habits.cb_fluid_habit_mode, "brief only".
                    execution_time=self.diary.now + timedelta(days=365 * 5), is_recurring=True, rrule_string=None,
                    is_habit=True, is_fluid_habit=True, fluid_mode="brief_only", is_nagging=False, nagging_max_repeats=0,
                )
            return await set_daily_completion(
                self.reminders, self.events, habit, self.user, self.diary.today.isoformat(), undo=undo
            )

    async def days(self, first: str, last: str) -> int:
        return len(await self.morning_days(first, last))

    async def morning_days(self, first: str, last: str) -> set[str]:
        titles = _titles()
        events = await self.events.get_events_in_range(self.user.id, first, last)
        return {e.local_date for e in events if e.outcome == "done" and e.habit_text in titles}
