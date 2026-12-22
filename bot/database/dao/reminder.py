"""ReminderDAO — data access for Reminder rows: plain tasks, recurring
tasks, and (is_habit/is_fluid_habit) habits share this one model and DAO.

Soft-delete, not hard-delete, for both tasks and completions: a one-off
task's row becomes status='completed'; a recurring one stays 'pending' but
hides the just-finished cycle via completed_for_execution_time until the
next occurrence rolls around (see mark_done). A tap on Delete instead sets
pending_delete_at and leaves the row alone for the undo window — every
query here that lists/schedules/reconciles active reminders excludes rows
where it's set; bot/services/delete_cleanup.py hard-deletes them once the
window elapses.
"""

import json
from datetime import datetime, timedelta
from typing import Optional, Sequence

import pytz
from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert

# Import BaseDAO from base module (generic CRUD operations)
from bot.database.dao.base import BaseDAO
from bot.database.dao.errors import (
    ActiveHabitsLimitError,
    ActiveRemindersLimitError,
    ReminderTextTooLongError,
)

# Import Reminder model for type hints and query construction
from bot.database.models import Reminder, ReminderKind, UiContext, is_habit_like
from bot.utils.time_ext import (
    habit_cycle_grace,
    local_day_bounds_utc,
    local_days_ago_utc,
    previous_occurrence_utc,
)
from bot.utils.timezone import resolve_timezone

# fix(2.2): "%" and "_" are LIKE wildcards — user-supplied search/tag text
# containing them (e.g. "скидка 50%") must be treated as a literal, not a
# pattern. Escape the escape character itself first, then the wildcards,
# and pass escape="\\" to ilike(...) at every call site below.
_LIKE_ESCAPE_CHAR = "\\"


def _escape_like(value: str) -> str:
    return (
        value.replace(_LIKE_ESCAPE_CHAR, _LIKE_ESCAPE_CHAR * 2)
        .replace("%", f"{_LIKE_ESCAPE_CHAR}%")
        .replace("_", f"{_LIKE_ESCAPE_CHAR}_")
    )


