"""
SQLAlchemy ORM models for Porabot: `User`, `Reminder`, `HabitEvent`.

Invariants that hold across this whole module:
  - Every stored datetime (execution_time, completed_at, habit_active_due_at,
    due_at, ...) is naive UTC. Convert to the user's local timezone only when
    rendering; convert back to naive UTC before writing.
  - `User.id` / `Reminder.user_id` are the Telegram user id (not
    auto-incremented). `Reminder.id` and `HabitEvent.id` are ordinary
    auto-incrementing surrogate keys.
  - A habit is a `Reminder` row with `is_habit=True` (fixed-time) or
    `is_fluid_habit=True` (day-based, no fixed time) — not a separate table.
    See `is_habit_like()` at the bottom of this module for the fixed-habit
    detection used throughout the codebase, and `Reminder.kind` /
    `ReminderKind` for the three-way task/fixed-habit/fluid-habit
    classification built on top of it.
  - Soft-migrations for columns added after initial release live in
    `bot/database/engine.py`'s `init_db`, not here — this file is always the
    CURRENT schema, not a migration history.
"""

from datetime import datetime, timezone
from enum import StrEnum
from typing import Optional

from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

# Import Base from engine module (defines table metadata)
from bot.database.engine import Base


class ReminderKind(StrEnum):
    """The three shapes a `Reminder` row can take — not a stored column,
    just a name for the is_habit/is_fluid_habit/is_habit_like() combination
    every consumer was already computing ad hoc (see `Reminder.kind`).
    """

    TASK = "task"
    FIXED_HABIT = "fixed_habit"
    FLUID_HABIT = "fluid_habit"


