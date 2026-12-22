"""Time utilities for UTC normalization and display formatting."""

import re
from datetime import date, datetime, timedelta, timezone
from datetime import time as dt_time
from typing import Optional

import pytz
from dateutil.relativedelta import relativedelta
from dateutil.rrule import rrulestr

from bot.utils.timezone import resolve_timezone


def parse_hhmm(raw: str, fallback: str) -> dt_time:
    """Parse an "HH:MM" string, falling back to *fallback* (also "HH:MM") on any error."""
    value = (raw or fallback).strip()
    try:
        hh, mm = value.split(":", 1)
        h = int(hh)
        m = int(mm)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return dt_time(hour=h, minute=m)
    except Exception:
        pass
    fh, fm = fallback.split(":")
    return dt_time(hour=int(fh), minute=int(fm))


def _time_in_window(current: dt_time, start: dt_time, end: dt_time) -> bool:
    if start == end:
        return True
    if start < end:
        return start <= current < end
    return current >= start or current < end


def is_quiet_hours(user, now_local: datetime, *, is_habit: bool = False) -> bool:
    """Whether *now_local* (timezone-aware, already in the user's local zone)
    falls within the user's configured quiet hours window.

    3.5: two extensions on top of the single all-week start-end window:
      - a separate weekend window (Sat/Sun), used instead of the weekday one
        when quiet_hours_weekend_enabled is set;
      - quiet_hours_habits_exempt: habits can wake the user even during
        quiet hours while regular tasks stay silenced — set is_habit=True
        for a habit-like reminder to honor that.
    """
    if not bool(getattr(user, "quiet_hours_enabled", False)):
        return False
    if is_habit and bool(getattr(user, "quiet_hours_habits_exempt", False)):
        return False

    is_weekend = now_local.weekday() >= 5  # Sat=5, Sun=6
    if is_weekend and bool(getattr(user, "quiet_hours_weekend_enabled", False)):
        start = parse_hhmm(getattr(user, "quiet_hours_weekend_start", "23:00"), "23:00")
        end = parse_hhmm(getattr(user, "quiet_hours_weekend_end", "07:00"), "07:00")
    else:
        start = parse_hhmm(getattr(user, "quiet_hours_start", "23:00"), "23:00")
        end = parse_hhmm(getattr(user, "quiet_hours_end", "07:00"), "07:00")

    return _time_in_window(now_local.time(), start, end)


def _safe_tz(tz_str: str) -> pytz.BaseTzInfo:
    try:
        return resolve_timezone(tz_str)
    except Exception:
        return pytz.UTC


def local_time_today_or_tomorrow(
    tz_str: str,
    hour: int,
    minute: int = 0,
    *,
    now_utc: Optional[datetime] = None,
) -> datetime:
    """The nearest local HH:MM — today if it's still ahead, tomorrow
    otherwise — returned as timezone-aware UTC (1.3).

    DST-safe by construction: the arithmetic (setting hour/minute, rolling
    to the next day) happens on a NAIVE local datetime, then the result is
    localized exactly once at the end. Doing this on an already-localized
    (pytz aware) datetime instead — `datetime.now(tz).replace(hour=...)`
    followed by `+ timedelta(days=1)` — reuses the UTC offset baked into
    `now`'s tzinfo even when the target instant falls on the other side of
    a DST transition, silently landing an hour off. Same pitfall
    `SchedulerService._next_quiet_end_utc` and `next_occurrence_utc` above
    already avoid the same way.
    """
    tz = _safe_tz(tz_str)
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    now_local_naive = to_utc_aware(now_utc).astimezone(tz).replace(tzinfo=None)
    candidate_naive = now_local_naive.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate_naive <= now_local_naive:
        candidate_naive += timedelta(days=1)
    return tz.localize(candidate_naive).astimezone(timezone.utc)


def local_time_today_strict(
    tz_str: str,
    hour: int,
    minute: int = 0,
    *,
    now_utc: Optional[datetime] = None,
) -> Optional[datetime]:
    """Same DST-safe construction as `local_time_today_or_tomorrow`, but
    returns None instead of rolling to tomorrow when HH:MM has already
    passed today — for flows where "already passed" is a user input error
    to reject (e.g. a fluid habit's manual pick-time-for-today prompt),
    not a reason to silently reschedule for a different day.
    """
    tz = _safe_tz(tz_str)
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    now_local_naive = to_utc_aware(now_utc).astimezone(tz).replace(tzinfo=None)
    candidate_naive = now_local_naive.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate_naive <= now_local_naive:
        return None
    return tz.localize(candidate_naive).astimezone(timezone.utc)