class ReminderDAO(BaseDAO[Reminder]):
    """CRUD plus habit-streak, fluid-habit, and daily-brief queries for
    Reminder rows — see the module docstring above for the soft-delete
    conventions every method here follows."""

    model = Reminder  # Class attribute - set by concrete DAO subclass

    async def save_snooze_cycle(self, reminder: Reminder, cycle_due_ts: int) -> None:
        """Persist the cycle alongside the pending snooze in the same transaction."""
        stmt = insert(UiContext).values(
            token=f"{reminder.id:016x}", user_id=reminder.user_id, kind="snooze",
            payload_json=json.dumps([reminder.snoozed_until.isoformat(), cycle_due_ts]),
            expires_at=datetime.max,
        )
        await self.session.execute(stmt.on_conflict_do_update(
            index_elements=[UiContext.token],
            set_={"user_id": stmt.excluded.user_id, "payload_json": stmt.excluded.payload_json},
        ))

    async def get_snooze_cycle(self, reminder: Reminder) -> Optional[int]:
        snoozed_until = getattr(reminder, "snoozed_until", None)
        if snoozed_until is None:
            return None
        payload = await self.session.scalar(select(UiContext.payload_json).where(
            UiContext.token == f"{reminder.id:016x}", UiContext.user_id == reminder.user_id, UiContext.kind == "snooze",
        ))
        if payload is not None:
            scheduled_at, cycle_due_ts = json.loads(payload)
            if scheduled_at == snoozed_until.isoformat():
                return cycle_due_ts
        return None

    # How long Undo can bring a completed "repeat after completion" cycle back.
    CLOSED_CYCLE_LIFETIME = timedelta(days=2)

    async def save_closed_cycle(self, reminder: Reminder, payload: dict) -> None:
        """Remember what the last closed cycle of a "repeat after completion"
        reminder looked like (bot/services/completion_cycle.py), for Undo."""
        stmt = insert(UiContext).values(
            token=f"c{reminder.id:015x}", user_id=reminder.user_id, kind="closedcycle",
            payload_json=json.dumps(payload),
            expires_at=datetime.now(pytz.UTC).replace(tzinfo=None) + self.CLOSED_CYCLE_LIFETIME,
        )
        await self.session.execute(stmt.on_conflict_do_update(
            index_elements=[UiContext.token],
            set_={
                "user_id": stmt.excluded.user_id,
                "payload_json": stmt.excluded.payload_json,
                "expires_at": stmt.excluded.expires_at,
            },
        ))

    async def get_closed_cycle(self, reminder: Reminder) -> Optional[dict]:
        payload = await self.session.scalar(select(UiContext.payload_json).where(
            UiContext.token == f"c{reminder.id:015x}",
            UiContext.user_id == reminder.user_id,
            UiContext.kind == "closedcycle",
            UiContext.expires_at > datetime.now(pytz.UTC).replace(tzinfo=None),
        ))
        return json.loads(payload) if payload is not None else None

    async def drop_closed_cycle(self, reminder: Reminder) -> None:
        await self.session.execute(delete(UiContext).where(
            UiContext.token == f"c{reminder.id:015x}", UiContext.kind == "closedcycle",
        ))

    async def cleanup_closed_snooze_contexts(self) -> None:
        active_snooze = select(Reminder.id).where(
            func.printf("%016x", Reminder.id) == UiContext.token,
            Reminder.user_id == UiContext.user_id,
            Reminder.snoozed_until.is_not(None),
        ).exists()
        await self.session.execute(delete(UiContext).where(UiContext.kind == "snooze", ~active_snooze))

    @staticmethod
    def _priority_order():
        """4.3: priority 1 (highest) sorts first, NULL priority sorts last,
        execution_time/id break ties — used by every "active task list"
        query so priority affects both the task list and (via
        get_today_pending_tasks) the morning brief."""
        return (func.coalesce(Reminder.priority, 4), Reminder.execution_time, Reminder.id)

    # 3.2: access is intentionally open (WhitelistMiddleware disabled) with
    # only a per-user request-RATE cap (RateLimitMiddleware), no cap on
    # total VOLUME — one user could create an unbounded number of reminders,
    # each a DB row plus (for habits) work for five different minutely cron
    # jobs. Separate pools so a heavy task list doesn't block a new habit
    # and vice versa.
    MAX_ACTIVE_REMINDERS = 200
    MAX_ACTIVE_HABITS = 50
    # B-15 (2026-11-04 audit): a one-off task overdue this long no longer
    # counts toward MAX_ACTIVE_REMINDERS — ignoring old tasks used to lock a
    # user out of creating new ones (they stay listed under "Overdue").
    STALE_OVERDUE_AFTER = timedelta(days=30)

    async def reset_forbidden_strikes(self, user_id: int) -> int:
        """B-07: forget every TelegramForbiddenError strike on the user's
        active reminders — called once they unblock the bot. Without this,
        a reminder that reached FORBIDDEN_STRIKES_LIMIT while the user was
        blocked stayed excluded from reconcile_jobs_with_db forever and
        never fired again. Returns how many reminders were revived."""
        result = await self.session.execute(
            update(Reminder)
            .where(
                Reminder.user_id == user_id,
                Reminder.status == "pending",
                Reminder.forbidden_strikes > 0,
            )
            .values(forbidden_strikes=0)
        )
        await self.session.flush()
        return int(result.rowcount or 0)

    async def delete_for_user(self, user_id: int) -> None:
        """Drop every reminder of a user in one statement — for full
        account reset. Caller is responsible for removing the matching
        scheduler jobs (this DAO has no reference to SchedulerService)."""
        await self.session.execute(delete(Reminder).where(Reminder.user_id == user_id))
        await self.session.flush()

    async def create_reminder(
        self,
        user_id: int,
        text: str,
        execution_time: datetime,
        *,
        is_recurring: bool = False,
        rrule_string: Optional[str] = None,
        repeat_after_completion: bool = False,
        remind_before_minutes: Optional[int] = None,
        is_habit: bool = False,
        is_fluid_habit: bool = False,
        fluid_mode: Optional[str] = None,
        is_nagging: bool = False,
        nagging_max_repeats: int = 3,
        tags: Optional[str] = None,
        priority: Optional[int] = None,
        media_file_id: Optional[str] = None,
        media_type: Optional[str] = None,
    ) -> Reminder:
        """Insert a new reminder, flush, and return it with `id` populated.

        *execution_time* must already be naive UTC (callers convert before
        calling this). Raises ValueError if *text* exceeds 3000 chars, if
        *nagging_max_repeats* is negative, or if the user is already at
        MAX_ACTIVE_REMINDERS / MAX_ACTIVE_HABITS (whichever pool applies).
        """
        # SECURITY FIX: Validate text length to prevent Telegram API errors
        # Telegram message limit is 4096 chars, but we need room for prefix/formatting
        MAX_TEXT_LENGTH = 3000

        if len(text) > MAX_TEXT_LENGTH:
            raise ReminderTextTooLongError(
                f"Reminder text too long ({len(text)} chars). Maximum allowed: {MAX_TEXT_LENGTH} chars.",
                length=len(text),
                max_length=MAX_TEXT_LENGTH,
            )
        if nagging_max_repeats < 0:
            raise ValueError("nagging_max_repeats cannot be negative.")

        is_any_habit = is_habit or is_fluid_habit
        stale_before = datetime.now(pytz.UTC).replace(tzinfo=None) - self.STALE_OVERDUE_AFTER
        active_count_result = await self.session.execute(
            select(func.count())
            .select_from(Reminder)
            .where(
                Reminder.user_id == user_id,
                Reminder.status == "pending",
                Reminder.pending_delete_at.is_(None),
                Reminder.is_habit.is_(is_any_habit),
                or_(Reminder.is_recurring.is_(True), Reminder.execution_time >= stale_before),
            )
        )
        active_count = active_count_result.scalar_one()
        limit = self.MAX_ACTIVE_HABITS if is_any_habit else self.MAX_ACTIVE_REMINDERS
        if active_count >= limit:
            error_cls = ActiveHabitsLimitError if is_any_habit else ActiveRemindersLimitError
            raise error_cls(
                f"You already have {active_count} active {'habits' if is_any_habit else 'reminders'}. "
                f"Maximum allowed: {limit}. Delete some before adding more.",
                count=active_count,
                limit=limit,
            )

        reminder = Reminder(
            user_id=user_id,
            reminder_text=text,
            execution_time=execution_time,
            is_recurring=is_recurring,
            rrule_string=rrule_string,
            repeat_after_completion=bool(repeat_after_completion and is_recurring and rrule_string),
            remind_before_minutes=(
                int(remind_before_minutes)
                if remind_before_minutes is not None and int(remind_before_minutes) > 0
                else None
            ),
            is_habit=(is_habit or is_fluid_habit),
            is_fluid_habit=is_fluid_habit,
            fluid_mode=fluid_mode,
            habit_active_due_at=execution_time if is_habit else None,
            # A-02: the series' fixed anchor — see Reminder.rrule_dtstart's
            # docstring. Only meaningful (and only set) for a recurring
            # reminder with an actual rule; NULL for a plain one-off.
            rrule_dtstart=execution_time if (is_recurring and rrule_string) else None,
            is_nagging=is_nagging,
            nagging_max_repeats=nagging_max_repeats,
            tags=tags,
            priority=priority,
            media_file_id=media_file_id,
            media_type=media_type,
        )
        self.session.add(reminder)
        await self.session.flush()  # Flush to populate auto-generated ID
        return reminder

    async def get_owned(
        self, reminder_id: int, user_id: int, *, include_pending_delete: bool = False
    ) -> Optional[Reminder]:
        """
        Fetch a reminder by id, but only if it belongs to *user_id*.

        Prevents IDOR: callback handlers must never act on a reminder_id
        taken from callback.data without confirming the caller owns it.

        3: also excludes rows with pending_delete_at set by default — a
        stale callback from a message sent before Delete was tapped must
        not be able to complete/snooze/edit a task sitting in its undo
        window. Only callback_undo_delete (the one caller that legitimately
        needs to see and restore a soft-deleted row) should pass
        include_pending_delete=True.

        Returns:
            Reminder if found, owned by user_id, and (unless opted out)
            not pending deletion — otherwise None.
        """
        reminder = await self.get_by_id(reminder_id)
        if reminder is None or reminder.user_id != user_id:
            return None
        if not include_pending_delete and reminder.pending_delete_at is not None:
            return None
        return reminder

    async def get_user_reminders(self, user_id: int) -> Sequence[Reminder]:
        """
        Get all PENDING reminders for a user, ordered by execution_time ASC.

        This is the primary method for displaying the task list to users.
        It filters by status='pending' so completed tasks don't appear in the list.

        Args:
            user_id: Telegram user ID (foreign key)

        Returns:
            Sequence[Reminder]: List of pending reminders ordered by execution time

        Side Effects:
          None - read-only operation

        Example:
            >>> tasks = await dao.get_user_reminders(123456)
            # Returns list like [Reminder(id=1, ...), Reminder(id=2, ...)]

            for task in tasks:
                print(f"🔔 {task.reminder_text} at {task.execution_time}")
        """
        result = await self.session.execute(
            select(Reminder)
            .where(
                Reminder.user_id == user_id,  # Filter by owner
                Reminder.status == "pending",  # Only show pending tasks
                Reminder.is_fluid_habit.is_(False),  # Fluid habits live in Habits UI
                Reminder.pending_delete_at.is_(None),  # Hide soft-deleted (undo window)
                # Hide recurring reminders already completed for current cycle.
                # They become visible again after execution_time rolls forward.
                or_(
                    Reminder.completed_for_execution_time.is_(None),
                    Reminder.completed_for_execution_time < Reminder.execution_time,
                ),
            )
            # .id as a tiebreaker makes the order fully stable across
            # requests (two tasks with the identical execution_time could
            # otherwise swap positions between page loads, which would
            # shuffle pagination).
            .order_by(*self._priority_order())  # 4.3: priority first, then when task fires (earliest first)
        )
        return result.scalars().all()

    async def mark_done(
        self, reminder_id: int, *, due_at: Optional[datetime] = None, preserve_snooze: bool = False,
    ) -> None:
        """
        Mark a reminder as done.

        For one-time tasks, sets status='completed'.
        For recurring tasks, keeps status='pending' but marks the current execution
        slot as completed so active lists can hide it until next cycle.

        Args:
            reminder_id: Primary key of reminder to mark as done
            due_at: UTC-naive cycle timestamp carried by the button, at second precision.
                Equal to execution_time, it closes that cycle even ahead of time
            preserve_snooze: Keep a pending snooze when it belongs to a different cycle

        Returns:
            None

        Side Effects:
          Updates status/completion fields

        "Now" below is computed via pytz.UTC rather than the deprecated
        datetime.utcnow(), then stripped to naive UTC — see this module's
        timezone invariant.

        Example:
            >>> await dao.mark_done(456)  # Marks reminder #456 as done
        """
        reminder = await self.get_by_id(reminder_id)
        if reminder:
            now_utc_naive = datetime.now(pytz.UTC).replace(tzinfo=None)
            execution_time_cmp = reminder.execution_time
            if execution_time_cmp.tzinfo is not None:
                execution_time_cmp = execution_time_cmp.astimezone(pytz.UTC).replace(tzinfo=None)
            if reminder.is_recurring:
                # Recurring reminders stay active, but current execution slot
                # disappears from active lists until execution_time moves forward.
                reminder.status = "pending"
                # If execution_time has already been rolled forward by scheduler
                # (common path after reminder firing), do not hide the next cycle.
                if due_at is None or execution_time_cmp.replace(microsecond=0) == due_at:
                    if due_at is not None or execution_time_cmp <= now_utc_naive:
                        reminder.completed_for_execution_time = reminder.execution_time
                    else:
                        reminder.completed_for_execution_time = None
            else:
                reminder.status = "completed"
                reminder.completed_for_execution_time = reminder.execution_time

            # Store naive UTC datetime for consistency with execution_time field
            # and local-day boundary queries converted to naive UTC.
            reminder.completed_at = now_utc_naive
            reminder.last_completion_note = None
            reminder.last_nag_chat_id = None
            reminder.last_nag_message_id = None
            if not preserve_snooze:
                reminder.snooze_count = 0
                reminder.snoozed_until = None

            await self.session.flush()

    async def apply_habit_streak_completion(
        self,
        reminder_id: int,
        *,
        due_at_utc_naive: datetime,
        completed_at_utc_naive: datetime,
    ) -> dict[str, bool]:
        """
        Update habit streak counters for one completed due cycle.

        Completion counts toward streak only if done within 24h after due time.
        """
        reminder = await self.get_by_id(reminder_id)
        if not reminder or not is_habit_like(reminder):
            return {"already_counted": False, "counted": False, "late": False}

        if due_at_utc_naive.tzinfo is not None:
            due_at_utc_naive = due_at_utc_naive.astimezone(pytz.UTC).replace(tzinfo=None)
        if completed_at_utc_naive.tzinfo is not None:
            completed_at_utc_naive = completed_at_utc_naive.astimezone(pytz.UTC).replace(tzinfo=None)

        user_tz = await self._owner_timezone(reminder)
        grace = habit_cycle_grace(
            *self._rule_and_anchor(reminder), user_tz, due_at_utc_naive
        )

        # Re-completing the exact cycle an Undo just reverted restores the
        # streak it had before the revert (which only decremented by one),
        # instead of restarting the chain at 1 — there is no stored history
        # of earlier cycles to recompute the gap-based streak from.
        if (
            getattr(reminder, "habit_undo_pending", False)
            and reminder.habit_last_completed_due_at == due_at_utc_naive
        ):
            reminder.habit_undo_pending = False
            if completed_at_utc_naive > (due_at_utc_naive + grace):
                reminder.habit_streak_current = 0
                await self.session.flush()
                return {"already_counted": False, "counted": False, "late": True}
            reminder.habit_streak_current = max(0, int(reminder.habit_streak_current or 0)) + 1
            reminder.habit_streak_best = max(
                reminder.habit_streak_current, max(0, int(reminder.habit_streak_best or 0))
            )
            await self.session.flush()
            return {"already_counted": False, "counted": True, "late": False}
        if getattr(reminder, "habit_undo_pending", False):
            reminder.habit_undo_pending = False

        last_done_due = reminder.habit_last_completed_due_at
        if last_done_due and due_at_utc_naive <= last_done_due:
            return {"already_counted": True, "counted": False, "late": False}

        # B-08: a cycle stays completable until the rule's next occurrence
        # (min 24h) — a fixed 24h made a weekly habit's Tuesday completion of
        # Monday's cycle "late".
        if completed_at_utc_naive > (due_at_utc_naive + grace):
            reminder.habit_streak_current = 0
            await self.session.flush()
            return {"already_counted": False, "counted": False, "late": True}

        prev_due = reminder.habit_last_completed_due_at
        if prev_due is not None and self._cycles_are_consecutive(reminder, user_tz, prev_due, due_at_utc_naive):
            new_streak = max(0, int(reminder.habit_streak_current or 0)) + 1
        else:
            new_streak = 1

        reminder.habit_streak_current = new_streak
        reminder.habit_streak_best = max(new_streak, max(0, int(reminder.habit_streak_best or 0)))
        reminder.habit_last_completed_due_at = due_at_utc_naive
        await self.session.flush()
        return {"already_counted": False, "counted": True, "late": False}

    async def _owner_timezone(self, reminder) -> str:
        from bot.database.models import User

        user_id = getattr(reminder, "user_id", None)
        if user_id is None or not hasattr(self.session, "get"):
            return "UTC"
        user = await self.session.get(User, user_id)
        return getattr(user, "timezone", None) or "UTC"

    @staticmethod
    def _rule_and_anchor(reminder) -> tuple[Optional[str], Optional[datetime]]:
        """The habit's recurrence rule and series anchor (None, None) for a
        non-recurring row. getattr: unit tests pass lightweight stand-ins."""
        if not getattr(reminder, "is_recurring", False):
            return None, None
        anchor = getattr(reminder, "rrule_dtstart", None) or getattr(reminder, "execution_time", None)
        return getattr(reminder, "rrule_string", None), anchor

    @staticmethod
    def _cycles_are_consecutive(reminder, user_tz: str, prev_due: datetime, due: datetime) -> bool:
        """Whether *prev_due* (the last completed cycle) is the cycle
        immediately before *due* under the habit's own rule.

        B-08 (2026-11-04 audit): this used to be a fixed 12–36h gap, which
        only fits FREQ=DAILY — a Mon–Fri habit restarted its streak every
        Monday and a weekly habit never got past 1. Now: consecutive iff no
        whole expected occurrence lies strictly between the two, i.e.
        prev_due falls after the occurrence BEFORE the expected previous
        one. The window (not exact equality) tolerates a habit whose time
        was moved by a few hours."""
        if prev_due >= due:
            return False
        rrule_string, anchor = ReminderDAO._rule_and_anchor(reminder)
        if rrule_string and anchor is not None:
            try:
                expected_prev = previous_occurrence_utc(rrule_string, anchor, user_tz, due)
                if expected_prev is not None:
                    before_that = previous_occurrence_utc(rrule_string, anchor, user_tz, expected_prev)
                    return before_that is None or prev_due > before_that
                # *due* is the series' first occurrence (e.g. the habit's time
                # was just edited): allow one period plus slack.
                period = habit_cycle_grace(rrule_string, anchor, user_tz, due)
                return due - prev_due <= max(timedelta(hours=36), period + timedelta(hours=12))
            except (ValueError, TypeError):
                pass
        # No usable rule: daily-shaped gap, DST-tolerant (roughly 24h ± 12h).
        return timedelta(hours=12) <= due - prev_due <= timedelta(hours=36)

    async def mark_habit_not_today(
        self, reminder_id: int, *, due_at: Optional[datetime] = None, preserve_snooze: bool = False,
    ) -> None:
        """
        Close the current habit cycle as unresolved ("Not today").

        Hides the cycle from active lists like mark_done, but deliberately
        does NOT set completed_at — the evening brief counts completions by
        completed_at, and a "Not today" habit must not show up there as done.
        """
        reminder = await self.get_by_id(reminder_id)
        if reminder:
            now_utc_naive = datetime.now(pytz.UTC).replace(tzinfo=None)
            execution_time_cmp = reminder.execution_time
            if execution_time_cmp.tzinfo is not None:
                execution_time_cmp = execution_time_cmp.astimezone(pytz.UTC).replace(tzinfo=None)
            # Same guard as mark_done: only hide the cycle that already fired,
            # otherwise we'd hide a cycle already rolled forward by the scheduler.
            if execution_time_cmp <= now_utc_naive and (
                due_at is None or execution_time_cmp.replace(microsecond=0) == due_at
            ):
                reminder.completed_for_execution_time = reminder.execution_time
            reminder.last_nag_chat_id = None
            reminder.last_nag_message_id = None
            if not preserve_snooze:
                reminder.snooze_count = 0
                reminder.snoozed_until = None
            await self.session.flush()

    async def revert_habit_streak_completion(
        self,
        reminder_id: int,
        *,
        due_at_utc_naive: datetime,
    ) -> None:
        """
        Undo the streak effect of apply_habit_streak_completion() for one due cycle.

        Only reverts when habit_last_completed_due_at still matches due_at_utc_naive
        (i.e. nothing else completed a later cycle in the meantime), so an Undo can't
        clobber streak progress made after the completion it's undoing. Leaves
        habit_last_completed_due_at pointing at this cycle and sets
        habit_undo_pending so a re-completion of the same cycle restores the
        exact streak instead of restarting the chain at 1.
        """
        reminder = await self.get_by_id(reminder_id)
        if not reminder:
            return

        if due_at_utc_naive.tzinfo is not None:
            due_at_utc_naive = due_at_utc_naive.astimezone(pytz.UTC).replace(tzinfo=None)

        if reminder.habit_last_completed_due_at != due_at_utc_naive:
            return

        reminder.habit_streak_current = max(0, int(reminder.habit_streak_current or 0) - 1)
        reminder.habit_undo_pending = True
        await self.session.flush()

    async def set_last_completion_note(self, reminder_id: int, note: str) -> None:
        """Attach a note to the latest completion of a reminder."""
        reminder = await self.get_by_id(reminder_id)
        if reminder:
            reminder.last_completion_note = note
            await self.session.flush()

    async def get_today_tasks_by_status(
        self,
        user_id: int,
        user_tz_str: str,
        status: str,
        *,
        include_snoozed: bool = False,
        now_utc: Optional[datetime] = None,
    ) -> Sequence[Reminder]:
        """
        Fetch tasks for 'today' based on the user's local timezone.

        This method is used by daily briefs to show morning/evening summaries.
        It converts the user's local day boundaries to UTC before querying,
        ensuring correct results regardless of user timezone.

        Args:
            user_id: Telegram user ID (foreign key)
            user_tz_str: User's timezone string (e.g., "Europe/Moscow")
            status: Filter by 'pending' or 'completed'
            include_snoozed: Include pending snoozes due today for the morning brief

        Returns:
            Sequence[Reminder]: List of tasks for today ordered by execution time

        Comparing naive local timestamps directly against execution_time
        (stored UTC) would put tasks on the wrong day for any non-UTC
        user, so the day boundary below is computed in the user's local
        timezone and converted to UTC before querying.

        Example:
            >>> today_pending = await dao.get_today_tasks_by_status(
            ...     user_id=123456,
            ...     user_tz_str="Europe/Moscow",
            ...     status="pending"
            ... )
        """
        # A-20: DST-safe day boundaries — see local_day_bounds_utc's
        # docstring for why the previous now_local.replace(hour=0, ...)
        # arithmetic on an already-localized datetime could shift a task
        # out of (or into) "today" on the day of a DST transition.
        start_utc, end_utc = (
            local_day_bounds_utc(user_tz_str, now_utc=now_utc)
            if now_utc is not None
            else local_day_bounds_utc(user_tz_str)
        )

        if status == "completed":
            # Completed list is based on completion moment, not current status,
            # so recurring tasks that continue to next cycle still appear here.
            stmt = (
                select(Reminder)
                .where(
                    Reminder.user_id == user_id,
                    Reminder.is_fluid_habit.is_(False),
                    Reminder.completed_at.is_not(None),
                    Reminder.completed_at >= start_utc,
                    Reminder.completed_at < end_utc,
                )
                .order_by(Reminder.completed_at.desc())
            )
        else:
            due_today = and_(
                Reminder.execution_time >= start_utc,
                Reminder.execution_time < end_utc,
                or_(
                    Reminder.completed_for_execution_time.is_(None),
                    Reminder.completed_for_execution_time < Reminder.execution_time,
                ),
            )
            ordering = self._priority_order()
            if include_snoozed:
                displayed_time = case((due_today, Reminder.execution_time), else_=Reminder.snoozed_until)
                ordering = (ordering[0], displayed_time, ordering[2])
                due_today = or_(due_today, and_(Reminder.snoozed_until >= start_utc, Reminder.snoozed_until < end_utc))
            stmt = (
                select(Reminder)
                .where(
                    Reminder.user_id == user_id,  # Filter by owner
                    Reminder.is_fluid_habit.is_(False),
                    Reminder.status == status,   # Filter by status (pending/completed)
                    Reminder.pending_delete_at.is_(None),  # Hide soft-deleted (undo window)
                    due_today,
                )
                .order_by(*ordering)
            )

        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def get_today_pending_tasks(
        self,
        user_id: int,
        user_tz_str: str,
        *,
        include_snoozed: bool = False,
        now_utc: Optional[datetime] = None,
    ) -> Sequence[Reminder]:
        """
        Get today's pending tasks for daily briefs.

        Convenience wrapper around get_today_tasks_by_status(status='pending').

        Args:
            user_id: Telegram user ID (foreign key)
            user_tz_str: User's timezone string (e.g., "Europe/Moscow")

        Returns:
            Sequence[Reminder]: List of pending tasks for today

        Example:
            >>> pending = await dao.get_today_pending_tasks(123456, "Europe/Moscow")
        """
        return await self.get_today_tasks_by_status(
            user_id, user_tz_str, "pending", include_snoozed=include_snoozed, now_utc=now_utc
        )

    async def get_today_completed_tasks(
        self,
        user_id: int,
        user_tz_str: str,
        *,
        now_utc: Optional[datetime] = None,
    ) -> Sequence[Reminder]:
        """
        Get today's completed tasks for daily briefs.

        Convenience wrapper around get_today_tasks_by_status(status='completed').

        Args:
            user_id: Telegram user ID (foreign key)
            user_tz_str: User's timezone string (e.g., "Europe/Moscow")

        Returns:
            Sequence[Reminder]: List of completed tasks for today

        Example:
            >>> completed = await dao.get_today_completed_tasks(123456, "Europe/Moscow")
        """
        return await self.get_today_tasks_by_status(user_id, user_tz_str, "completed", now_utc=now_utc)

    async def get_recent_completed_tasks(
        self,
        user_id: int,
        user_tz_str: str,
        days: int = 7,
    ) -> Sequence[Reminder]:
        """
        Get recently completed tasks for UI history (e.g., last 7 days).

        Uses completion timestamp (completed_at), not status, so recurring
        reminders are included in history even when they remain active.

        Args:
            user_id: Telegram user ID (foreign key)
            user_tz_str: User's timezone string (e.g., "Europe/Moscow")
            days: Rolling window size in days. Minimum: 1

        Returns:
            Sequence[Reminder]: Completed reminders in the rolling window,
            newest first.
        """
        days = max(1, int(days))
        # A-20: DST-safe rolling window — see local_days_ago_utc's docstring.
        start_utc, end_utc = local_days_ago_utc(user_tz_str, days)

        result = await self.session.execute(
            select(Reminder)
            .where(
                Reminder.user_id == user_id,
                Reminder.is_fluid_habit.is_(False),
                Reminder.completed_at.is_not(None),
                Reminder.completed_at >= start_utc,
                Reminder.completed_at <= end_utc,
            )
            .order_by(Reminder.completed_at.desc())
        )
        return result.scalars().all()

    async def get_overdue_pending_tasks(
        self,
        user_id: int,
        *,
        min_minutes_overdue: int = 30,
        limit: Optional[int] = None,
        max_days_overdue: Optional[int] = None,
    ) -> Sequence[Reminder]:
        """
        Get pending tasks that are overdue by at least *min_minutes_overdue*
        (and, with *max_days_overdue*, by at most that many days).
        """
        threshold_utc = datetime.now(pytz.UTC).replace(tzinfo=None) - timedelta(minutes=max(0, min_minutes_overdue))
        extra = []
        if max_days_overdue is not None:
            extra.append(
                Reminder.execution_time >= datetime.now(pytz.UTC).replace(tzinfo=None) - timedelta(days=max_days_overdue)
            )
        stmt = (
            select(Reminder)
            .where(
                Reminder.user_id == user_id,
                Reminder.status == "pending",
                Reminder.is_fluid_habit.is_(False),
                Reminder.pending_delete_at.is_(None),  # Hide soft-deleted (undo window)
                Reminder.execution_time <= threshold_utc,
                or_(
                    Reminder.completed_for_execution_time.is_(None),
                    Reminder.completed_for_execution_time < Reminder.execution_time,
                ),
                *extra,
            )
            .order_by(*self._priority_order())
        )
        if limit is not None:
            stmt = stmt.limit(max(1, int(limit)))
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def get_active_for_ics(self, user_id: int) -> Sequence[Reminder]:
        """4.4: reminders exported into the user's read-only .ics feed —
        active (pending, not soft-deleted) one-off, recurring, and fixed-
        time habit tasks. Fluid habits are excluded: they have no
        meaningful fixed execution_time (same convention as
        get_user_reminders et al.)."""
        result = await self.session.execute(
            select(Reminder)
            .where(
                Reminder.user_id == user_id,
                Reminder.status == "pending",
                Reminder.is_fluid_habit.is_(False),
                Reminder.pending_delete_at.is_(None),
            )
            .order_by(Reminder.execution_time, Reminder.id)
        )
        return result.scalars().all()

    async def get_distinct_tags(self, user_id: int) -> Sequence[str]:
        """4.3: distinct tags across the user's active tasks, for the tag
        filter menu. Sorted alphabetically."""
        result = await self.session.execute(
            select(Reminder.tags).where(
                Reminder.user_id == user_id,
                Reminder.status == "pending",
                Reminder.is_fluid_habit.is_(False),
                Reminder.pending_delete_at.is_(None),
                Reminder.tags.is_not(None),
            )
        )
        tags: set[str] = set()
        for (csv,) in result.all():
            if csv:
                tags.update(t for t in csv.split(",") if t)
        return sorted(tags)

    async def get_reminders_by_tag(self, user_id: int, tag: str) -> Sequence[Reminder]:
        """4.3: active tasks carrying exactly *tag* (case-insensitive).

        LIKE narrows the SQL scan, but the exact membership check happens in
        Python against the comma-split list — otherwise tag="om" would also
        match a task tagged "дом" via a naive substring LIKE.
        """
        tag_l = tag.strip().lower()
        if not tag_l:
            return []
        needle = f"%{_escape_like(tag_l)}%"
        result = await self.session.execute(
            select(Reminder)
            .where(
                Reminder.user_id == user_id,
                Reminder.status == "pending",
                Reminder.is_fluid_habit.is_(False),
                Reminder.pending_delete_at.is_(None),
                Reminder.tags.ilike(needle, escape=_LIKE_ESCAPE_CHAR),
                or_(
                    Reminder.completed_for_execution_time.is_(None),
                    Reminder.completed_for_execution_time < Reminder.execution_time,
                ),
            )
            .order_by(*self._priority_order())
        )
        rows = result.scalars().all()
        return [r for r in rows if tag_l in (r.tags or "").split(",")]

    async def search_user_reminders(self, user_id: int, query: str) -> Sequence[Reminder]:
        """3.4: `/find <text>` — case-insensitive substring search over the
        user's pending, non-fluid tasks. Same active-list rules as
        get_user_reminders (hides soft-deleted and already-completed
        recurring cycles).

        Matching happens in Python with str.casefold(): SQLite's lower()/
        LIKE only fold ASCII, so "молоко" never matched "Молоко" in SQL. A
        user has at most MAX_ACTIVE_REMINDERS active rows, so filtering
        them in memory is cheap."""
        needle = query.strip().casefold()
        if not needle:
            return []
        result = await self.session.execute(
            select(Reminder)
            .where(
                Reminder.user_id == user_id,
                Reminder.status == "pending",
                Reminder.is_fluid_habit.is_(False),
                Reminder.pending_delete_at.is_(None),
                or_(
                    Reminder.completed_for_execution_time.is_(None),
                    Reminder.completed_for_execution_time < Reminder.execution_time,
                ),
            )
            .order_by(*self._priority_order())
        )
        return [r for r in result.scalars().all() if needle in (r.reminder_text or "").casefold()]

    async def get_user_reminders_today(self, user_id: int, user_tz_str: str) -> Sequence[Reminder]:
        """3.4 "today" filter — convenience alias, same query as the daily
        brief's pending-today list."""
        return await self.get_today_tasks_by_status(user_id, user_tz_str, "pending")

    async def get_user_reminders_this_week(self, user_id: int, user_tz_str: str) -> Sequence[Reminder]:
        """3.4 "this week" filter: pending tasks due within the next 7 local
        days (today through +6 days inclusive)."""
        # A-20: DST-safe day boundaries — see local_day_bounds_utc's docstring.
        start_utc, end_utc = local_day_bounds_utc(user_tz_str, days=7)

        result = await self.session.execute(
            select(Reminder)
            .where(
                Reminder.user_id == user_id,
                Reminder.status == "pending",
                Reminder.is_fluid_habit.is_(False),
                Reminder.pending_delete_at.is_(None),
                Reminder.execution_time >= start_utc,
                Reminder.execution_time < end_utc,
                or_(
                    Reminder.completed_for_execution_time.is_(None),
                    Reminder.completed_for_execution_time < Reminder.execution_time,
                ),
            )
            .order_by(*self._priority_order())
        )
        return result.scalars().all()

    async def get_user_reminders_recurring(self, user_id: int) -> Sequence[Reminder]:
        """3.4 "recurring" filter — active recurring tasks (habits included,
        since they're also Reminder rows with is_recurring=True)."""
        result = await self.session.execute(
            select(Reminder)
            .where(
                Reminder.user_id == user_id,
                Reminder.status == "pending",
                Reminder.is_fluid_habit.is_(False),
                Reminder.pending_delete_at.is_(None),
                Reminder.is_recurring.is_(True),
                or_(
                    Reminder.completed_for_execution_time.is_(None),
                    Reminder.completed_for_execution_time < Reminder.execution_time,
                ),
            )
            .order_by(*self._priority_order())
        )
        return result.scalars().all()

    async def get_habit_motivation_stats(
        self,
        user_id: int,
        user_tz_str: str,
        *,
        days: int = 7,
    ) -> dict[str, int]:
        """
        Lightweight motivation metrics for habits dashboard.
        """
        days = max(1, int(days))
        try:
            tz = resolve_timezone(user_tz_str)
        except Exception:
            tz = pytz.UTC

        now_local = datetime.now(tz)

        active_result = await self.session.execute(
            select(Reminder)
            .where(
                Reminder.user_id == user_id,
                Reminder.is_recurring.is_(True),
                or_(
                    Reminder.is_habit.is_(True),
                    Reminder.habit_active_due_at.is_not(None),
                    Reminder.habit_last_completed_due_at.is_not(None),
                    Reminder.habit_streak_current > 0,
                    Reminder.habit_streak_best > 0,
                ),
                Reminder.status == "pending",
                Reminder.pending_delete_at.is_(None),
            )
        )
        active_habits = active_result.scalars().all()

        # 2.5: weekly_done used to count DISTINCT REMINDERS with a
        # completed_at in the window — but completed_at is a single field
        # overwritten on every completion (see mark_done), so a habit
        # completed every day for a week counted as 1, and three different
        # habits completed once each counted as 3. habit_events is the
        # actual per-completion log this dashboard is trying to summarize;
        # count "done" events instead, same source habit_reports.py uses.
        today_local = now_local.date()
        start_local = today_local - timedelta(days=days - 1)
        from bot.database.dao.habit_event import HabitEventDAO

        events = await HabitEventDAO(self.session).get_events_in_range(
            user_id, start_local.isoformat(), today_local.isoformat()
        )
        weekly_done = sum(1 for e in events if e.outcome == "done")

        def _current_streak(h) -> int:
            if h.kind == ReminderKind.FLUID_HABIT:
                return max(0, int(h.fluid_streak_current or 0))
            return max(0, int(h.habit_streak_current or 0))

        def _best_streak(h) -> int:
            if h.kind == ReminderKind.FLUID_HABIT:
                return max(0, int(h.fluid_streak_best or 0))
            return max(0, int(h.habit_streak_best or 0))

        # 3.2: average EMA habit score across active habits, for the
        # dashboard motivational block — additive to the streak numbers
        # above, not a replacement.
        from bot.services.habit_reports import compute_habit_score

        habit_event_dao = HabitEventDAO(self.session)
        events_by_habit = await habit_event_dao.get_events_for_reminders([h.id for h in active_habits])
        scores = [
            compute_habit_score(habit_events) for habit_events in events_by_habit.values() if habit_events
        ]
        avg_score = round(sum(scores) / len(scores)) if scores else 0

        return {
            "active_count": len(active_habits),
            "weekly_done": weekly_done,
            "best_current_streak": max((_current_streak(h) for h in active_habits), default=0),
            "best_ever_streak": max((_best_streak(h) for h in active_habits), default=0),
            "avg_score": avg_score,
        }

    async def get_active_habits(self, user_id: int) -> Sequence[Reminder]:
        """4.6: all active habits (fixed-time and fluid) for the Mini App's
        habit-score view. `is_habit` is set True for both kinds at creation
        time (see create_reminder), so a single flag check covers them."""
        result = await self.session.execute(
            select(Reminder).where(
                Reminder.user_id == user_id,
                Reminder.status == "pending",
                Reminder.pending_delete_at.is_(None),
                Reminder.is_habit.is_(True),
            )
        )
        return result.scalars().all()

    async def get_active_fluid_habits(self, user_id: int) -> Sequence[Reminder]:
        """Return active fluid habits for a user."""
        result = await self.session.execute(
            select(Reminder).where(
                Reminder.user_id == user_id,
                Reminder.status == "pending",
                Reminder.is_fluid_habit.is_(True),
                Reminder.pending_delete_at.is_(None),  # Hide soft-deleted (undo window)
            )
        )
        return result.scalars().all()

    async def mark_fluid_habit_done_today(self, reminder_id: int, user_tz_str: str) -> bool:
        """
        Mark fluid habit as completed for user's current local day.

        Returns True when completion was newly recorded, False if already done today.
        """
        reminder = await self.get_by_id(reminder_id)
        if reminder is None:
            return False
        return await self._mark_loaded_fluid_habit_done_today(reminder, user_tz_str) is not None

    async def mark_owned_fluid_habit_done_today(self, reminder: Reminder, user_tz_str: str) -> Optional[str]:
        """Complete a reminder loaded by get_owned, returning the local completion date."""
        return await self._mark_loaded_fluid_habit_done_today(reminder, user_tz_str, check_owner=True)

    async def _mark_loaded_fluid_habit_done_today(
        self, reminder: Reminder, user_tz_str: str, *, check_owner: bool = False,
    ) -> Optional[str]:
        if not reminder.is_fluid_habit:
            return None

        try:
            tz = resolve_timezone(user_tz_str)
        except Exception:
            tz = pytz.UTC

        today_local = datetime.now(tz).date()
        today_str = today_local.isoformat()
        prev_str = reminder.fluid_last_completed_date
        if prev_str == today_str:
            return None

        new_streak = 1
        if prev_str:
            try:
                prev_date = datetime.strptime(prev_str, "%Y-%m-%d").date()
            except ValueError:
                prev_date = None
            if prev_date is not None and prev_date == (today_local - timedelta(days=1)):
                new_streak = max(0, int(reminder.fluid_streak_current or 0)) + 1

        values = {
            "fluid_streak_current": new_streak,
            "fluid_streak_best": max(new_streak, max(0, int(reminder.fluid_streak_best or 0))),
            "fluid_last_completed_date": today_str,
            "completed_at": datetime.now(pytz.UTC).replace(tzinfo=None),
            "snooze_count": 0,
            "snoozed_until": None,
        }
        if check_owner:
            # Recheck ownership at write time and avoid overwriting a concurrent completion.
            result = await self.session.execute(
                update(Reminder)
                .where(
                    Reminder.id == reminder.id,
                    Reminder.user_id == reminder.user_id,
                    Reminder.pending_delete_at.is_(None),
                    Reminder.is_fluid_habit.is_(True),
                    Reminder.fluid_last_completed_date == prev_str,
                )
                .values(**values)
                .execution_options(synchronize_session="fetch")
            )
            if result.rowcount != 1:
                return None
        else:
            for field, value in values.items():
                setattr(reminder, field, value)
            await self.session.flush()
        return today_str

    async def reset_stale_fluid_streak_if_needed(self, reminder_id: int, user_tz_str: str) -> None:
        """Reset current fluid streak when user has already missed more than one day."""
        reminder = await self.get_by_id(reminder_id)
        if not reminder or not reminder.is_fluid_habit:
            return

        last = reminder.fluid_last_completed_date
        if not last:
            return

        try:
            tz = resolve_timezone(user_tz_str)
        except Exception:
            tz = pytz.UTC

        today_local = datetime.now(tz).date()
        try:
            last_date = datetime.strptime(last, "%Y-%m-%d").date()
        except ValueError:
            return

        if (today_local - last_date).days > 1 and int(reminder.fluid_streak_current or 0) != 0:
            reminder.fluid_streak_current = 0
            await self.session.flush()