def _utcnow_naive() -> datetime:
    """Python-side default for created_at — UTC regardless of DB dialect."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(Base):
    """Telegram user — preferences and settings for reminders, habits, and
    the scheduled jobs that check them (briefs, missed-task recovery, habit
    reports). `id` is the Telegram user id itself, not auto-incremented.
    """

    __tablename__ = "users"

    __table_args__ = (
        Index('idx_users_timezone', 'timezone'),      # For timezone-based queries
        Index('idx_users_language', 'language'),      # For language filtering
        # A-26: UserDAO.get_by_ics_feed_token's "exactly one user per
        # token" contract was never actually enforced at the DB level —
        # just assumed from secrets.token_urlsafe(24)'s collision
        # probability. A UNIQUE index turns that assumption into a real
        # guarantee (and makes the lookup an index seek instead of a full
        # scan). SQLite allows multiple NULLs in a UNIQUE index — the
        # common case for a user who's never opened the feed-link screen
        # — so this can't conflict with the column's own nullable=True.
        Index('uq_users_ics_feed_token', 'ics_feed_token', unique=True),
    )

    # Telegram user ID - NOT auto-incremented, must be set from update!
    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        autoincrement=False  # Use Telegram ID directly (no auto-inc)
    )

    # Optional Telegram username (can be None if not set by user)
    username: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    # User's timezone string (e.g., "Europe/Moscow", "America/New_York")
    # Default: UTC for new users who haven't set their timezone yet
    timezone: Mapped[str] = mapped_column(
        String,
        default="UTC"  # Safe default - converts all times to UTC internally
    )

    # Language code for i18n (e.g., "ru", "en")
    # Used to select appropriate translations via get_l10n()
    language: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    # Whether to show UTC offset (+HH:MM) in formatted times
    # Default: False (show local time only for better UX)
    show_utc_offset: Mapped[bool] = mapped_column(
        Boolean,
        default=False,  # Don't clutter messages with +03:00 by default
        server_default="0"  # SQLite string literal for boolean
    )

    # Quiet hours / sleep mode settings.
    quiet_hours_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    quiet_hours_start: Mapped[str] = mapped_column(String, default="23:00", server_default="23:00")
    quiet_hours_end: Mapped[str] = mapped_column(String, default="07:00", server_default="07:00")
    # 3.5: separate weekend window ("Sat/Sun not before 10:00") — used
    # instead of the weekday window above when enabled.
    quiet_hours_weekend_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    quiet_hours_weekend_start: Mapped[str] = mapped_column(String, default="23:00", server_default="23:00")
    quiet_hours_weekend_end: Mapped[str] = mapped_column(String, default="10:00", server_default="10:00")
    # 3.5: "habits can wake, regular tasks can't" — when set, is_quiet_hours
    # returns False for habit-like reminders regardless of the window.
    quiet_hours_habits_exempt: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    # Missed-task recovery settings.
    missed_recovery_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    missed_recovery_time: Mapped[str] = mapped_column(String, default="10:00", server_default="10:00")
    last_missed_recovery_date: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    # Local date (YYYY-MM-DD) the morning/evening brief was last sent — used to
    # gate briefs by a "time has passed and not sent yet today" window instead
    # of an exact-minute string match, which is fragile against job delay/jitter.
    last_morning_brief_date: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    last_evening_brief_date: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    # Message id of the morning brief currently pinned in the user's chat —
    # set when the brief is sent, cleared once the evening summary unpins it.
    # None means nothing of ours is currently pinned.
    pinned_brief_message_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # The most recent reminder notification delivered to this user, so a
    # short text reply ("+", "готово", "+30") sent from the phone's
    # notification without quoting that message still knows which task it
    # is about. done_data is that notification's own Done button
    # callback_data (reminder id + cycle), reused verbatim by the quick
    # reply handler. All three are cleared once a quick reply consumes them.
    last_reminder_message_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    last_reminder_sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_reminder_done_data: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    # Custom Daily Briefs Settings
    briefs_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    morning_brief_time: Mapped[str] = mapped_column(String, default="09:00", server_default="09:00")
    evening_brief_time: Mapped[str] = mapped_column(String, default="23:00", server_default="23:00")

    # Weekly/monthly habit reports settings.
    habit_reports_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    # Python datetime.weekday(): Mon=0 .. Sun=6. Default Sunday.
    habit_report_weekday: Mapped[int] = mapped_column(Integer, default=6, server_default="6")
    habit_report_time: Mapped[str] = mapped_column(String, default="23:50", server_default="23:50")
    # Local date (YYYY-MM-DD) the habit report was last sent — without this,
    # an exact-minute match with no persisted dedup flag would resend the
    # report if the job ever fired more than once during that minute.
    last_habit_report_date: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # Local date the owner's weekly health summary was last sent (same claim
    # as last_habit_report_date; bot/services/health_weekly.py).
    last_health_summary_date: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    # 4.4: secret, revocable token for this user's read-only .ics calendar
    # feed (GET /ics/<token>.ics). NULL until the user first opens the
    # feed-link screen in Settings — UserDAO.ensure_ics_feed_token() lazily
    # creates it (secrets.token_urlsafe(24)). Uniqueness is a real,
    # DB-enforced guarantee, not just an assumption from the token's
    # collision probability — see the uq_users_ics_feed_token index in
    # __table_args__ above (A-26). Regenerating it (also in Settings)
    # invalidates the previous URL immediately, since the lookup is by
    # exact token match.
    ics_feed_token: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    # 2.7: set when a my_chat_member update reports this user blocked the
    # bot (status "kicked" — Telegram's term for a private chat the user
    # closed/blocked, not a group-kick), cleared if they unblock it. NULL
    # means never blocked (or status unknown — a legacy row from before
    # this column existed). Every per-minute cron job's candidate query
    # (daily briefs, missed-task recovery, habit sweeper, habit reports)
    # and SchedulerService.reconcile_jobs_with_db exclude rows where this
    # is set — without it, a user who blocked the bot months ago still got
    # checked and "sent to" every single tick, forever, for no reason
    # (each send already fails outright — see forbidden_strikes — this is
    # about not doing the surrounding DB work at all, not about delivery).
    bot_blocked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # When user was added to database (for analytics/debugging)
    # Python-side default wins on ORM inserts (SQLAlchemy always applies it),
    # so this is UTC regardless of dialect — server_default=func.now() is a
    # fallback for rows inserted by raw SQL only, and is UTC on SQLite but the
    # server's local time on Postgres. Code that treats created_at as UTC
    # (e.g. habit_sweeper) depends on the Python-side default actually firing.
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=_utcnow_naive,
        server_default=func.now(),
    )

    def __repr__(self) -> str:
        """String representation for debugging."""
        return f"<User(id={self.id}, username={self.username}, lang={self.language})>"


class Reminder(Base):
    """One-off or recurring task — and, via is_habit/is_fluid_habit, a habit.

    `id` is an ordinary auto-incrementing surrogate key (unlike `User.id`).
    Recurring tasks use iCalendar RRULE strings, e.g.
    `FREQ=DAILY;INTERVAL=1`, `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR` — see
    bot/utils/time_ext.py's `next_occurrence_utc` for how the next
    occurrence is computed (in the user's local timezone, to stay
    DST-correct). Per-field comments below cover the habit-tracking and
    delivery-retry columns, which make up most of this model.
    """

    __tablename__ = "reminders"

    __table_args__ = (
        Index('idx_reminders_user_id', 'user_id'),           # For user-specific queries
        Index('idx_reminders_execution_time', 'execution_time'),  # For time-based filtering
        Index('idx_reminders_status', 'status'),              # For status filtering (pending/completed)
    )

    # Internal task ID - auto-incremented (NOT Telegram user ID!)
    id: Mapped[int] = mapped_column(
        primary_key=True,
        autoincrement=True  # Auto-increment for internal task ID
    )

    # Foreign key to users table - who owns this reminder
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id"),  # Reference users.id column
        nullable=False  # Every reminder must have an owner
    )

    # What the user needs to remember (e.g., "Take medication at 9am")
    reminder_text: Mapped[str] = mapped_column(
        String,
        nullable=False  # Required - can't create empty reminders
    )

    # Optional Telegram attachment (photo/document/video/audio/voice) saved
    # from a direct or forwarded media message and sent back when the reminder
    # fires. NULL for plain text reminders.
    media_file_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    media_type: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    # When task should fire - stored in UTC timezone!
    # IMPORTANT: Always convert to UTC before saving to avoid timezone drift
    execution_time: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False  # Required - can't schedule without a time
    )

    # Is this a repeating task? (e.g., "every day at 9am")
    is_recurring: Mapped[bool] = mapped_column(
        Boolean,
        default=False  # One-time tasks are the default
    )

    # True only for reminders created through Habits flow.
    is_habit: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="0",
        nullable=False,
    )
    # Daily "fluid" habits: not fixed time, completed within local day.
    is_fluid_habit: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="0",
        nullable=False,
    )
    # Fluid reminder mode: "brief_only" | "ask_time".
    fluid_mode: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    # iCalendar recurrence rule string for recurring tasks
    # Example: "FREQ=DAILY;INTERVAL=1" or "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"
    rrule_string: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    # A-02: the RRULE series' own fixed DTSTART (naive UTC), independent of
    # execution_time. Before this column existed, every next_occurrence_utc
    # call anchored the series on the CURRENT execution_time — which
    # advances on every fire (and, worse, on every snooze) — so a
    # "COUNT=3" repeat's count restarted from whatever cycle happened to be
    # current instead of counting from the series' true start, and never
    # actually stopped after 3 occurrences. Set once when a repeat rule is
    # first applied (ReminderDAO.create_reminder,
    # reminders_shared._apply_repeat_change) and never touched again by a
    # fire or a snooze — see next_occurrence_utc's call sites, all of which
    # now pass this instead of execution_time. NULL for a non-recurring
    # reminder, or for a legacy recurring row from before this column
    # existed until the one-time backfill in engine.py's init_db runs
    # (falls back to execution_time at that point, same as every call site
    # falls back to execution_time when this is still NULL).
    rrule_dtstart: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # When True (with is_recurring + rrule_string), the next occurrence is
    # computed relative to actual completion time instead of advancing on the
    # calendar schedule when the notification fires.
    repeat_after_completion: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="0",
        nullable=False,
    )

    # Optional advance notice in minutes before execution_time (NULL/0 = off).
    remind_before_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Naive-UTC execution_time for which the pre-reminder was already sent,
    # preventing duplicate advance pings across restarts/reconciles.
    pre_reminded_for_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # Habit streak tracking.
    habit_streak_current: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    habit_streak_best: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    # Step 13 (2026-09-26 audit remediation): habit paused until this UTC-naive
    # instant (local midnight of the chosen date). Deliberately NOT cleared
    # when it expires: the sweeper compares each cycle's due time against it
    # to skip cycles that fell inside the pause, so the schedule resumes
    # without a burst of catch-up "missed" events. NULL = never paused.
    paused_until: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # B-11 (2026-11-04 audit): naive-UTC time a snoozed occurrence of a
    # RECURRING reminder will be re-sent (job "snz_<id>"). execution_time
    # keeps pointing at the next regular occurrence; this is what the UI
    # shows as "snoozed until …". Cleared when the snooze fires or the cycle
    # is closed. NULL = no pending snooze.
    snoozed_until: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # Due timestamp of the current active habit cycle (UTC naive).
    habit_active_due_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # Due timestamp of the last completed habit cycle (UTC naive).
    habit_last_completed_due_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # True right after an Undo reverts the cycle at habit_last_completed_due_at.
    # Lets a re-completion of that same cycle restore the exact streak it had
    # before the revert instead of restarting the chain at 1 (there is no
    # stored history of prior cycles to recompute the gap-based streak from).
    habit_undo_pending: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="0",
        nullable=False,
    )
    # Fluid habit streaks are day-based (local date strings YYYY-MM-DD).
    fluid_streak_current: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    fluid_streak_best: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    fluid_last_completed_date: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    fluid_planned_date: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    fluid_planned_time: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    # Should bot send follow-ups every 5 min until user marks task done?
    is_nagging: Mapped[bool] = mapped_column(
        Boolean,
        default=False  # Nagging mode disabled by default
    )

    # Maximum number of follow-up nagging messages after the main reminder.
    # Example: 3 means user receives up to 3 extra nudges.
    nagging_max_repeats: Mapped[int] = mapped_column(
        Integer,
        default=3,
        server_default="3",
        nullable=False,
    )

    # Number of follow-up nags already sent in the current cycle.
    # Reset to 0 every time the main reminder fires.
    nagging_sent_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )

    # Consecutive TelegramForbiddenError count (user blocked the bot).
    # Reset to 0 on any successful send; once it reaches
    # SchedulerService.FORBIDDEN_STRIKES_LIMIT, this reminder stops being
    # rescheduled (recurrence and nagging both stop) instead of retrying
    # forever against a user who will never receive it.
    forbidden_strikes: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )

    # Last Telegram message used for nagging rotation (single active nag message).
    # When sending a new nag, scheduler deletes this message first (best effort),
    # then stores the new message id here.
    last_nag_chat_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    last_nag_message_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # How many times the user has tapped Snooze for the CURRENT cycle.
    # Reset to 0 whenever the cycle closes (ReminderDAO.mark_done /
    # mark_habit_not_today / mark_fluid_habit_done_today). Repeated same-day
    # snoozes used to each leave their own "Postponed until ..." message
    # sitting in the chat forever — callback_snooze_act now lets only the
    # first one stay visible and deletes the rest, while this counter keeps
    # the total so nothing is lost.
    snooze_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )

    # When the main (non-nagging) notification for the CURRENT execution_time
    # cycle was last sent (naive UTC). One-off reminders stay status='pending'
    # until the user taps Done, so reconcile_jobs_with_db needs this to tell
    # "never delivered, needs a catch-up job" apart from "already delivered,
    # just waiting on the user" after a restart.
    last_fired_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # Consecutive retryable/permanent delivery failures (timeout, network
    # error, bad request) for the CURRENT cycle — drives the retry job's
    # backoff schedule. Reset to 0 on a successful send. Capped: once
    # exhausted, no further retry job is scheduled and this cycle relies on
    # reconcile_jobs_with_db (last_fired_at stays unset) to catch up on the
    # next restart instead of retrying forever against a payload that keeps
    # failing identically.
    send_retry_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )

    # Naive UTC deadline for a soft-deleted reminder: NULL means "not
    # deleted". Set (persisted, committed) the instant the user taps Delete,
    # so an Undo tap can still restore it, and cleared back to NULL by Undo.
    # A cron sweep (see delete_cleanup.py) hard-deletes the row once this
    # deadline passes. Every query that lists/schedules/reconciles active
    # reminders must exclude rows where this is set — otherwise a process
    # restart during the undo window resurrects a task the user just
    # deleted, because reconcile_jobs_with_db only looks at status='pending'
    # and finds no scheduler job for it.
    pending_delete_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # For recurring reminders, stores the execution_time value that user has
    # already completed. Active list hides reminders when this equals current
    # execution_time, and shows them again after recurrence rolls forward.
    completed_for_execution_time: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
    )

    # Optional note attached when user marks task done.
    last_completion_note: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    # 4.3: tags and priority parsed out of the phrase at creation time
    # ("купить молоко #дом !2"). tags is a comma-separated lowercase list —
    # no separate table, this is a flat filter, not a taxonomy. priority is
    # 1 (highest) .. 3 (lowest); NULL means "no priority set". Both affect
    # sort order in the task list and the morning brief (NULL priority
    # sorts last) — see ReminderDAO's ordering helpers.
    tags: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    priority: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Task state: 'pending' (waiting) or 'completed' (done)
    # Used for daily briefs and filtering completed tasks
    status: Mapped[str] = mapped_column(
        String,
        default="pending"  # New tasks start as pending
    )

    # When task was marked as completed (for analytics/debugging)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # When reminder was added to database (for analytics/debugging).
    # See User.created_at above — Python-side default keeps this UTC on both
    # SQLite and Postgres; habit_sweeper relies on that.
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=_utcnow_naive,
        server_default=func.now(),
    )

    @property
    def kind(self) -> ReminderKind:
        """This row's task/fixed-habit/fluid-habit classification.

        Not a stored column — computed the same way every call site used to
        compute it inline (`is_habit_like(reminder) or reminder.is_fluid_habit`,
        or a bare `getattr(reminder, "is_fluid_habit", False)`): fluid habits
        are checked first since is_habit_like() already excludes them.
        """
        if self.is_fluid_habit:
            return ReminderKind.FLUID_HABIT
        if is_habit_like(self):
            return ReminderKind.FIXED_HABIT
        return ReminderKind.TASK

    def __repr__(self) -> str:
        """String representation for debugging."""
        return f"<Reminder(id={self.id}, user_id={self.user_id}, time={self.execution_time})>"


class Payment(Base):
    """A-19: a record of every Telegram Stars payment actually completed
    (bot/handlers/donate.py's process_successful_payment — the only writer
    of this table). Telegram's own refundStarPayment API takes a
    telegram_payment_charge_id, not any id of ours, so this exists mainly
    to make that value (and what was actually paid) look-up-able again
    later — from /paysupport, or by a human doing it manually — instead of
    a completed Stars payment leaving no trace anywhere once its "Thank
    you" message scrolls out of the chat.
    """

    __tablename__ = "payments"

    __table_args__ = (
        Index("idx_payments_user_id", "user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)
    # Unique per Telegram's own guarantee — this IS the refund key.
    telegram_payment_charge_id: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String, nullable=False)
    invoice_payload: Mapped[str] = mapped_column(String, nullable=False)
    # B-16 (2026-11-04 audit): when /paysupport refunded this payment
    # (naive UTC). The row used to be DELETED on refund, losing the audit
    # trail; now it's kept and just marked. NULL = not refunded.
    refunded_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=_utcnow_naive,
        server_default=func.now(),
    )

    def __repr__(self) -> str:
        return f"<Payment(id={self.id}, user_id={self.user_id}, amount={self.amount} {self.currency})>"


class HabitEvent(Base):
    """
    One row per resolved habit cycle (done / not_today / missed).

    This is the event log that streak counters on Reminder never provided —
    it powers weekly/monthly habit reports and lets a completion be undone
    without guessing which cycle it belonged to.

    `habit_text` is a snapshot, not a join, so a RENAMED habit keeps its
    history as it was. Deleting a habit deletes its events too (they are an
    FK child of reminders — see delete_cleanup.py); pausing keeps them.

    `cycle_key` makes recording idempotent per (reminder_id, cycle_key):
      - fixed habits:  f"due:{int(due_at_utc.timestamp())}"
      - fluid habits:  f"day:{local_date}"
    """

    __tablename__ = "habit_events"

    __table_args__ = (
        UniqueConstraint("reminder_id", "cycle_key", name="uq_habit_events_cycle"),
        Index("idx_habit_events_user_date", "user_id", "local_date"),
        Index("idx_habit_events_reminder", "reminder_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)
    reminder_id: Mapped[int] = mapped_column(Integer, ForeignKey("reminders.id"), nullable=False)
    habit_text: Mapped[str] = mapped_column(String, nullable=False)
    cycle_key: Mapped[str] = mapped_column(String, nullable=False)
    local_date: Mapped[str] = mapped_column(String, nullable=False)
    due_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # done | not_today | missed
    outcome: Mapped[str] = mapped_column(String, nullable=False)
    # button | wrapup | auto
    source: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=_utcnow_naive,
        server_default=func.now(),
    )

    def __repr__(self) -> str:
        return f"<HabitEvent(reminder_id={self.reminder_id}, outcome={self.outcome}, local_date={self.local_date})>"


class FsmState(Base):
    """Durable aiogram FSM storage (1.1): survives a process restart, unlike
    the default in-memory Dispatcher storage. Not domain data — just the
    "what wizard step is this chat on" bookkeeping aiogram itself owns; see
    bot/services/fsm_storage.py's SQLAlchemyFSMStorage, the only reader/
    writer of this table. Primary key mirrors aiogram's StorageKey exactly
    (bot_id/chat_id/user_id/destiny) so a stored row round-trips losslessly.
    """

    __tablename__ = "fsm_state"

    bot_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    destiny: Mapped[str] = mapped_column(String, primary_key=True, default="default")
    state: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # JSON-encoded dict — aiogram's own data contract (arbitrary
    # JSON-serializable values), so no relational schema to model here.
    data_json: Mapped[str] = mapped_column(String, nullable=False, default="{}")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=_utcnow_naive,
        onupdate=_utcnow_naive,
        server_default=func.now(),
    )

    def __repr__(self) -> str:
        return f"<FsmState(chat_id={self.chat_id}, user_id={self.user_id}, state={self.state})>"


def is_completion_based(reminder) -> bool:
    """A "repeat after completion" series: it stays on the fired occurrence
    until answered (see bot/services/completion_cycle.py)."""
    return bool(
        getattr(reminder, "is_recurring", False)
        and getattr(reminder, "rrule_string", None)
        and getattr(reminder, "repeat_after_completion", False)
    )


def is_habit_like(reminder) -> bool:
    """Detect reminders that participate in fixed-time habit streak tracking.

    Fluid habits (day-based, no fixed time) are tracked separately and are
    never habit-like in this sense.
    """
    if getattr(reminder, "is_fluid_habit", False):
        return False
    return bool(
        getattr(reminder, "is_habit", False)
        or getattr(reminder, "habit_active_due_at", None) is not None
        or getattr(reminder, "habit_last_completed_due_at", None) is not None
        or int(getattr(reminder, "habit_streak_current", 0) or 0) > 0
        or int(getattr(reminder, "habit_streak_best", 0) or 0) > 0
    )


class UiContext(Base):
    """Owner-scoped navigation, batch and pending snooze snapshots."""

    __tablename__ = "ui_contexts"
    token: Mapped[str] = mapped_column(String(16), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    payload_json: Mapped[str] = mapped_column(String, default="{}")
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    result: Mapped[Optional[str]] = mapped_column(String, nullable=True)


class HealthEntry(Base):
    """One record of the owner's private health diary (bot/handlers/health.py).

    `kind`: food | water | sleep | workout | activity | weight | note | unsorted
    (a phrase the rules could not classify — kept until the owner picks a type).

    Sleep: `occurred_at` is when they went to bed, `ended_at` when they got up.
      - still asleep / wake-up never marked: ended_at IS NULL
      - bedtime unknown (only "got up" was marked): ended_at == occurred_at
        and duration_sec IS NULL
    `local_date` is the user's calendar day the record counts towards; for a
    finished sleep that is the day of waking up, so a night that crosses
    midnight belongs to the morning it ended on.

    `acted_at` is the last add/close action and orders "undo last": it is
    later than `created_at` only for a sleep closed by a separate "got up".
    """

    __tablename__ = "health_entries"

    __table_args__ = (
        Index("idx_health_entries_user_date", "user_id", "local_date"),
        Index("idx_health_entries_user_acted", "user_id", "acted_at"),
        Index("idx_health_entries_user_title", "user_id", "kind", "title_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    # Exactly what was typed (empty for button taps); never rewritten by parsing.
    raw_text: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")
    title: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # Normalized title: what makes two records "the same exercise/activity".
    title_key: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    local_date: Mapped[str] = mapped_column(String(10), nullable=False)
    duration_sec: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Water: glasses.
    amount: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Food: s | m | l.
    portion: Mapped[Optional[str]] = mapped_column(String(1), nullable=True)
    # Body weight.
    weight_kg: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    is_nap: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    acted_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow_naive, server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow_naive, server_default=func.now())

    sets: Mapped[list["HealthExerciseSet"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="HealthExerciseSet.position"
    )
    products: Mapped[list["HealthEntryProduct"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="HealthEntryProduct.id"
    )

    def __repr__(self) -> str:
        return f"<HealthEntry(id={self.id}, kind={self.kind}, local_date={self.local_date})>"


class HealthExerciseSet(Base):
    """A group of equal sets inside one workout record: "60 3x8" is one row.
    A negative weight is help from an assisted machine (gravitron)."""

    __tablename__ = "health_exercise_sets"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    entry_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("health_entries.id", ondelete="CASCADE"), nullable=False, index=True
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    weight_kg: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    sets: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    reps: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)


class HealthProduct(Base):
    """One quick button of the owner's meal plan. Editable data, seeded from
    bot/services/health_defaults.json on first use."""

    __tablename__ = "health_products"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False, index=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    is_protein: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Comma-separated word beginnings that mean this product in a free phrase.
    keywords: Mapped[str] = mapped_column(String, default="", server_default="")


class HealthEntryProduct(Base):
    """A plan product inside a food record. A snapshot, not a link: editing
    the button list must not rewrite what was eaten."""

    __tablename__ = "health_entry_products"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    entry_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("health_entries.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String, nullable=False)
    is_protein: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class HealthProgramPart(Base):
    """A part of the training program. Editable data, seeded like products."""

    __tablename__ = "health_program_parts"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False, index=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    note: Mapped[str] = mapped_column(String, default="", server_default="")

    exercises: Mapped[list["HealthProgramExercise"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="HealthProgramExercise.position"
    )


class _PlannedExercise:
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    sets_min: Mapped[int] = mapped_column(Integer, nullable=False)
    sets_max: Mapped[int] = mapped_column(Integer, nullable=False)
    # NULL: as many as possible.
    reps_min: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    reps_max: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Numbers typed for it are repetitions only, without a weight.
    is_bodyweight: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class HealthProgramExercise(_PlannedExercise, Base):
    __tablename__ = "health_program_exercises"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    part_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("health_program_parts.id", ondelete="CASCADE"), nullable=False, index=True
    )


class HealthWorkout(Base):
    """One walk through a program part. Its items are a snapshot of the plan,
    so editing the program does not disturb a workout in progress."""

    __tablename__ = "health_workouts"

    __table_args__ = (Index("idx_health_workouts_user_started", "user_id", "started_at"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    local_date: Mapped[str] = mapped_column(String(10), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # Position of the exercise the bot is asking about now.
    current: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    items: Mapped[list["HealthWorkoutItem"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="HealthWorkoutItem.position"
    )


class HealthWorkoutItem(_PlannedExercise, Base):
    """Done when it has a diary record; deleting that record reopens it."""

    __tablename__ = "health_workout_items"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    workout_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("health_workouts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    skipped: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    entry_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("health_entries.id", ondelete="SET NULL"), nullable=True
    )

    entry: Mapped[Optional["HealthEntry"]] = relationship(lazy="selectin")
