"""Closing and reopening one cycle of a "repeat after completion" reminder.

Unlike a calendar series, such a reminder does not move when it fires: its
execution_time stays on the fired occurrence, with no scheduler job, until the
user says what became of it. So EVERY way of answering — Done, Not done, Not
today, from a notification, a list, the evening summary or the recovery digest
— has to close the cycle here. A path that only hides the occurrence leaves
the reminder dead: nothing else would ever schedule it again.

The database part and the scheduler part are separate on purpose: callers
commit in between, so a failed commit leaves the jobs as they were.
"""

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from bot.database.models import is_completion_based, is_habit_like
from bot.services.scheduler import drop_focus_timer, sync_pre_reminder
from bot.utils.time_ext import next_occurrence_after_completion_utc, resolve_timezone, to_utc_aware, to_utc_naive

__all__ = [
    "apply_cycle_jobs", "close_cycle", "current_cycle_ts", "cycle_was_done", "is_completion_based",
    "remaining_count", "reopen_cycle", "schedule_reopened", "with_count",
]

logger = logging.getLogger(__name__)

_COUNT_RE = re.compile(r"(?<![A-Z])COUNT=(\d+)", re.IGNORECASE)
_DATETIME_FIELDS = (
    "execution_time",
    "rrule_dtstart",
    "completed_at",
    "completed_for_execution_time",
    "last_fired_at",
    "pre_reminded_for_time",
    "habit_active_due_at",
)
_PLAIN_FIELDS = ("status", "rrule_string", "last_completion_note", "nagging_sent_count", "snooze_count")
# Undo of an overdue task: how soon it rings again.
_REOPENED_PING_DELAY = timedelta(minutes=15)


def _now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def current_cycle_ts(reminder: Any) -> int:
    """The label of the cycle execution_time stands on, as buttons carry it."""
    return int(to_utc_aware(reminder.execution_time).timestamp())


def remaining_count(rrule_string: str) -> Optional[int]:
    match = _COUNT_RE.search(rrule_string or "")
    return int(match.group(1)) if match else None


def with_count(rrule_string: str, count: int) -> str:
    return _COUNT_RE.sub(f"COUNT={count}", rrule_string)


def _same_clock(clock_of: datetime, day_of: datetime, user_tz: str) -> datetime:
    """*day_of*'s local date at *clock_of*'s local time, as naive UTC."""
    tz = resolve_timezone(user_tz)
    day, clock = (to_utc_aware(moment).astimezone(tz) for moment in (day_of, clock_of))
    return to_utc_naive(tz.localize(datetime(day.year, day.month, day.day, clock.hour, clock.minute)))


async def close_cycle(
    reminder_dao: Any, reminder: Any, user_tz: str, *, done: bool, now_utc_naive: Optional[datetime] = None
) -> Optional[datetime]:
    """Close the current cycle and move *reminder* to its next one, counted
    from now. Returns the new execution_time, or None when the series is over
    (the reminder is then completed). *done* is False for "not done" / "not
    today": the schedule moves on, but no completion is recorded.

    Only the database row changes; commit, then call apply_cycle_jobs.
    """
    now = now_utc_naive or _now_naive()
    closed = reminder.execution_time
    # A reminder of this mode does not move when it fires, and closing a cycle
    # clears last_fired_at. Fired and yet due in the future means the mode was
    # switched on after a calendar firing: the answer is for that occurrence,
    # and the one it stands on now has not been lived through yet.
    answers_fired = closed > now and reminder.last_fired_at is not None
    base = _same_clock(closed, reminder.last_fired_at, user_tz) if answers_fired else closed
    before: dict[str, Any] = {name: getattr(reminder, name) for name in _PLAIN_FIELDS}
    for name in _DATETIME_FIELDS:
        value = getattr(reminder, name)
        before[name] = value.isoformat() if value is not None else None

    rule = reminder.rrule_string
    count = remaining_count(rule)
    next_run = None
    if count is None or count > 1 or answers_fired:
        try:
            next_run = next_occurrence_after_completion_utc(rule, base, user_tz, now)
        except (ValueError, TypeError) as e:
            logger.error("Invalid rrule on reminder %s, ending its series: %s", reminder.id, e)
    if count is not None and count > 1 and not answers_fired:  # the switch already took it off
        rule = with_count(rule, count - 1)

    if is_habit_like(reminder):
        reminder.habit_active_due_at = base
    if done:
        reminder.completed_at = now
        reminder.last_completion_note = None
    if next_run is None:
        reminder.status = "completed"
        reminder.completed_for_execution_time = closed
    else:
        reminder.status = "pending"
        reminder.rrule_string = rule
        reminder.execution_time = next_run
        reminder.rrule_dtstart = next_run
        reminder.completed_for_execution_time = None
        reminder.last_fired_at = None
        reminder.pre_reminded_for_time = None
    reminder.snoozed_until = None
    reminder.snooze_count = 0
    reminder.nagging_sent_count = 0
    reminder.last_nag_chat_id = None
    reminder.last_nag_message_id = None

    if done:
        await reminder_dao.save_closed_cycle(
            reminder,
            {
                "cycle": int(to_utc_aware(closed).timestamp()),
                "after": reminder.execution_time.isoformat(),
                "after_rule": reminder.rrule_string,
                "before": before,
            },
        )
    await reminder_dao.session.flush()
    return next_run


