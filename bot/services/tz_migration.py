"""Habit timezone migration — offered when a user changes their timezone in
Settings, so existing fixed-time habits keep firing at the same wall-clock
time of day instead of silently drifting.

`execution_time` is stored as naive UTC. Changing `user.timezone` alone
doesn't touch it: a habit anchored at "09:00" under the old zone keeps that
same UTC instant, which reads as a different local time under the new zone
(see `bot/utils/time_ext.next_occurrence_utc`, which re-derives the rrule's
local anchor from `execution_time` using whatever timezone is current at the
time it's called). Migrating means re-localizing the *old* wall-clock time
under the *new* zone, so "09:00" stays "09:00".
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional, Sequence

import pytz

from bot.database.dao.reminder import ReminderDAO
from bot.database.models import Reminder, is_completion_based
from bot.services.scheduler import SchedulerService, sync_pre_reminder
from bot.utils.time_ext import next_occurrence_utc, to_utc_aware, to_utc_naive
from bot.utils.timezone import resolve_timezone


@dataclass(frozen=True)
class HabitTzMigrationItem:
    reminder_id: int
    text: str
    old_local_hhmm: str  # wall-clock time under the OLD zone (= new time if migrated)
    drift_local_hhmm: str  # what that same instant reads as under the NEW zone if left alone
    new_execution_time_utc: datetime  # naive UTC — migrated execution_time
    delta: timedelta  # new_execution_time_utc - old execution_time
    # Migrated Reminder.rrule_dtstart (naive UTC), re-localized the same way
    # as execution_time; None when the habit has no series anchor. Without
    # this, next_occurrence_utc kept deriving the series' time-of-day from
    # the OLD anchor and undid the migration on the very next fire.
    new_rrule_dtstart_utc: Optional[datetime] = None


def _safe_tz(tz_str: str) -> pytz.BaseTzInfo:
    try:
        return resolve_timezone(tz_str)
    except Exception:
        return pytz.UTC


def _local_hhmm(dt_utc_naive: datetime, tz: pytz.BaseTzInfo) -> str:
    return to_utc_aware(dt_utc_naive).astimezone(tz).strftime("%H:%M")


def migratable_habits(habits: Sequence[Reminder], old_tz_str: str) -> list[Reminder]:
    """Filter `get_active_habits()` rows down to ones with a meaningful,
    user-facing scheduled time.

    Fixed-time habits always qualify. Fluid habits only qualify when they
    have a live plan for "today" (under the OLD zone) — otherwise
    `execution_time` is just the 5-years-out placeholder set at creation
    and there's nothing meaningful to migrate.
    """
    old_tz = _safe_tz(old_tz_str)
    today_str = datetime.now(old_tz).date().isoformat()
    out = []
    for habit in habits:
        if habit.is_fluid_habit:
            if habit.fluid_planned_date == today_str and habit.fluid_planned_time:
                out.append(habit)
        else:
            out.append(habit)
    return out


def build_migration_plan(
    habits: Sequence[Reminder], old_tz_str: str, new_tz_str: str
) -> list[HabitTzMigrationItem]:
    """Compute, for each habit, the execution_time that keeps its
    wall-clock time-of-day stable across the zone change, plus what would
    happen if the user leaves it unmigrated."""
    old_tz = _safe_tz(old_tz_str)
    new_tz = _safe_tz(new_tz_str)
    items: list[HabitTzMigrationItem] = []
    for habit in habits:
        old_local_naive = to_utc_aware(habit.execution_time).astimezone(old_tz).replace(tzinfo=None)
        new_execution_time_utc = to_utc_naive(new_tz.localize(old_local_naive))
        # Re-localize the anchor itself (its own date's offsets), not
        # anchor + delta: delta is computed at execution_time's date, and a
        # DST boundary between the anchor's date and today would leave the
        # anchor an hour off.
        anchor = getattr(habit, "rrule_dtstart", None)
        new_rrule_dtstart_utc = None
        if anchor is not None:
            anchor_local_naive = to_utc_aware(anchor).astimezone(old_tz).replace(tzinfo=None)
            new_rrule_dtstart_utc = to_utc_naive(new_tz.localize(anchor_local_naive))
        items.append(
            HabitTzMigrationItem(
                reminder_id=habit.id,
                text=habit.reminder_text,
                old_local_hhmm=old_local_naive.strftime("%H:%M"),
                drift_local_hhmm=_local_hhmm(habit.execution_time, new_tz),
                new_execution_time_utc=new_execution_time_utc,
                delta=new_execution_time_utc - habit.execution_time,
                new_rrule_dtstart_utc=new_rrule_dtstart_utc,
            )
        )
    return items


async def apply_migration(
    items: Sequence[HabitTzMigrationItem],
    selected_ids: set[int],
    reminder_dao: ReminderDAO,
    scheduler_service: SchedulerService,
    new_tz_str: str,
) -> tuple[list[HabitTzMigrationItem], list[HabitTzMigrationItem]]:
    """Apply the chosen subset of a migration plan.

    Returns (migrated, kept_as_is) — both lists are subsets of *items*, in
    the same order, so a caller can render a summary from either.

    1.4: *new_execution_time_utc* re-localizes the OLD wall-clock time
    under the NEW zone — for an eastward move that can land in the past
    (e.g. 2h left until a habit fires, then the user switches to a zone
    3h further east). `job_defaults={"misfire_grace_time": 3600}` means
    APScheduler wouldn't drop that job, it would run it immediately, so
    the user gets an unexpected notification right after changing their
    timezone and the habit's cycle tracking jumps a day early. For a
    recurring fixed-time habit, advance to the next real occurrence
    instead (same "roll forward, don't fire now" rule schedule_reminder's
    other callers already follow); a fluid habit or non-recurring row has
    nothing meaningful to advance to, so it's left unmigrated instead.
    """
    now_utc_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    migrated: list[HabitTzMigrationItem] = []
    kept: list[HabitTzMigrationItem] = []
    for item in items:
        if item.reminder_id not in selected_ids:
            kept.append(item)
            continue

        reminder: Optional[Reminder] = await reminder_dao.get_by_id(item.reminder_id)
        if reminder is None or reminder.pending_delete_at is not None:
            # Deleted/soft-deleted mid-flow — nothing to migrate any more.
            continue

        scheduled_execution_time_utc = item.new_execution_time_utc
        # A "repeat after completion" habit that has already come due waits
        # for an answer: only its wall-clock time changes. It must neither
        # skip to the next occurrence nor ring for this one again.
        awaiting_answer = is_completion_based(reminder) and reminder.execution_time <= now_utc_naive
        if awaiting_answer:
            while scheduled_execution_time_utc > now_utc_naive:
                scheduled_execution_time_utc -= timedelta(days=1)
        elif scheduled_execution_time_utc <= now_utc_naive:
            if getattr(reminder, "is_recurring", False) and getattr(reminder, "rrule_string", None):
                try:
                    advanced = next_occurrence_utc(
                        reminder.rrule_string,
                        item.new_rrule_dtstart_utc or item.new_execution_time_utc,
                        new_tz_str,
                        now_utc_naive,
                    )
                except (ValueError, TypeError):
                    advanced = None
                if advanced is None:
                    kept.append(item)
                    continue
                scheduled_execution_time_utc = advanced
            else:
                # Fluid or non-recurring — no next occurrence to advance
                # to; migrating it would either fire immediately or need
                # inventing a time nothing asked for. Leave it as-is.
                kept.append(item)
                continue

        prev_execution_time = reminder.execution_time
        prev_completed_for = reminder.completed_for_execution_time
        prev_active_due_at = reminder.habit_active_due_at
        prev_rrule_dtstart = getattr(reminder, "rrule_dtstart", None)
        # The real shift execution_time is about to undergo — item.delta
        # alone (the tz-reinterpretation amount) undercounts it when we
        # also advanced past a now-in-the-past occurrence above; using the
        # actual shift keeps completed_for_execution_time/
        # habit_active_due_at consistent with the new execution_time either way.
        effective_delta = scheduled_execution_time_utc - prev_execution_time

        reminder.execution_time = scheduled_execution_time_utc
        if item.new_rrule_dtstart_utc is not None:
            reminder.rrule_dtstart = item.new_rrule_dtstart_utc
        if reminder.completed_for_execution_time is not None:
            reminder.completed_for_execution_time += effective_delta
        if reminder.habit_active_due_at is not None:
            reminder.habit_active_due_at += effective_delta
        if awaiting_answer:
            if reminder.last_fired_at is not None and reminder.last_fired_at >= prev_execution_time:
                reminder.last_fired_at = max(reminder.last_fired_at, scheduled_execution_time_utc)
            migrated.append(item)
            continue

        try:
            scheduler_service.schedule_reminder(
                reminder.id,
                to_utc_aware(scheduled_execution_time_utc),
                is_nagging=reminder.is_nagging,
            )
            sync_pre_reminder(scheduler_service, reminder)
        except Exception:
            # Scheduler rejected the change — leave this row exactly as it
            # was rather than a half-migrated state, and don't touch the
            # rest of the batch (a shared session rollback here would wipe
            # out items already migrated earlier in this same loop).
            reminder.execution_time = prev_execution_time
            reminder.completed_for_execution_time = prev_completed_for
            reminder.habit_active_due_at = prev_active_due_at
            reminder.rrule_dtstart = prev_rrule_dtstart
            kept.append(item)
            continue

        migrated.append(item)

    return migrated, kept