def local_time_tomorrow(
    tz_str: str,
    hour: int,
    minute: int = 0,
    *,
    now_utc: Optional[datetime] = None,
) -> datetime:
    """Tomorrow's local HH:MM — unconditionally, unlike
    `local_time_today_or_tomorrow` — returned as aware UTC (1.3). For a
    "tomorrow morning" style button where "tomorrow" is the whole point,
    not just what happens if today's slot already passed. Same DST-safe
    construction as the two helpers above.
    """
    tz = _safe_tz(tz_str)
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    now_local_naive = to_utc_aware(now_utc).astimezone(tz).replace(tzinfo=None)
    candidate_naive = (now_local_naive + timedelta(days=1)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    return tz.localize(candidate_naive).astimezone(timezone.utc)


def local_time_on_date(tz_str: str, local_date: date, hour: int, minute: int = 0) -> datetime:
    """Aware UTC datetime for HH:MM on a specific local calendar *date* —
    like `local_time_tomorrow` but for an arbitrary date instead of always
    "tomorrow". Used when a day has already been recognized (e.g. the
    parser found "понедельник" with no clock time) and the quick time
    buttons must land on THAT day, not today/tomorrow. Same DST-safe
    construction: naive arithmetic, localized exactly once.
    """
    tz = _safe_tz(tz_str)
    naive = datetime(local_date.year, local_date.month, local_date.day, hour, minute)
    return tz.localize(naive).astimezone(timezone.utc)


def local_day_bounds_utc(
    tz_str: str,
    *,
    days: int = 1,
    now_utc: Optional[datetime] = None,
) -> tuple[datetime, datetime]:
    """A-20: the [start, end) local-calendar-day window covering *days*
    whole local days starting at today's local midnight, as (start, end)
    naive UTC — DST-safe by the same construction as the three helpers
    above: build the naive local midnight, add whole days on that NAIVE
    value, then localize each of the two boundaries separately.

    ReminderDAO.get_today_tasks_by_status/get_user_reminders_this_week
    used to instead do `now_local.replace(hour=0, ...) + timedelta(days=N)`
    on an already-localized (pytz-aware) datetime — `replace()` keeps
    `now_local`'s ORIGINAL tzinfo (a fixed UTC-offset snapshot pytz bakes
    in at localization time) instead of resolving the correct offset for
    the boundary's own date, and a `+= timedelta` that crosses a DST
    transition then carries that stale offset. On the day of a DST
    transition, that shifts the whole window an hour off — a task due in
    the shifted hour drops out of "today" (or "this week") entirely, or a
    task from the adjacent day wrongly appears in it.
    """
    tz = _safe_tz(tz_str)
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    now_local_naive = to_utc_aware(now_utc).astimezone(tz).replace(tzinfo=None)
    start_local_naive = now_local_naive.replace(hour=0, minute=0, second=0, microsecond=0)
    end_local_naive = start_local_naive + timedelta(days=days)
    start_utc = tz.localize(start_local_naive).astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = tz.localize(end_local_naive).astimezone(timezone.utc).replace(tzinfo=None)
    return start_utc, end_utc


def local_days_ago_utc(
    tz_str: str,
    days: int,
    *,
    now_utc: Optional[datetime] = None,
) -> tuple[datetime, datetime]:
    """A-20: (start, end) naive UTC for "exactly *days* local calendar days
    ago, through now" — same DST-safe construction as local_day_bounds_utc,
    but a rolling point-in-time window (e.g. "last 7 days") rather than a
    calendar-day-aligned one. ReminderDAO.get_recent_completed_tasks used
    `now_local - timedelta(days=days)` directly on an already-localized
    datetime, which keeps `now_local`'s original (possibly now-stale)
    UTC offset baked in across a DST transition inside that window — the
    same class of off-by-an-hour bug local_day_bounds_utc's docstring
    describes, here shifting the window's start boundary instead of a
    whole calendar day.
    """
    tz = _safe_tz(tz_str)
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    now_local_naive = to_utc_aware(now_utc).astimezone(tz).replace(tzinfo=None)
    start_local_naive = now_local_naive - timedelta(days=days)
    start_utc = tz.localize(start_local_naive).astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = to_utc_aware(now_utc).replace(tzinfo=None)
    return start_utc, end_utc


def next_occurrence_utc(
    rrule_string: str,
    dtstart_utc_naive: datetime,
    user_tz_str: str,
    after_utc_naive: datetime,
) -> Optional[datetime]:
    """Compute the next rrule occurrence after *after_utc_naive*, in the user's
    local timezone, and return it as naive UTC.

    execution_time is stored in UTC, but a daily/weekly rrule anchored to a
    UTC dtstart drifts by an hour across DST transitions (the wall-clock time
    a user sees shifts even though the recurrence rule didn't change). Doing
    the rrule math in local time keeps the local wall-clock time stable.
    """
    rule, user_tz = _local_rule(rrule_string, dtstart_utc_naive, user_tz_str)
    after_utc = to_utc_naive(after_utc_naive)
    after_local = _to_local_naive(after_utc, user_tz)
    # During the first pass through a repeated hour, a rule's usual
    # localization can put earlier wall-clock times after the cutoff in UTC.
    overlap = to_utc_naive(user_tz.localize(after_local)) - after_utc
    search_from = after_local - max(overlap, timedelta(0))
    for occurrence in rule.xafter(search_from):
        occurrence_utc = to_utc_naive(user_tz.localize(occurrence))
        if occurrence_utc > after_utc:
            return occurrence_utc
    return None


def _local_rule(rrule_string: str, dtstart_utc_naive: datetime, user_tz_str: str):
    user_tz = _safe_tz(user_tz_str)
    dtstart_local_naive = to_utc_aware(dtstart_utc_naive).astimezone(user_tz).replace(tzinfo=None)
    return rrulestr(rrule_string, dtstart=dtstart_local_naive), user_tz


def _to_local_naive(dt_utc_naive: datetime, user_tz) -> datetime:
    return to_utc_aware(dt_utc_naive).astimezone(user_tz).replace(tzinfo=None)


def previous_occurrence_utc(
    rrule_string: str,
    dtstart_utc_naive: datetime,
    user_tz_str: str,
    before_utc_naive: datetime,
) -> Optional[datetime]:
    """Mirror of next_occurrence_utc: the last occurrence strictly before
    *before_utc_naive* (local-time rrule math, returned as naive UTC), or
    None if the series hasn't started yet."""
    rule, user_tz = _local_rule(rrule_string, dtstart_utc_naive, user_tz_str)
    prev_local_naive = rule.before(_to_local_naive(before_utc_naive, user_tz))
    if prev_local_naive is None:
        return None
    return to_utc_naive(user_tz.localize(prev_local_naive))


def occurrences_before(rrule_string: str, dtstart_utc_naive: datetime, user_tz_str: str, before_utc_naive: datetime) -> int:
    """How many occurrences of the rule precede *before_utc_naive* (wall-clock
    comparison in the user's timezone, like next_occurrence_utc)."""
    user_tz = resolve_timezone(user_tz_str)
    start = to_utc_aware(dtstart_utc_naive).astimezone(user_tz).replace(tzinfo=None, microsecond=0)
    before = to_utc_aware(before_utc_naive).astimezone(user_tz).replace(tzinfo=None, microsecond=0)
    try:
        return len(rrulestr(rrule_string, dtstart=start).between(start - timedelta(seconds=1), before))
    except (ValueError, TypeError):
        return 0


def next_occurrence_after_completion_utc(
    rrule_string: str,
    base_execution_time_utc_naive: datetime,
    user_tz_str: str,
    completed_at_utc_naive: datetime,
) -> Optional[datetime]:
    """Compute the next occurrence relative to *completed_at_utc_naive* while
    preserving the reminder's local wall-clock time (DST-safe).

    Used when ``Reminder.repeat_after_completion`` is enabled: a task due on
    May 1 at 09:00 with FREQ=DAILY;INTERVAL=14 that is actually finished on
    May 5 schedules its next fire for May 19 at 09:00 local time.

    The result is always later than the occurrence being closed, so finishing
    a task ahead of time never brings the same occurrence back. COUNT= is
    ignored: with an anchor that moves on every completion it would never run
    out, so the caller counts cycles itself.
    """
    rrule_string = ";".join(
        part for part in rrule_string.split(";") if not part.strip().upper().startswith("COUNT=")
    )
    user_tz = _safe_tz(user_tz_str)
    base_local = _to_local_naive(base_execution_time_utc_naive, user_tz)
    completed_local = _to_local_naive(completed_at_utc_naive, user_tz)
    anchor_local = completed_local.replace(
        hour=base_local.hour,
        minute=base_local.minute,
        second=0,
        microsecond=0,
    )
    anchor_utc_naive = to_utc_naive(user_tz.localize(anchor_local))
    after_utc = max(anchor_utc_naive, completed_at_utc_naive, base_execution_time_utc_naive)
    parts = {k.strip().upper(): v.strip() for k, _, v in (p.partition("=") for p in rrule_string.split(";"))}
    months = {"MONTHLY": 1, "YEARLY": 12}.get(parts.get("FREQ", "").upper())
    if months is None or any(key.startswith("BY") for key in parts):
        return next_occurrence_utc(rrule_string, anchor_utc_naive, user_tz_str, after_utc)

    # A plain "N months/years later". RRULE skips months without the anchor's
    # day (Jan 31 + 1 month would be Mar 31); here the day is clipped to the
    # end of the month instead.
    step = months * max(1, int(parts.get("INTERVAL", "1") or 1))
    for n in range(1, 1000):
        candidate = anchor_local + relativedelta(months=step * n)
        candidate_utc = to_utc_naive(user_tz.localize(candidate))
        if candidate_utc > after_utc:
            # Empty when the candidate is past the rule's UNTIL.
            return candidate_utc if next(iter(rrulestr(rrule_string, dtstart=candidate)), None) else None
    return None


def occurrences_between_utc(
    rrule_string: str,
    dtstart_utc_naive: datetime,
    user_tz_str: str,
    start_utc_naive: datetime,
    end_utc_naive: datetime,
) -> list[datetime]:
    """Every occurrence in [start, end] (inclusive), as naive UTC."""
    rule, user_tz = _local_rule(rrule_string, dtstart_utc_naive, user_tz_str)
    found = rule.between(
        _to_local_naive(start_utc_naive, user_tz), _to_local_naive(end_utc_naive, user_tz), inc=True
    )
    return [to_utc_naive(user_tz.localize(dt)) for dt in found]


MIN_HABIT_GRACE = timedelta(hours=24)


def habit_cycle_grace(
    rrule_string: Optional[str],
    dtstart_utc_naive: Optional[datetime],
    user_tz_str: str,
    due_utc_naive: datetime,
) -> timedelta:
    """How long after *due* a habit cycle can still be completed (and counts
    toward the streak) before it becomes a miss: until the rule's NEXT
    occurrence, but never less than 24h. For FREQ=DAILY that is exactly the
    old fixed 24h; for a Mon–Fri habit Friday's cycle stays open until
    Monday, for a weekly one a whole week (B-08, 2026-11-04 audit)."""
    if not rrule_string or dtstart_utc_naive is None:
        return MIN_HABIT_GRACE
    try:
        nxt = next_occurrence_utc(rrule_string, dtstart_utc_naive, user_tz_str, due_utc_naive)
    except (ValueError, TypeError):
        return MIN_HABIT_GRACE
    if nxt is None:
        return MIN_HABIT_GRACE
    return max(MIN_HABIT_GRACE, nxt - due_utc_naive)


def to_utc_aware(dt: datetime) -> datetime:
    """Return *dt* as a timezone-aware UTC datetime.

    Naive datetimes are treated as UTC.
    """
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_utc_naive(dt: datetime) -> datetime:
    """Return *dt* normalized to UTC and stripped to naive form for DB storage."""
    return to_utc_aware(dt).replace(tzinfo=None)


def format_time(
    dt: datetime,
    tz_str: str,
    show_utc_offset: bool = False,
    fmt: str = "%H:%M",
) -> str:
    """Format *dt* in the user's timezone, optionally appending the UTC offset.

    Naive datetimes are treated as UTC. Invalid timezone strings fall back to UTC.

    Examples::

        format_time(utc_dt, "Europe/Moscow")               → '17:30'
        format_time(utc_dt, "Europe/Moscow", True)         → '17:30 (UTC+03:00)'
        format_time(utc_dt, "Europe/Moscow", fmt="%d.%m")  → '27.03'
    """
    try:
        user_tz = resolve_timezone(tz_str)
    except pytz.UnknownTimeZoneError:
        user_tz = pytz.UTC

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    dt_local = dt.astimezone(user_tz)
    base_str = dt_local.strftime(fmt)

    if not show_utc_offset:
        return base_str

    offset_seconds = dt_local.utcoffset().total_seconds()
    sign = "-" if offset_seconds < 0 else "+"
    hours, mins = divmod(int(abs(offset_seconds)), 3600)
    return f"{base_str} (UTC{sign}{hours:02d}:{mins // 60:02d})"


def is_clock_input(value: str) -> bool:
    """A clock-only follow-up inherits a previously recognized calendar day."""
    return bool(
        re.fullmatch(
            r"(?:в|at|a\s+las?)?\s*\d{1,2}(?::\d{2})?\s*(?:am|pm|утра|вечера|ночи|дня|de la mañana|de la tarde|de la noche)?",
            (value or "").strip(),
            re.IGNORECASE,
        )
    )