async def reopen_cycle(reminder_dao: Any, reminder: Any, cycle_due_ts: Optional[int] = None) -> bool:
    """Undo the last close_cycle(done=True): the schedule goes back to what it
    was. False when there is nothing to restore — another cycle was closed
    since, or the user has changed the time or the rule after completing."""
    saved = await reminder_dao.get_closed_cycle(reminder)
    if (
        saved is None
        or cycle_due_ts not in (None, saved["cycle"])
        or saved["after"] != reminder.execution_time.isoformat()
        or saved["after_rule"] != reminder.rrule_string
    ):
        return False
    for name, value in saved["before"].items():
        if name in _DATETIME_FIELDS and value is not None:
            value = datetime.fromisoformat(value)
        setattr(reminder, name, value)
    reminder.last_nag_chat_id = None
    reminder.last_nag_message_id = None
    await reminder_dao.drop_closed_cycle(reminder)
    await reminder_dao.session.flush()
    return True


async def cycle_was_done(reminder_dao: Any, reminder: Any, cycle_due_ts: int) -> bool:
    saved = await reminder_dao.get_closed_cycle(reminder)
    return saved is not None and saved["cycle"] == cycle_due_ts


def apply_cycle_jobs(scheduler_service: Any, reminder: Any) -> None:
    """Bring the scheduler in line with a cycle just closed and committed."""
    drop_focus_timer(scheduler_service, reminder)
    scheduler_service.remove_nagging_job(reminder.id)
    if hasattr(scheduler_service, "remove_snooze_job"):
        scheduler_service.remove_snooze_job(reminder.id)
    if reminder.status == "completed":
        scheduler_service.remove_reminder_job(reminder.id)
        return
    try:
        scheduler_service.schedule_reminder(
            reminder.id, to_utc_aware(reminder.execution_time), is_nagging=bool(reminder.is_nagging)
        )
        sync_pre_reminder(scheduler_service, reminder)
    except Exception as e:
        # The row is already committed: the hourly reconcile recreates the job.
        logger.error("Failed to schedule next cycle of reminder %s: %s", reminder.id, e, exc_info=True)


def schedule_reopened(scheduler_service: Any, reminder: Any) -> None:
    """Jobs for a cycle put back by reopen_cycle. An overdue one keeps its due
    time but rings again shortly, like any other task made active again."""
    due = to_utc_aware(reminder.execution_time)
    now = datetime.now(timezone.utc)
    scheduler_service.schedule_reminder(
        reminder.id, due if due > now else now + _REOPENED_PING_DELAY, is_nagging=bool(reminder.is_nagging)
    )
    sync_pre_reminder(scheduler_service, reminder)
