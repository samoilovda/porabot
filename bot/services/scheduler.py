"""
SchedulerService — APScheduler facade for reminder jobs.

Job targets cannot hold unpicklable 'self' references, so the module-level
free function ``execute_reminder_job`` reaches the running service via
bot.context.get_context() (4.2) instead of holding a reference itself. This
is a known APScheduler tradeoff.
"""

import asyncio
import logging
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time
from typing import Optional

import pytz
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from apscheduler.job import Job
from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from bot.context import AppContext, set_context
from bot.context import get_context as _get_context
from bot.database.dao.reminder import ReminderDAO
from bot.database.dao.user import UserDAO
from bot.database.models import Reminder, User, is_completion_based, is_habit_like
from bot.keyboards.inline import get_focus_finished_keyboard, get_pre_reminder_notice_keyboard, get_task_done_keyboard
from bot.lexicon import get_l10n
from bot.services.habit_pause import first_occurrence_at_or_after, is_paused
from bot.services.notification_policy import notification_policy
from bot.utils.time_ext import format_time, is_quiet_hours, next_occurrence_utc, parse_hhmm, to_utc_aware
from bot.utils.timezone import resolve_timezone

logger = logging.getLogger(__name__)
NAGGING_INTERVAL_MINUTES = 5
# After this many consecutive TelegramForbiddenError sends, stop rescheduling
# the reminder (both recurrence and nagging) instead of retrying forever
# against a user who blocked the bot.
FORBIDDEN_STRIKES_LIMIT = 3
# Backoff schedule (minutes) for retrying a reminder send that failed with a
# retryable/permanent error (NOT delivered). Capped — once exhausted, no
# further retry job is scheduled; reconcile_jobs_with_db (last_fired_at
# stays unset) catches up on the next restart instead.
SEND_RETRY_BACKOFF_MINUTES = [1, 5, 15, 60]
TELEGRAM_CAPTION_LIMIT = 1024
# How much earlier than asked an advance notice may still be sent.
_PRE_REMINDER_TOLERANCE = timedelta(minutes=2)


# ---------------------------------------------------------------------------
# APScheduler job target (must be a top-level function, not a bound method)
# ---------------------------------------------------------------------------

# A-09: APScheduler's AsyncIOExecutor.shutdown() cancels every pending
# future regardless of its own wait= argument — see its own source
# (apscheduler.executors.asyncio.AsyncIOExecutor.shutdown: "There is no
# way to honor wait=True without converting this method into a coroutine
# method"). A reminder job cancelled mid-send-then-commit (the send
# already went out, the commit that records last_fired_at hasn't) gets
# redelivered after restart — reconcile_jobs_with_db sees an
# undelivered cycle that was, in fact, already sent. Tracking in-flight
# jobs here (populated/cleared around the one call below) lets
# bot/__main__.py's shutdown sequence wait for them to finish on its own
# terms, BEFORE calling scheduler.shutdown() at all — see
# wait_for_in_flight_jobs.
_in_flight_jobs: set[asyncio.Task] = set()

# Reminder ids with an execute_reminder_job call currently running. APScheduler
# removes a one-shot date job from the jobstore BEFORE running it, so between
# that moment and the commit that records last_fired_at, a reminder being sent
# right now looks exactly like a missed, undelivered one to
# reconcile_jobs_with_db — which, since it also runs hourly (A-11), used to
# schedule a duplicate catch-up send for it. A counter, not a set: a main job
# and a nag job for the same reminder can overlap.
_in_flight_reminder_ids: dict[int, int] = {}


async def wait_for_in_flight_jobs(timeout: float = 20.0) -> None:
    """Best-effort wait for every currently-running execute_reminder_job
    call to finish, up to *timeout* seconds. Call this BEFORE
    scheduler.shutdown() during graceful shutdown — see _in_flight_jobs'
    docstring for why shutdown() itself can't be trusted to wait."""
    tasks = [t for t in _in_flight_jobs if not t.done()]
    if not tasks:
        return
    logger.info("Waiting up to %.0fs for %d in-flight reminder job(s) to finish...", timeout, len(tasks))
    done, pending = await asyncio.wait(tasks, timeout=timeout)
    if pending:
        logger.warning(
            "%d reminder job(s) still running after %.0fs shutdown grace period — "
            "proceeding with shutdown anyway.",
            len(pending),
            timeout,
        )


# A snooze this close to a series occurrence is merged into it (see _execute_reminder).
_SNOOZE_MERGE_WINDOW = timedelta(minutes=1)


def _job_id(reminder_id: int, is_nagging_execution: bool = False, is_snooze_execution: bool = False) -> str:
    """Scheduler job id per execution kind: the series' main job is the bare
    id, a nagging follow-up "nag_<id>", a snoozed occurrence of a RECURRING
    reminder "snz_<id>" (B-11, 2026-11-04 audit — it used to replace the
    main job, silently dropping regular occurrences before the snooze)."""
    if is_snooze_execution:
        return f"snz_{reminder_id}"
    return f"nag_{reminder_id}" if is_nagging_execution else str(reminder_id)


def _parse_job_id(job_id: str) -> Optional[tuple[str, int]]:
    """(kind, reminder_id) for a reminder job id, None for service jobs."""
    if job_id.isdigit():
        return "main", int(job_id)
    for prefix, kind in (("nag_", "nag"), ("snz_", "snooze"), ("pre_", "pre")):
        if job_id.startswith(prefix) and job_id[len(prefix):].isdigit():
            return kind, int(job_id[len(prefix):])
    if job_id.startswith("focus_"):
        parts = job_id.split("_")
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            return "focus", int(parts[2])
    return None


def sync_pre_reminder(scheduler_service, reminder) -> None:
    """Put the ``pre_<id>`` job where reminder.execution_time now needs it.
    Call it next to every schedule_reminder that moves the due time — the
    advance notice does not follow on its own. getattr/hasattr: unit tests
    pass lightweight stand-ins."""
    if not hasattr(scheduler_service, "schedule_pre_reminder"):
        return
    minutes = getattr(reminder, "remind_before_minutes", None)
    if minutes and int(minutes) > 0:
        scheduler_service.schedule_pre_reminder(reminder.id, to_utc_aware(reminder.execution_time), int(minutes))
    elif hasattr(scheduler_service, "remove_pre_reminder_job"):
        scheduler_service.remove_pre_reminder_job(reminder.id)


def drop_focus_timer(scheduler_service, reminder) -> None:
    """The task is answered or deleted: its focus session has nothing left to
    ask about, and the repeats it paused must not come back."""
    if hasattr(scheduler_service, "cancel_focus_timer"):
        scheduler_service.cancel_focus_timer(reminder.user_id, reminder.id)


def _remember_last_reminder(user, sent_message, keyboard, sent_at_utc_naive: datetime) -> None:
    """Record the notification just delivered on the user row, so a quick
    text reply ("+", "+30") sent from the phone's notification without
    quoting it can still find the task (see bot/handlers/reminders_quick_reply.py).
    Stores the Done button's own callback_data rather than re-deriving the
    reminder id and cycle later."""
    if user is None or sent_message is None or keyboard is None:
        return
    rows = getattr(keyboard, "inline_keyboard", None) or []
    done_data = next(
        (
            button.callback_data
            for row in rows
            for button in row
            if (button.callback_data or "").startswith("done_task_")
        ),
        None,
    )
    if done_data is None:
        return
    user.last_reminder_message_id = int(sent_message.message_id)
    user.last_reminder_sent_at = sent_at_utc_naive
    user.last_reminder_done_data = done_data


async def execute_reminder_job(
    reminder_id: int, is_nagging_execution: bool = False, is_snooze_execution: bool = False,
    *, cycle_due_ts: Optional[int] = None, snooze_origin: bool = False,
) -> None:
    """Called by APScheduler at the scheduled time to fire a reminder."""
    try:
        ctx = _get_context()
    except RuntimeError:
        logger.error("Cannot execute reminder %s: AppContext not set.", reminder_id)
        return
    current_task = asyncio.current_task()
    if current_task is not None:
        _in_flight_jobs.add(current_task)
    _in_flight_reminder_ids[reminder_id] = _in_flight_reminder_ids.get(reminder_id, 0) + 1
    job_id = _job_id(reminder_id, is_nagging_execution, is_snooze_execution)
    cycle = {"cycle_due_ts": cycle_due_ts} if cycle_due_ts is not None else {}
    if snooze_origin:
        cycle["snooze_origin"] = True
    try:
        snooze = {"is_snooze_execution": True} if is_snooze_execution else {}
        await ctx.scheduler._execute_reminder(reminder_id, is_nagging_execution=is_nagging_execution, **snooze, **cycle)
        # Ran without crashing — a PREVIOUS crash-retry streak on this
        # exact job id (if any) is over; don't let it count against a
        # future, unrelated crash.
        ctx.scheduler._crash_retry_counts.pop(job_id, None)
    except Exception:
        # 1.2: _execute_reminder already rolled back its session and removed
        # any job it half-created before re-raising — but this is a
        # one-shot "date" trigger, so letting the exception just propagate
        # up to APScheduler means the reminder never fires again until the
        # next restart's reconcile_jobs_with_db happens to catch it (hours
        # or days later for a daily/weekly reminder). A transient failure
        # here (SQLite "database is locked" colliding with one of the
        # per-minute cron jobs, a dropped DB connection, ...) shouldn't
        # cost the user a notification. Retry with the same backoff
        # schedule used for a failed SEND (SEND_RETRY_BACKOFF_MINUTES) —
        # this is a different failure class (the code/DB layer, not
        # Telegram delivery) but the same "don't hammer, don't give up
        # silently" shape applies.
        logger.exception(
            "Reminder %s: unexpected failure executing job (nagging=%s) — scheduling retry.",
            reminder_id,
            is_nagging_execution,
        )
        ctx.scheduler.schedule_execution_retry(reminder_id, is_nagging_execution, is_snooze_execution, **cycle)
    finally:
        if current_task is not None:
            _in_flight_jobs.discard(current_task)
        remaining = _in_flight_reminder_ids.get(reminder_id, 1) - 1
        if remaining > 0:
            _in_flight_reminder_ids[reminder_id] = remaining
        else:
            _in_flight_reminder_ids.pop(reminder_id, None)


async def execute_pre_reminder_job(reminder_id: int) -> None:
    """Called by APScheduler to send an advance notice before execution_time."""
    try:
        ctx = _get_context()
    except RuntimeError:
        logger.error("Cannot execute pre-reminder %s: AppContext not set.", reminder_id)
        return
    try:
        await ctx.scheduler._execute_pre_reminder(reminder_id)
    except Exception:
        logger.exception("Pre-reminder %s: unexpected failure — scheduling retry.", reminder_id)
        ctx.scheduler.schedule_pre_reminder_retry(reminder_id)


async def execute_focus_timer_job(
    user_id: int, reminder_id: int, duration_minutes: int,
    *, cycle_due_ts: Optional[int] = None, paused_nag: Optional[dict] = None,
) -> None:
    """Called by APScheduler when a task focus session finishes."""
    try:
        ctx = _get_context()
    except RuntimeError:
        logger.error("Cannot execute focus timer for reminder %s: AppContext not set.", reminder_id)
        return
    await ctx.scheduler._execute_focus_timer(
        user_id, reminder_id, duration_minutes, cycle_due_ts=cycle_due_ts, paused_nag=paused_nag,
    )


async def remove_orphan_scheduler_jobs_job() -> None:
    """Periodic-job wrapper for SchedulerService.remove_orphan_scheduler_jobs.

    __main__.py used to register the bound method itself
    (``scheduler_service.remove_orphan_scheduler_jobs``) directly with
    ``scheduler.add_job``. SQLAlchemyJobStore persists a job by pickling it,
    which for a bound method means pickling ``__self__`` — here, the
    SchedulerService instance, whose own ``self.scheduler`` IS the running
    AsyncIOScheduler. APScheduler's BaseScheduler.__getstate__ explicitly
    refuses to be pickled, so every startup crashed with "Schedulers cannot
    be serialized" the moment this job was (re-)registered. Route through
    this module-level function instead, same as execute_reminder_job above.
    """
    try:
        ctx = _get_context()
    except RuntimeError:
        logger.error("Cannot remove orphan scheduler jobs: AppContext not set.")
        return
    await ctx.scheduler.remove_orphan_scheduler_jobs()


async def reconcile_jobs_with_db_job() -> None:
    """A-11: periodic wrapper for SchedulerService.reconcile_jobs_with_db,
    same reasoning and module-level-function requirement as
    remove_orphan_scheduler_jobs_job above (a persisted bound-method job
    would try to pickle the whole SchedulerService, including its own
    live AsyncIOScheduler, which explicitly refuses to be pickled).

    reconcile_jobs_with_db used to run only once, at startup — the one
    place a pending reminder can end up with no scheduler job at all
    (after downtime spanning a misfire window, or a jobstore reset) is NOT
    limited to "the process just started": once exhausted,
    _schedule_send_retry/schedule_execution_retry's own backoff (see their
    docstrings) explicitly gives up and leaves the reminder for this exact
    function to pick back up — but a process that stays up for days
    between deploys would otherwise never run it again, leaving such a
    reminder (and, worse, every future occurrence of a RECURRING one)
    silently dead until the next restart. Runs hourly, alongside — and
    for the same "the jobstore is a cache derived from the DB, not the
    source of truth" reason as — remove_orphan_scheduler_jobs_job.
    """
    try:
        ctx = _get_context()
    except RuntimeError:
        logger.error("Cannot reconcile scheduler jobs: AppContext not set.")
        return
    await ctx.scheduler.reconcile_jobs_with_db()


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class SchedulerService:
    """Facade over APScheduler that handlers use for all scheduling operations.

    Args:
        scheduler:    AsyncIOScheduler instance.
        bot:          Telegram Bot instance.
        session_pool: Async SQLAlchemy session factory.
    """

    def __init__(self, scheduler: AsyncIOScheduler, bot: Bot, session_pool: async_sessionmaker) -> None:
        self.scheduler = scheduler
        self.bot = bot
        self.session_pool = session_pool
        # 1.2: in-memory-only consecutive-crash counter, keyed by job id
        # (str(reminder_id) or "nag_{reminder_id}") — deliberately NOT
        # persisted. A restart clears it, but a restart is also exactly
        # when reconcile_jobs_with_db re-derives everything from DB state
        # anyway, so losing this counter on restart is harmless; the point
        # of this dict is only to stop retrying a job that's crashing
        # every attempt WITHIN one process's uptime.
        self._crash_retry_counts: dict[str, int] = {}
        set_context(AppContext(bot=bot, session_pool=session_pool, scheduler=self))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def schedule_reminder(self, reminder_id: int, run_date: datetime, *, is_nagging: bool = False) -> None:
        """Add (or replace) a one-shot date-trigger job for *reminder_id*.

        *is_nagging* only affects the log line below — it does not schedule a
        follow-up job. The actual nagging chain is started by
        _execute_reminder once the main reminder has fired and checks
        reminder.is_nagging from the DB at that point. Callers pass it here
        purely so the schedule log reflects current nagging state.
        """
        if run_date.tzinfo is None:
            logger.warning("Reminder %s has naive run_date — assuming UTC.", reminder_id)
        run_date_utc = to_utc_aware(run_date)
        try:
            self.scheduler.add_job(
                execute_reminder_job,
                "date",
                run_date=run_date_utc,
                args=[reminder_id, False],
                id=str(reminder_id),
                replace_existing=True,
            )
            logger.info("Scheduled reminder %s for %s (nagging=%s).", reminder_id, run_date_utc, is_nagging)
        except Exception as e:
            logger.error("Failed to schedule reminder %s: %s", reminder_id, e, exc_info=True)
            # Critical: propagate failure so callers can rollback DB/session changes
            # instead of committing reminders that were never actually scheduled.
            raise

    async def reconcile_jobs_with_db(self, user_id: Optional[int] = None) -> None:
        """Recreate scheduler jobs for pending reminders missing from the jobstore.

        Run once at startup: a job can be missing from the jobstore after bot
        downtime spanning a misfire window, or after a jobstore reset. Without
        this, a dropped date-job means the reminder (and, for recurring ones,
        the whole future chain) silently never fires again.

        One-off reminders stay status='pending' after firing (until the user
        taps Done), so an overdue one-off with no job isn't necessarily
        undelivered — it may just be waiting on the user. Only create a
        catch-up job for it if last_fired_at shows this cycle was never sent.
        Reminders that already gave up after repeated TelegramForbiddenError
        (see FORBIDDEN_STRIKES_LIMIT) are skipped entirely.

        2.7: also skip a user with bot_blocked_at set, even at
        forbidden_strikes=0 — that column only climbs once a send has
        actually been ATTEMPTED and failed (up to FORBIDDEN_STRIKES_LIMIT
        restarts/fires before reconcile would otherwise stop retrying on
        its own), whereas a my_chat_member update reports the block
        immediately, often before this reminder has ever fired once.
        """
        now_utc = datetime.now(timezone.utc)
        now_utc_naive = now_utc.replace(tzinfo=None)
        restored = 0
        # 2.8: catch-up sends are staggered by this many seconds each,
        # incremented once per catch-up job below — without it, downtime
        # spanning hundreds of users' reminders means ALL of them land on
        # the identical now+1min run_date, firing as a burst that trips
        # Telegram's own flood control (TelegramRetryAfter) on top of
        # whatever this reconcile already had to catch up on.
        catchup_stagger_seconds = 0
        async with self.session_pool() as session:
            result = await session.execute(
                select(Reminder)
                .join(User, User.id == Reminder.user_id)
                .where(
                    Reminder.status == "pending",
                    Reminder.is_fluid_habit.is_(False),
                    Reminder.forbidden_strikes < FORBIDDEN_STRIKES_LIMIT,
                    # A soft-deleted reminder (pending_delete_at set) has its
                    # job removed on purpose, awaiting either Undo or the
                    # cleanup sweep — reconcile must not resurrect it.
                    Reminder.pending_delete_at.is_(None),
                    User.bot_blocked_at.is_(None),
                    *((Reminder.user_id == user_id,) if user_id is not None else ()),
                )
            )
            reminders = result.scalars().all()

            user_tz_result = await session.execute(select(User.id, User.timezone))
            user_tz_map = {uid: tz for uid, tz in user_tz_result.all()}

            # 3.4: one get_jobs() call for the whole reconcile pass, not one
            # get_job() per candidate reminder. SQLAlchemyJobStore is
            # SYNCHRONOUS — every get_job()/get_jobs() call blocks THIS
            # event loop on a SQLite query — so with hundreds of pending
            # reminders after downtime, that was hundreds of blocking round
            # trips where one suffices. Job ids are either a bare digit
            # string (a reminder id) or "nag_<digit>" (2.5's helper never
            # produces anything else — see schedule_reminder/
            # _schedule_send_retry/schedule_execution_retry), so a service
            # job's id (a descriptive string like "cleanup_stale_timers",
            # now all on the separate "memory" jobstore per 1.4 anyway)
            # can never collide with a reminder id here.
            existing_job_ids = {job.id for job in self.scheduler.get_jobs()}

            for reminder in reminders:
                # A postponed occurrence of a recurring reminder lives on its
                # own snz_ job: bring it back if the jobstore lost it. A future
                # snooze keeps its time; one that fell due while we were down
                # is sent as a (staggered) catch-up, once.
                if (
                    reminder.is_recurring
                    and getattr(reminder, "snoozed_until", None) is not None
                    and f"snz_{reminder.id}" not in existing_job_ids
                    and reminder.id not in _in_flight_reminder_ids
                ):
                    snooze_at = to_utc_aware(reminder.snoozed_until)
                    if snooze_at <= now_utc:
                        snooze_at = now_utc + timedelta(minutes=1, seconds=catchup_stagger_seconds)
                        catchup_stagger_seconds += 2
                    cycle_due_ts = await ReminderDAO(session).get_snooze_cycle(reminder) if is_habit_like(reminder) else None
                    self.schedule_snooze(
                        reminder.id, snooze_at, is_nagging=reminder.is_nagging, cycle_due_ts=cycle_due_ts,
                    )
                    restored += 1
                if (
                    getattr(reminder, "remind_before_minutes", None)
                    and int(reminder.remind_before_minutes or 0) > 0
                    and f"pre_{reminder.id}" not in existing_job_ids
                    and getattr(reminder, "pre_reminded_for_time", None) != reminder.execution_time
                ):
                    pre_at = to_utc_aware(reminder.execution_time) - timedelta(
                        minutes=int(reminder.remind_before_minutes)
                    )
                    if pre_at > now_utc:
                        self.schedule_pre_reminder(
                            reminder.id,
                            to_utc_aware(reminder.execution_time),
                            int(reminder.remind_before_minutes),
                        )
                        restored += 1

                if str(reminder.id) in existing_job_ids:
                    continue
                if reminder.id in _in_flight_reminder_ids:
                    # Being sent right now — its job is already gone from
                    # the jobstore but last_fired_at isn't committed yet.
                    # _execute_reminder itself reschedules what comes next.
                    continue

                run_at_utc = to_utc_aware(reminder.execution_time)

                if run_at_utc <= now_utc:
                    last_fired = reminder.last_fired_at
                    already_delivered = (
                        last_fired is not None and last_fired >= reminder.execution_time
                    )
                    if (
                        reminder.is_recurring
                        and reminder.rrule_string
                        and not getattr(reminder, "repeat_after_completion", False)
                    ):
                        if already_delivered:
                            # This cycle was already sent (bot is just
                            # catching up on scheduling the next one, e.g.
                            # after a jobstore reset) — compute the true next
                            # occurrence in the user's local timezone (not raw
                            # UTC) so a restart across a DST transition
                            # doesn't shift the reminder's local wall-clock
                            # time, same reasoning as _execute_reminder.
                            user_tz = user_tz_map.get(reminder.user_id, "UTC")
                            try:
                                next_run_utc_naive = next_occurrence_utc(
                                    reminder.rrule_string,
                                    getattr(reminder, "rrule_dtstart", None) or reminder.execution_time,  # A-02
                                    user_tz,
                                    now_utc_naive,
                                )
                            except (ValueError, TypeError) as e:
                                logger.error(
                                    "Invalid rrule for reminder %s during reconcile: %s", reminder.id, e
                                )
                                next_run_utc_naive = None
                            if not next_run_utc_naive:
                                continue
                            reminder.execution_time = next_run_utc_naive
                            run_at_utc = to_utc_aware(next_run_utc_naive)
                        else:
                            # This cycle was NEVER delivered (the bot
                            # was down through it) — schedule a near-term
                            # catch-up for the CURRENT missed cycle instead of
                            # silently jumping straight to the next
                            # occurrence. Leaving execution_time untouched
                            # also means get_overdue_pending_tasks (missed
                            # recovery) can surface it until the catch-up
                            # fires. _execute_reminder's own recurring-
                            # reschedule logic computes the true next
                            # occurrence relative to "now" once this fires, so
                            # the chain self-corrects — only the single oldest
                            # missed cycle is (late) delivered, not a full
                            # backfill of every cycle downtime spanned.
                            run_at_utc = now_utc + timedelta(minutes=1, seconds=catchup_stagger_seconds)
                            catchup_stagger_seconds += 2
                    else:
                        if already_delivered:
                            # Notification already reached the user; they just
                            # haven't tapped Done yet — don't resend it.
                            continue
                        run_at_utc = now_utc + timedelta(minutes=1, seconds=catchup_stagger_seconds)
                        catchup_stagger_seconds += 2

                self.schedule_reminder(reminder.id, run_at_utc, is_nagging=reminder.is_nagging)
                restored += 1

            await session.commit()

        logger.info("Reconciled scheduler jobs with DB: restored %s job(s).", restored)

    async def remove_orphan_scheduler_jobs(self) -> int:
        """Remove scheduler jobs whose reminder no longer justifies one (2.5).

        reconcile_jobs_with_db (above) only ever ADDS jobs missing from the
        jobstore — nothing symmetrically removes a job left behind if a
        reminder became deleted, completed, soft-deleted, or gave up after
        repeated TelegramForbiddenError through some path that didn't also
        call remove_reminder_job/remove_nagging_job. Today every such path
        does, but the jobstore is a cache derived from the DB, not the
        source of truth — this is the periodic safety net for a future
        path that misses that call (or a jobstore restored from an older
        backup than the DB), same spirit as reconcile_jobs_with_db itself.

        Deliberately a separate method (not folded into reconcile_jobs_
        with_db) so it can run on its own schedule and session, without
        touching that function's already-narrow, carefully tested query
        sequence.
        """
        job_ids: list[tuple[str, int]] = []
        snooze_job_ids: set[str] = set()
        pre_job_ids: set[str] = set()
        for job in self.scheduler.get_jobs():
            parsed = _parse_job_id(job.id)
            if parsed is not None:
                job_ids.append((job.id, parsed[1]))
                if parsed[0] == "snooze":
                    snooze_job_ids.add(job.id)
                elif parsed[0] == "pre":
                    pre_job_ids.add(job.id)

        if not job_ids:
            return 0

        reminder_ids = {reminder_id for _, reminder_id in job_ids}
        async with self.session_pool() as session:
            result = await session.execute(
                select(
                    Reminder.id,
                    Reminder.status,
                    Reminder.pending_delete_at,
                    Reminder.forbidden_strikes,
                    Reminder.snoozed_until,
                    Reminder.remind_before_minutes,
                ).where(Reminder.id.in_(reminder_ids))
            )
            valid_rows = {}
            for row_values in result.all():
                reminder_id, status, pending_delete_at, forbidden_strikes, snoozed_until, *extra = row_values
                remind_before = extra[0] if extra else None
                valid_rows[reminder_id] = (
                    status, pending_delete_at, forbidden_strikes, snoozed_until, remind_before
                )

        removed = 0
        for job_id, reminder_id in job_ids:
            row = valid_rows.get(reminder_id)
            still_active = (
                row is not None
                and row[0] == "pending"
                and row[1] is None
                and row[2] < FORBIDDEN_STRIKES_LIMIT
                # a snooze job outlives its purpose once the snooze is cleared
                and (job_id not in snooze_job_ids or row[3] is not None)
                # a pre-reminder job outlives its purpose once disabled
                and (job_id not in pre_job_ids or (row[4] is not None and int(row[4]) > 0))
            )
            if still_active:
                continue
            try:
                self.scheduler.remove_job(job_id)
                removed += 1
                logger.info(
                    "Removed orphan scheduler job %s (reminder %s no longer active).", job_id, reminder_id
                )
            except JobLookupError:
                pass

        if removed:
            logger.info("Removed %s orphan scheduler job(s).", removed)
        return removed

    def remove_reminder_job(self, reminder_id: int) -> None:
        """Remove the main, nagging, snooze, and pre-reminder jobs for *reminder_id*."""
        for job_id in (str(reminder_id), f"nag_{reminder_id}", f"snz_{reminder_id}", f"pre_{reminder_id}"):
            try:
                self.scheduler.remove_job(job_id)
                logger.debug("Removed job %s.", job_id)
            except JobLookupError:
                logger.debug("Job %s not found (already removed).", job_id)

    def schedule_pre_reminder(
        self, reminder_id: int, execution_time_utc: datetime, minutes_before: Optional[int]
    ) -> None:
        """Schedule (or clear) the advance-notice job ``pre_<id>``."""
        if not minutes_before or int(minutes_before) <= 0:
            self.remove_pre_reminder_job(reminder_id)
            return
        pre_run_at = to_utc_aware(execution_time_utc) - timedelta(minutes=int(minutes_before))
        if pre_run_at <= datetime.now(timezone.utc):
            self.remove_pre_reminder_job(reminder_id)
            return
        self.scheduler.add_job(
            execute_pre_reminder_job,
            "date",
            run_date=pre_run_at,
            args=[reminder_id],
            id=f"pre_{reminder_id}",
            replace_existing=True,
        )
        logger.info("Scheduled pre-reminder for %s at %s (-%sm).", reminder_id, pre_run_at, minutes_before)

    def remove_pre_reminder_job(self, reminder_id: int) -> None:
        try:
            self.scheduler.remove_job(f"pre_{reminder_id}")
        except JobLookupError:
            pass

    def schedule_pre_reminder_retry(self, reminder_id: int) -> None:
        """The advance notice did not go out: try again soon. The attempt
        itself checks that the reminder is still ahead."""
        job_id = f"pre_{reminder_id}"
        attempt = self._crash_retry_counts.get(job_id, 0)
        if attempt >= len(SEND_RETRY_BACKOFF_MINUTES):
            self._crash_retry_counts.pop(job_id, None)
            logger.warning("Pre-reminder %s: retries exhausted.", reminder_id)
            return
        self._crash_retry_counts[job_id] = attempt + 1
        self.scheduler.add_job(
            execute_pre_reminder_job,
            "date",
            run_date=datetime.now(timezone.utc) + timedelta(minutes=SEND_RETRY_BACKOFF_MINUTES[attempt]),
            args=[reminder_id],
            id=job_id,
            replace_existing=True,
        )

    def schedule_focus_timer(
        self, user_id: int, reminder_id: int, duration_minutes: int = 25, *, cycle_due_ts: Optional[int] = None
    ) -> datetime:
        """Schedule a persistent focus-session timer job and return its aware UTC end time.

        *cycle_due_ts* is the occurrence being worked on, for the Done button.
        The caller pauses the repeated signal by removing its job; what that
        job was about is kept here, so stopping or finishing can resume it."""
        end_at_utc = datetime.now(timezone.utc) + timedelta(minutes=int(duration_minutes))
        kwargs = {"cycle_due_ts": cycle_due_ts} if cycle_due_ts is not None else {}
        nag_job = self.scheduler.get_job(f"nag_{reminder_id}")
        previous = self.scheduler.get_job(f"focus_{user_id}_{reminder_id}")
        if nag_job is not None:
            kwargs["paused_nag"] = dict(nag_job.kwargs)
        elif previous is not None and previous.kwargs.get("paused_nag") is not None:
            kwargs["paused_nag"] = previous.kwargs["paused_nag"]
        self.scheduler.add_job(
            execute_focus_timer_job,
            "date",
            run_date=end_at_utc,
            args=[user_id, reminder_id, int(duration_minutes)],
            kwargs=kwargs,
            id=f"focus_{user_id}_{reminder_id}",
            replace_existing=True,
            # Even after a long shutdown: the paused repeats hang on this job.
            misfire_grace_time=None,
        )
        logger.info("Scheduled focus timer (%sm) for user %s reminder %s at %s.", duration_minutes, user_id, reminder_id, end_at_utc)
        return end_at_utc

    def cancel_focus_timer(self, user_id: int, reminder_id: int, *, resume_nag_for: Optional[Reminder] = None) -> bool:
        """Cancel an active focus-session timer job. Returns True if a job existed.

        *resume_nag_for*: the user stopped the timer but the task is still
        open — bring back the repeated signal the session had paused."""
        job_id = f"focus_{user_id}_{reminder_id}"
        job = self.scheduler.get_job(job_id) if resume_nag_for is not None else None
        try:
            self.scheduler.remove_job(job_id)
        except JobLookupError:
            return False
        if job is not None:
            self._resume_paused_nag(resume_nag_for, job.kwargs.get("paused_nag"))
        return True

    def _resume_paused_nag(self, reminder: Reminder, paused_nag: Optional[dict]) -> None:
        if paused_nag is None or not reminder.is_nagging or reminder.status == "completed":
            return
        postponed = reminder.snoozed_until is not None or (
            not reminder.is_recurring and to_utc_aware(reminder.execution_time) > datetime.now(timezone.utc)
        )
        # Postponed meanwhile, or already ringing again: that has its own chain.
        if postponed or self.scheduler.get_job(f"nag_{reminder.id}") is not None:
            return
        self._schedule_execution(
            reminder.id, datetime.now(timezone.utc) + timedelta(minutes=NAGGING_INTERVAL_MINUTES), True, False, **paused_nag
        )

    def schedule_snooze(
        self, reminder_id: int, run_date: datetime, *, is_nagging: bool = False, cycle_due_ts: Optional[int] = None
    ) -> None:
        """B-11: fire a snoozed occurrence of a RECURRING reminder at
        *run_date* on its own "snz_<id>" job, leaving the series' main job
        (the next regular occurrence) alone. Callers set
        Reminder.snoozed_until in the same transaction. The persistent job
        carries the original cycle for a fixed habit."""
        run_date_utc = to_utc_aware(run_date)
        self._schedule_execution(reminder_id, run_date_utc, False, True, cycle_due_ts=cycle_due_ts)
        logger.info("Snoozed occurrence of reminder %s to %s (nagging=%s).", reminder_id, run_date_utc, is_nagging)

    def _schedule_execution(
        self, reminder_id: int, run_date: datetime, is_nagging_execution: bool, is_snooze_execution: bool,
        *, cycle_due_ts: Optional[int] = None, snooze_origin: bool = False,
    ) -> None:
        # A snooze retains its original cycle even after a long shutdown.
        options = {"misfire_grace_time": None} if is_snooze_execution and cycle_due_ts is not None else {}
        kwargs = {"cycle_due_ts": cycle_due_ts} if cycle_due_ts is not None else {}
        if snooze_origin:
            kwargs["snooze_origin"] = True
        self.scheduler.add_job(
            execute_reminder_job,
            "date",
            run_date=run_date,
            args=[reminder_id, is_nagging_execution, is_snooze_execution],
            kwargs=kwargs,
            id=_job_id(reminder_id, is_nagging_execution, is_snooze_execution),
            replace_existing=True,
            **options,
        )

    def get_snooze_job(self, reminder_id: int) -> Optional[Job]:
        return self.scheduler.get_job(f"snz_{reminder_id}")

    def restore_snooze_job(self, reminder_id: int, previous: Optional[Job]) -> None:
        self.remove_snooze_job(reminder_id)
        if previous is not None:
            self.scheduler.add_job(
                previous.func, previous.trigger, args=previous.args, kwargs=previous.kwargs,
                id=previous.id, replace_existing=True,
                misfire_grace_time=getattr(previous, "misfire_grace_time", None),
            )

    def get_snooze_cycle_due_ts(self, reminder_id: int) -> Optional[int]:
        """Read the cycle stored with a pending snooze, if the job carries one."""
        job = self.get_snooze_job(reminder_id)
        return job.kwargs.get("cycle_due_ts") if job else None

    def remove_snooze_job(self, reminder_id: int, *, cycle_due_ts: Optional[int] = None) -> None:
        if cycle_due_ts is not None and self.get_snooze_cycle_due_ts(reminder_id) not in (None, cycle_due_ts):
            return
        try:
            self.scheduler.remove_job(f"snz_{reminder_id}")
        except JobLookupError:
            pass

    def remove_nagging_job(self, reminder_id: int) -> None:
        """Remove only the nagging follow-up job for *reminder_id*."""
        try:
            self.scheduler.remove_job(f"nag_{reminder_id}")
        except JobLookupError:
            logger.debug("Nagging job nag_%s not found.", reminder_id)

    def _schedule_send_retry(
        self,
        reminder_id: int,
        attempt_number: int,
        is_nagging_execution: bool,
        *,
        min_delay_seconds: Optional[int] = None,
        is_snooze_execution: bool = False,
        cycle_due_ts: Optional[int] = None,
        snooze_origin: bool = False,
    ) -> None:
        """Schedule a retry for a send that failed with a retryable/permanent error.

        *attempt_number* is 1-based (the count of consecutive failures
        including this one). Once it exceeds SEND_RETRY_BACKOFF_MINUTES, no
        further retry job is scheduled — see the module-level docstring on
        SEND_RETRY_BACKOFF_MINUTES for why that's not a lost notification.

        2.8: *min_delay_seconds* is Telegram's own TelegramRetryAfter.retry_after
        when the failure was flood control, None otherwise. The caller's
        fixed backoff schedule is a floor, not a ceiling — a flood-control
        window Telegram itself imposed can be longer (this bot's own
        traffic pattern colliding with per-chat/global rate limits after a
        big reconcile catch-up, for instance), and firing the retry before
        it elapses would just fail the identical way again.
        """
        backoff = SEND_RETRY_BACKOFF_MINUTES
        if attempt_number > len(backoff):
            logger.warning(
                "Reminder %s: %s consecutive send failures — exhausted retry backoff, "
                "leaving it for reconcile_jobs_with_db on next restart.",
                reminder_id,
                attempt_number,
            )
            return
        delay_minutes = backoff[attempt_number - 1]
        delay = timedelta(minutes=delay_minutes)
        if min_delay_seconds is not None:
            delay = max(delay, timedelta(seconds=min_delay_seconds + 1))
        run_date = datetime.now(timezone.utc) + delay
        self._schedule_execution(
            reminder_id, run_date, is_nagging_execution, is_snooze_execution, cycle_due_ts=cycle_due_ts,
            snooze_origin=snooze_origin,
        )
        logger.info(
            "Reminder %s: send failed (attempt %s), retrying at %s.", reminder_id, attempt_number, run_date
        )

    def schedule_execution_retry(
        self, reminder_id: int, is_nagging_execution: bool, is_snooze_execution: bool = False,
        *, cycle_due_ts: Optional[int] = None, snooze_origin: bool = False,
    ) -> None:
        """1.2: retry a job whose _execute_reminder call raised an
        unexpected exception (DB error, code bug, ...) — NOT a Telegram
        send failure, which _schedule_send_retry above already covers.
        Called from execute_reminder_job's except clause.

        Reuses SEND_RETRY_BACKOFF_MINUTES/job-id-keying/replace_existing
        shape, but tracks its own attempt count in
        self._crash_retry_counts (in-memory — see its docstring) rather
        than a DB column, since a crash this early means _execute_reminder
        never got as far as loading (or safely mutating) the Reminder row.
        """
        job_id = _job_id(reminder_id, is_nagging_execution, is_snooze_execution)
        attempt_number = self._crash_retry_counts.get(job_id, 0) + 1
        self._crash_retry_counts[job_id] = attempt_number

        backoff = SEND_RETRY_BACKOFF_MINUTES
        if attempt_number > len(backoff):
            logger.warning(
                "Reminder %s: %s consecutive execution crashes (job %s) — exhausted "
                "retry backoff, leaving it for reconcile_jobs_with_db on next restart.",
                reminder_id,
                attempt_number,
                job_id,
            )
            self._crash_retry_counts.pop(job_id, None)
            return

        delay_minutes = backoff[attempt_number - 1]
        run_date = datetime.now(timezone.utc) + timedelta(minutes=delay_minutes)
        self._schedule_execution(
            reminder_id, run_date, is_nagging_execution, is_snooze_execution, cycle_due_ts=cycle_due_ts,
            snooze_origin=snooze_origin,
        )
        logger.info(
            "Reminder %s: execution crashed (attempt %s), retrying job %s at %s.",
            reminder_id,
            attempt_number,
            job_id,
            run_date,
        )

    def resume_nagging_if_stalled(self, reminder: Reminder) -> bool:
        """Recreate the nag job if raising the limit should revive a dead chain.

        _execute_reminder stops scheduling follow-ups once nagging_sent_count
        reaches nagging_max_repeats, without touching any job (there's none
        left to remove). If the user later raises the limit, that chain stays
        dead until the next main reminder fire — days away for a recurring
        reminder, never for a one-off. If the reminder is overdue and has no
        job pending, schedule one immediately instead of waiting.
        """
        if not reminder.is_nagging or reminder.status == "completed":
            return False
        if int(reminder.forbidden_strikes or 0) >= FORBIDDEN_STRIKES_LIMIT:
            return False
        max_nag_repeats = max(0, int(reminder.nagging_max_repeats or 0))
        sent_nags = max(0, int(reminder.nagging_sent_count or 0))
        if sent_nags >= max_nag_repeats:
            return False
        run_at_utc = to_utc_aware(reminder.execution_time)
        now_utc = datetime.now(timezone.utc)
        if run_at_utc > now_utc:
            return False
        if (
            self.scheduler.get_job(str(reminder.id)) is not None
            or self.scheduler.get_job(f"nag_{reminder.id}") is not None
        ):
            return False
        next_nag = now_utc + timedelta(minutes=NAGGING_INTERVAL_MINUTES)
        self.scheduler.add_job(
            execute_reminder_job,
            "date",
            run_date=next_nag,
            args=[reminder.id, True],
            id=f"nag_{reminder.id}",
            replace_existing=True,
        )
        logger.info("Resumed stalled nagging chain for reminder %s at %s.", reminder.id, next_nag)
        return True

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _is_quiet_hours_now(self, user, now_utc: datetime, *, is_habit: bool = False) -> bool:
        try:
            user_tz = resolve_timezone(user.timezone)
        except Exception:
            user_tz = pytz.UTC
        now_local = now_utc.astimezone(user_tz)
        # Step 5 (2026-09-26 audit remediation): a regular reminder is
        # "suppress"ed (deferred to quiet hours' end, see the caller below)
        # under the same one notification_policy() every other scheduled
        # message kind now goes through — unlike a brief/report, a
        # reminder is never delivered silently instead.
        return notification_policy(user, "reminder", now_local, is_habit=is_habit) == "suppress"

    def _next_quiet_end_utc(self, user, now_utc: datetime, *, is_habit: bool = False) -> datetime:
        """Earliest moment after *now_utc* at which quiet hours are OVER, as UTC.

        T-06 (2026-11-18 audit #06): the source of truth is is_quiet_hours —
        it picks the weekday or weekend window by the weekday of the instant
        being checked. The old version took "the end of the window active
        now", which was wrong across the weekday/weekend boundary: with
        weekday 23-07 and weekend 23-10, Sunday 23:30 resumed Monday at
        10:00 (the weekend end) although Monday's window ends at 07:00, and
        Friday 23:30 resumed Saturday at 07:00 — still quiet under the
        weekend window — so the reminder was deferred a second time.

        Candidates are window ends, local midnights and timezone transitions
        for today and the next two days. The first candidate > now at which
        is_quiet_hours is false wins.

        3.3: candidates are built as naive local wall-clock times and
        localized once with tz.localize(), not now_local.replace()/timedelta
        on a pytz-aware datetime, which would carry a stale DST offset.
        """
        try:
            user_tz = resolve_timezone(user.timezone)
        except Exception:
            user_tz = pytz.UTC
        today = now_utc.astimezone(user_tz).date()
        ends = {
            parse_hhmm(getattr(user, "quiet_hours_end", "07:00"), "07:00"),
            parse_hhmm(getattr(user, "quiet_hours_weekend_end", "07:00"), "07:00"),
        }
        candidates = set()
        for offset in range(3):
            day = today + timedelta(days=offset)
            for t in {dt_time(0, 0), *ends}:
                naive = datetime.combine(day, t)
                try:
                    candidates.add(user_tz.localize(naive, is_dst=None).astimezone(timezone.utc))
                except pytz.AmbiguousTimeError:
                    for is_dst in (True, False):
                        candidates.add(user_tz.localize(naive, is_dst=is_dst).astimezone(timezone.utc))
                except pytz.NonExistentTimeError:
                    # The jump itself can cross a skipped window boundary.
                    continue
        # pytz stores transition instants as sorted naive UTC datetimes.
        transitions = getattr(user_tz, "_utc_transition_times", ())
        first = bisect_right(transitions, now_utc.replace(tzinfo=None))
        last = bisect_right(transitions, max(candidates).replace(tzinfo=None))
        candidates.update(t.replace(tzinfo=timezone.utc) for t in transitions[first:last])
        for cand in sorted(candidates):
            if cand > now_utc and not is_quiet_hours(user, cand.astimezone(user_tz), is_habit=is_habit):
                return cand
        # No moment in the next three days is free of quiet hours (e.g. a
        # window with start == end, "always quiet"). Keep the old behaviour:
        # the next occurrence of the weekday end time.
        logger.warning("No end of quiet hours found within 3 days for user %s; using weekday end.", getattr(user, "id", "?"))
        end = parse_hhmm(getattr(user, "quiet_hours_end", "07:00"), "07:00")
        now_local_naive = now_utc.astimezone(user_tz).replace(tzinfo=None)
        fallback = now_local_naive.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
        if fallback <= now_local_naive:
            fallback += timedelta(days=1)
        return user_tz.localize(fallback).astimezone(timezone.utc)

    async def _execute_reminder(
        self, reminder_id: int, is_nagging_execution: bool = False, is_snooze_execution: bool = False,
        *, cycle_due_ts: Optional[int] = None, snooze_origin: bool = False,
    ) -> None:
        """Fetch reminder from DB, send notification, handle recurrence and nagging.

        A snooze execution (B-11) re-sends a postponed occurrence of a
        recurring reminder: like a nag it never advances the series
        (execution_time/last_fired_at/habit cycle stay as they are), but it
        starts a fresh nag chain like a main fire."""
        logger.info(
            "Executing reminder %s (nagging=%s, snooze=%s).", reminder_id, is_nagging_execution, is_snooze_execution
        )
        is_followup = is_nagging_execution or is_snooze_execution

        async with self.session_pool() as session:
            scheduled_main_job = False
            scheduled_nagging_job = False
            try:
                result = await session.execute(select(Reminder).where(Reminder.id == reminder_id))
                reminder = result.scalar_one_or_none()

                if not reminder:
                    logger.warning("Reminder %s not found — skipping.", reminder_id)
                    return

                if reminder.status == "completed":
                    logger.info("Reminder %s already completed — skipping.", reminder_id)
                    return
                if reminder.pending_delete_at is not None:
                    # 4: the delete handler removes this job on tap, but a
                    # job already fetched from the jobstore, or one racing
                    # with the delete, can still reach here while the row
                    # sits in its undo window — don't notify, reschedule, or
                    # nag on a reminder the user is about to (or already
                    # did) delete.
                    logger.info("Reminder %s pending delete — skipping.", reminder_id)
                    return
                snooze_at = getattr(reminder, "snoozed_until", None)
                if is_snooze_execution and snooze_at is None:
                    logger.info("Snooze of reminder %s was cancelled (done/edited) — skipping.", reminder_id)
                    return
                if is_snooze_execution:
                    persisted_cycle = await ReminderDAO(session).get_snooze_cycle(reminder) if is_habit_like(reminder) else None
                    if persisted_cycle is not None:
                        if cycle_due_ts is not None and cycle_due_ts != persisted_cycle:
                            logger.info("Ignoring replaced snooze for reminder %s.", reminder_id)
                            return
                        cycle_due_ts = persisted_cycle
                    series_marks = (
                        (reminder.execution_time, reminder.execution_time),
                        (getattr(reminder, "last_fired_at", None), getattr(reminder, "habit_active_due_at", None)),
                    )
                    if any(
                        mark is not None and abs(mark - snooze_at) < _SNOOZE_MERGE_WINDOW
                        and (cycle_due_ts is None or due is not None and int(to_utc_aware(due).timestamp()) == cycle_due_ts)
                        for mark, due in series_marks
                    ):
                        reminder.snoozed_until = None
                        await session.commit()
                        logger.info("Snooze of reminder %s coincides with the series occurrence — merged.", reminder_id)
                        return
                if (reminder.is_recurring and reminder.rrule_string and not is_followup
                        and getattr(reminder, "completed_for_execution_time", None) is not None
                        and reminder.completed_for_execution_time == reminder.execution_time):
                    user = await UserDAO(session).get_by_id(reminder.user_id)
                    if user is None or user.bot_blocked_at is not None:
                        return
                    next_run = next_occurrence_utc(reminder.rrule_string, reminder.rrule_dtstart or reminder.execution_time,
                                                   user.timezone, reminder.execution_time)
                    if next_run is not None:
                        if is_habit_like(reminder):
                            reminder.habit_active_due_at = reminder.execution_time
                        reminder.execution_time = next_run
                        reminder.completed_for_execution_time = None
                        await session.commit()
                        self.schedule_reminder(reminder.id,to_utc_aware(next_run),is_nagging=reminder.is_nagging)
                        sync_pre_reminder(self, reminder)
                    return
                if is_nagging_execution and not reminder.is_nagging:
                    logger.info("Skipping stale nagging execution for reminder %s (nagging disabled).", reminder_id)
                    return
                max_nag_repeats = max(0, int(reminder.nagging_max_repeats or 0))
                sent_nags = max(0, int(reminder.nagging_sent_count or 0))
                if is_nagging_execution and sent_nags >= max_nag_repeats:
                    logger.info("Skipping stale nagging execution for reminder %s (limit reached).", reminder_id)
                    return
                active_due = getattr(reminder, "habit_active_due_at", None)
                historical = (
                    is_followup and cycle_due_ts is not None and active_due is not None
                    and cycle_due_ts < int(to_utc_aware(active_due).timestamp())
                )
                if historical and is_nagging_execution:
                    return

                user_dao = UserDAO(session)
                user = await user_dao.get_by_id(reminder.user_id)
                if not user:
                    logger.warning("User %s not found for reminder %s.", reminder.user_id, reminder_id)
                    return

                now_utc = datetime.now(timezone.utc)
                if reminder.is_fluid_habit and reminder.fluid_last_completed_date == datetime.now(resolve_timezone(user.timezone)).date().isoformat():
                    return
                # "Habits wake me" must cover fluid habits too: is_habit_like()
                # excludes them by design (streak accounting), so they are
                # added here explicitly.
                is_habit_for_quiet = is_habit_like(reminder) or bool(reminder.is_fluid_habit)
                if self._is_quiet_hours_now(user, now_utc, is_habit=is_habit_for_quiet):
                    resume_utc = self._next_quiet_end_utc(user, now_utc, is_habit=is_habit_for_quiet)
                    self._schedule_execution(
                        reminder_id, resume_utc, is_nagging_execution, is_snooze_execution, cycle_due_ts=cycle_due_ts,
                        snooze_origin=snooze_origin,
                    )
                    logger.info(
                        "Reminder %s deferred due to quiet hours. New run at %s (nagging=%s).",
                        reminder_id,
                        resume_utc,
                        is_nagging_execution,
                    )
                    return

                if is_paused(reminder, now_utc.replace(tzinfo=None)):
                    # Step 13: a paused habit sends nothing. A nagging
                    # follow-up just ends here; the main job jumps straight
                    # to the first occurrence at/after the pause end, so
                    # nothing inside the pause is replayed afterwards.
                    if is_snooze_execution:
                        reminder.snoozed_until = None
                        await session.commit()
                    elif not is_nagging_execution:
                        resume_naive = first_occurrence_at_or_after(reminder, user.timezone, reminder.paused_until)
                        reminder.execution_time = resume_naive
                        await session.commit()
                        self.schedule_reminder(reminder.id, to_utc_aware(resume_naive), is_nagging=reminder.is_nagging)
                        sync_pre_reminder(self, reminder)
                    logger.info("Reminder %s is paused until %s — not notifying.", reminder_id, reminder.paused_until)
                    return

                now_utc_naive = datetime.now(timezone.utc).replace(tzinfo=None)
                if is_habit_like(reminder):
                    if not is_followup:
                        prev_due = reminder.habit_active_due_at
                        if (
                            prev_due is not None
                            and reminder.habit_last_completed_due_at != prev_due
                            and now_utc_naive >= (prev_due + timedelta(hours=24))
                        ):
                            reminder.habit_streak_current = 0

                        current_due = reminder.execution_time
                        if current_due.tzinfo is not None:
                            current_due = current_due.astimezone(timezone.utc).replace(tzinfo=None)
                        # Only adopt execution_time as the active cycle when it
                        # hasn't already been advanced to the NEXT cycle. A
                        # snooze re-fire runs after the original on-time fire
                        # already pushed execution_time forward (see "Recurring
                        # reschedule" below) — overwriting active_due here would
                        # credit the snoozed Done to tomorrow's cycle instead of
                        # today's, and leave today's cycle permanently unclaimed.
                        if current_due <= now_utc_naive + timedelta(minutes=5):
                            reminder.habit_active_due_at = current_due
                    if cycle_due_ts is None:
                        active_due = reminder.habit_active_due_at or reminder.execution_time
                        cycle_due_ts = int(to_utc_aware(active_due).timestamp())

                l10n = get_l10n(user.language)
                is_habit_or_fluid = is_habit_like(reminder) or reminder.is_fluid_habit
                button_cycle_ts = cycle_due_ts
                if is_completion_based(reminder) and not is_habit_or_fluid:
                    # Answering moves the schedule, so an old notification's
                    # buttons must not answer for a later occurrence.
                    button_cycle_ts = int(to_utc_aware(reminder.execution_time).timestamp())
                keyboard = get_task_done_keyboard(
                    reminder.id,
                    l10n,
                    cycle_due_ts=button_cycle_ts,
                    show_not_today=is_habit_or_fluid,
                    show_not_done=not is_habit_or_fluid,
                    is_recurring=bool(reminder.is_recurring),
                    snooze_origin=is_snooze_execution or snooze_origin,
                    show_focus=not is_habit_or_fluid,
                )
                if historical:
                    sent_message, send_outcome, retry_after_seconds = await self._send_telegram_message(
                        reminder.user_id,
                        reminder.reminder_text,
                        l10n,
                        keyboard,
                        media_file_id=getattr(reminder, "media_file_id", None),
                        media_type=getattr(reminder, "media_type", None),
                    )
                else:
                    send_outcome, retry_after_seconds, sent_message = await self._send_or_replace_nag_message(
                        reminder=reminder, l10n=l10n, keyboard=keyboard, is_nagging_execution=is_nagging_execution,
                    )
                if send_outcome == "ok":
                    _remember_last_reminder(user, sent_message, keyboard, now_utc_naive)
                # Only a confirmed "user blocked the bot" counts toward the
                # strike limit. A transient network/bad-request error must
                # NOT reset an existing streak of forbidden strikes — a user
                # who has blocked the bot doesn't stop being blocked just
                # because one delivery attempt happened to hit an unrelated
                # error instead of TelegramForbiddenError.
                if send_outcome == "forbidden":
                    reminder.forbidden_strikes = int(reminder.forbidden_strikes or 0) + 1
                    # 2.7: safety net for a missed/delayed my_chat_member
                    # update — a confirmed Forbidden here is unambiguous
                    # proof the user has blocked the bot, so mark it now
                    # rather than waiting on an update that may never
                    # arrive (Telegram doesn't guarantee my_chat_member
                    # delivery the way it does for ordinary messages).
                    if getattr(user, "bot_blocked_at", None) is None:
                        user.bot_blocked_at = now_utc.replace(tzinfo=None)
                elif send_outcome == "ok":
                    reminder.forbidden_strikes = 0
                gave_up = reminder.forbidden_strikes >= FORBIDDEN_STRIKES_LIMIT
                if gave_up:
                    logger.warning(
                        "Reminder %s: %s consecutive blocked sends — giving up on rescheduling.",
                        reminder_id,
                        reminder.forbidden_strikes,
                    )
                    self.remove_reminder_job(reminder_id)
                    self.remove_nagging_job(reminder_id)

                if send_outcome in ("retryable_error", "permanent_error"):
                    # NOT delivered — do not advance any state as though it
                    # had been: last_fired_at stays unset (so a restart's
                    # reconcile_jobs_with_db still sees this cycle as
                    # undelivered), recurrence doesn't move to the next
                    # occurrence, and this doesn't count as a sent nag. Retry
                    # with backoff instead, unless the strike limit above
                    # already gave up on this reminder entirely.
                    reminder.send_retry_count = int(reminder.send_retry_count or 0) + 1
                    if not gave_up:
                        self._schedule_send_retry(
                            reminder_id,
                            reminder.send_retry_count,
                            is_nagging_execution,
                            min_delay_seconds=retry_after_seconds,
                            is_snooze_execution=is_snooze_execution,
                            cycle_due_ts=cycle_due_ts if is_followup else None,
                            snooze_origin=snooze_origin,
                        )
                    await session.commit()
                    return

                # Delivered (or the user has blocked the bot, which the
                # strike mechanism above already accounts for) — this cycle
                # is handled, reset the retry counter and advance state.
                if not historical:
                    reminder.send_retry_count = 0
                merged_snooze = False
                if is_snooze_execution:
                    reminder.snoozed_until = None
                elif (
                    not is_followup
                    and snooze_at is not None
                    and abs(snooze_at - reminder.execution_time) < _SNOOZE_MERGE_WINDOW
                ):
                    pending_cycle = await ReminderDAO(session).get_snooze_cycle(reminder) if is_habit_like(reminder) else None
                    if pending_cycle is None:
                        pending_cycle = self.get_snooze_cycle_due_ts(reminder_id)
                    if pending_cycle is None or pending_cycle == cycle_due_ts:
                        reminder.snoozed_until = None
                        merged_snooze = True
                if not is_followup:
                    reminder.last_fired_at = now_utc_naive

                if is_nagging_execution:
                    reminder.nagging_sent_count = sent_nags + 1
                elif not historical:
                    # New reminder cycle starts with zero sent nagging follow-ups.
                    reminder.nagging_sent_count = 0

                # Recurring reschedule (completion-based reminders stay at their
                # current execution_time until the user actually marks them done).
                if (
                    not gave_up
                    and not is_followup
                    and reminder.is_recurring
                    and reminder.rrule_string
                    and not getattr(reminder, "repeat_after_completion", False)
                ):
                    try:
                        next_run_utc_naive = next_occurrence_utc(
                            reminder.rrule_string,
                            getattr(reminder, "rrule_dtstart", None) or reminder.execution_time,  # A-02
                            user.timezone,
                            now_utc_naive,
                        )
                        if next_run_utc_naive:
                            reminder.execution_time = next_run_utc_naive
                            reminder.pre_reminded_for_time = None
                            self.schedule_reminder(
                                reminder_id,
                                to_utc_aware(next_run_utc_naive),
                                is_nagging=reminder.is_nagging,
                            )
                            sync_pre_reminder(self, reminder)
                            scheduled_main_job = True
                            logger.info("Rescheduled recurring reminder %s → %s.", reminder_id, next_run_utc_naive)
                        else:
                            logger.info("Recurring reminder %s has no future occurrences.", reminder_id)
                    except (ValueError, TypeError) as e:
                        logger.error("Invalid rrule for reminder %s: %s — disabling recurrence.", reminder_id, e)
                        reminder.is_recurring = False
                        reminder.rrule_string = None
                        reminder.rrule_dtstart = None
                # Nagging reschedule with per-reminder max repeats.
                sent_nags = max(0, int(reminder.nagging_sent_count or 0))
                if not historical and not gave_up and reminder.is_nagging and reminder.status != "completed" and sent_nags < max_nag_repeats:
                    tz = reminder.execution_time.tzinfo or timezone.utc
                    next_nag = datetime.now(tz) + timedelta(minutes=NAGGING_INTERVAL_MINUTES)
                    self._schedule_execution(
                        reminder_id, next_nag, True, False, cycle_due_ts=cycle_due_ts,
                        snooze_origin=is_snooze_execution or snooze_origin,
                    )
                    scheduled_nagging_job = True
                    logger.info("Scheduled nagging for reminder %s at %s.", reminder_id, next_nag)
                elif not historical and reminder.is_nagging and reminder.status != "completed":
                    logger.info(
                        "Nagging limit reached for reminder %s (%s/%s); not scheduling more follow-ups.",
                        reminder_id,
                        sent_nags,
                        max_nag_repeats,
                    )

                await session.commit()
                if merged_snooze:
                    self.remove_snooze_job(reminder_id, cycle_due_ts=cycle_due_ts)

            except Exception as e:
                await session.rollback()
                # Critical: if DB state was rolled back, also remove newly created jobs
                # to keep scheduler and DB state consistent.
                if scheduled_main_job:
                    try:
                        self.scheduler.remove_job(str(reminder_id))
                    except JobLookupError:
                        pass
                if scheduled_nagging_job:
                    self.remove_nagging_job(reminder_id)
                logger.error("Error executing reminder %s: %s", reminder_id, e, exc_info=True)
                raise

    async def _send_media_message(
        self,
        user_id: int,
        media_file_id: str,
        media_type: str,
        caption: Optional[str],
        reply_markup=None,
    ):
        """Send an attached Telegram media item with caption + optional keyboard."""
        if media_type == "photo":
            return await self.bot.send_photo(
                chat_id=user_id, photo=media_file_id, caption=caption, reply_markup=reply_markup, parse_mode=None,
            )
        if media_type == "document":
            return await self.bot.send_document(
                chat_id=user_id, document=media_file_id, caption=caption, reply_markup=reply_markup, parse_mode=None,
            )
        if media_type == "video":
            return await self.bot.send_video(
                chat_id=user_id, video=media_file_id, caption=caption, reply_markup=reply_markup, parse_mode=None,
            )
        if media_type == "audio":
            return await self.bot.send_audio(
                chat_id=user_id, audio=media_file_id, caption=caption, reply_markup=reply_markup, parse_mode=None,
            )
        if media_type == "voice":
            return await self.bot.send_voice(
                chat_id=user_id, voice=media_file_id, caption=caption, reply_markup=reply_markup, parse_mode=None,
            )
        return None

    async def _send_telegram_message(
        self,
        user_id: int,
        text: str,
        l10n: dict,
        reply_markup=None,
        *,
        media_file_id: Optional[str] = None,
        media_type: Optional[str] = None,
    ):
        """Send a reminder notification, suppressing bot-blocked and bad-request errors.

        Returns a (message, outcome, retry_after_seconds) tuple: message is
        the Telegram Message object on success (otherwise None); outcome is
        one of:
          "ok"               — delivered successfully.
          "forbidden"        — the user has blocked the bot.
          "permanent_error"  — Telegram rejected this specific payload (bad
                                request) even after retrying without the
                                keyboard — retrying the identical payload
                                again would fail the same way.
          "retryable_error"  — some other failure (timeout, network, flood
                                control, ...) that may well succeed if
                                retried.
        retry_after_seconds is only ever set (to Telegram's own reported
        cooldown) alongside "retryable_error" from a TelegramRetryAfter —
        None in every other case. 2.8: without honoring it, a retry fired
        on the caller's own fixed backoff can land BEFORE the flood-control
        window Telegram itself imposed has even elapsed, failing the exact
        same way again.
        Neither error outcome is the user's fault, so callers must not treat
        them the same as "forbidden" (see forbidden_strikes), and must not
        treat them as delivered (see last_fired_at).
        """
        full_text = f"{l10n['reminder_prefix']}{text}"
        if media_file_id and media_type and len(full_text) > TELEGRAM_CAPTION_LIMIT:
            # Too long for a caption: the text goes first, with the buttons,
            # and the attachment follows as a message of its own.
            result = await self._send_telegram_message(user_id, text, l10n, reply_markup)
            if result[1] == "ok":
                try:
                    await self._send_media_message(user_id, media_file_id, media_type, None)
                except Exception as e:
                    logger.warning("Attachment for %s not delivered after its text: %s", user_id, e)
            return result
        if media_file_id and media_type:
            try:
                media_msg = await self._send_media_message(
                    user_id, media_file_id, media_type, full_text, reply_markup=reply_markup,
                )
                if media_msg is not None:
                    return media_msg, "ok", None
            except TelegramForbiddenError:
                logger.warning("User %s has blocked the bot.", user_id)
                return None, "forbidden", None
            except TelegramRetryAfter as e:
                logger.warning("Flood control sending media to %s: retry after %ss.", user_id, e.retry_after)
                return None, "retryable_error", e.retry_after
            except TelegramBadRequest as e:
                logger.warning(
                    "Bad request sending %s media to %s (%s) — falling back to text message.",
                    media_type, user_id, e,
                )
            except Exception as e:
                logger.error("Failed to send media to %s: %s", user_id, e, exc_info=True)
                return None, "retryable_error", None

        try:
            message = await self.bot.send_message(
                chat_id=user_id,
                text=full_text,
                reply_markup=reply_markup,
                parse_mode=None,
            )
            return message, "ok", None
        except TelegramForbiddenError:
            logger.warning("User %s has blocked the bot.", user_id)
            return None, "forbidden", None
        except TelegramRetryAfter as e:
            logger.warning("Flood control sending to %s: retry after %ss.", user_id, e.retry_after)
            return None, "retryable_error", e.retry_after
        except TelegramBadRequest as e:
            logger.error("Bad request sending to %s: %s — retrying without keyboard.", user_id, e)
            try:
                message = await self.bot.send_message(
                    chat_id=user_id,
                    text=full_text,
                    parse_mode=None,
                )
                return message, "ok", None
            except TelegramRetryAfter as retry_e:
                logger.warning(
                    "Flood control on keyboard-less retry to %s: retry after %ss.", user_id, retry_e.retry_after
                )
                return None, "retryable_error", retry_e.retry_after
            except Exception as retry_e:
                logger.error("Retry without keyboard also failed for %s: %s", user_id, retry_e, exc_info=True)
                return None, "permanent_error", None
        except Exception as e:
            logger.error("Failed to send message to %s: %s", user_id, e, exc_info=True)
            return None, "retryable_error", None

    async def _delete_telegram_message(self, chat_id: int, message_id: int) -> None:
        """Best-effort Telegram message deletion helper."""
        try:
            await self.bot.delete_message(chat_id=chat_id, message_id=message_id)
        except TelegramForbiddenError:
            logger.warning("Cannot delete nag message %s in chat %s: bot blocked/forbidden.", message_id, chat_id)
        except TelegramBadRequest as e:
            logger.debug("Cannot delete nag message %s in chat %s: %s", message_id, chat_id, e)
        except Exception as e:
            logger.error(
                "Unexpected error deleting nag message %s in chat %s: %s",
                message_id,
                chat_id,
                e,
                exc_info=True,
            )

    @staticmethod
    def _clear_nag_tracking(reminder: Reminder) -> None:
        reminder.last_nag_chat_id = None
        reminder.last_nag_message_id = None

    async def _send_or_replace_nag_message(
        self,
        *,
        reminder: Reminder,
        l10n: dict,
        keyboard,
        is_nagging_execution: bool,
    ) -> tuple[str, Optional[int]]:
        """For nagging reminders, keep only one active reminder message visible.

        Returns (outcome, retry_after_seconds, sent_message) — see
        _send_telegram_message.
        """
        if (
            is_nagging_execution
            and reminder.last_nag_chat_id is not None
            and reminder.last_nag_message_id is not None
        ):
            await self._delete_telegram_message(
                chat_id=int(reminder.last_nag_chat_id),
                message_id=int(reminder.last_nag_message_id),
            )

        text = reminder.reminder_text
        if is_nagging_execution and getattr(reminder, "nagging_max_repeats", None):
            # U-05 (2026-11-04 audit): say which follow-up this is, so the
            # user knows how many more are coming.
            total = max(0, int(getattr(reminder, "nagging_max_repeats", 0) or 0))
            current = min(total, max(0, int(getattr(reminder, "nagging_sent_count", 0) or 0)) + 1)
            text = f"{text}\n\n{l10n['nag_counter'].format(n=current, max=total)}"
        media_file_id = getattr(reminder, "media_file_id", None)
        if is_nagging_execution and len(l10n["reminder_prefix"]) + len(text) > TELEGRAM_CAPTION_LIMIT:
            # The attachment came as a separate message with the first signal
            # and is still in the chat; a repeat only replaces the text.
            media_file_id = None
        sent_message, outcome, retry_after = await self._send_telegram_message(
            reminder.user_id,
            text,
            l10n,
            keyboard,
            media_file_id=media_file_id,
            media_type=getattr(reminder, "media_type", None),
        )

        if not reminder.is_nagging:
            self._clear_nag_tracking(reminder)
            return outcome, retry_after, sent_message

        if sent_message is not None:
            reminder.last_nag_chat_id = int(sent_message.chat.id)
            reminder.last_nag_message_id = int(sent_message.message_id)

        return outcome, retry_after, sent_message

    async def _execute_pre_reminder(self, reminder_id: int) -> None:
        """Send an advance-notice ping before the reminder's main execution_time."""
        async with self.session_pool() as session:
            result = await session.execute(select(Reminder).where(Reminder.id == reminder_id))
            reminder = result.scalar_one_or_none()
            if not reminder or reminder.status == "completed" or reminder.pending_delete_at is not None:
                return
            minutes = int(getattr(reminder, "remind_before_minutes", 0) or 0)
            if minutes <= 0:
                return
            if getattr(reminder, "pre_reminded_for_time", None) == reminder.execution_time:
                return
            if (
                reminder.is_recurring
                and getattr(reminder, "completed_for_execution_time", None) == reminder.execution_time
            ):
                return
            now_utc = datetime.now(timezone.utc)
            now_utc_naive = now_utc.replace(tzinfo=None)
            if is_paused(reminder, now_utc_naive):
                return
            time_left = to_utc_aware(reminder.execution_time) - now_utc
            if time_left <= timedelta(0):
                return
            if time_left > timedelta(minutes=minutes) + _PRE_REMINDER_TOLERANCE:
                # The reminder was moved after this job was set.
                sync_pre_reminder(self, reminder)
                return

            user = await UserDAO(session).get_by_id(reminder.user_id)
            if not user or user.bot_blocked_at is not None:
                return
            is_habit_for_quiet = is_habit_like(reminder) or bool(reminder.is_fluid_habit)
            if self._is_quiet_hours_now(user, now_utc, is_habit=is_habit_for_quiet):
                resume_utc = self._next_quiet_end_utc(user, now_utc, is_habit=is_habit_for_quiet)
                if resume_utc < to_utc_aware(reminder.execution_time):
                    # A late notice still helps; the text names the due time.
                    self.scheduler.add_job(
                        execute_pre_reminder_job, "date", run_date=resume_utc, args=[reminder_id],
                        id=f"pre_{reminder_id}", replace_existing=True,
                    )
                return
            minutes = max(1, min(minutes, round(time_left.total_seconds() / 60)))

            l10n = get_l10n(user.language)
            when_str = format_time(reminder.execution_time, user.timezone, user.show_utc_offset, "%H:%M")
            notice_text = l10n["pre_reminder_notice"].format(
                minutes=minutes,
                time=when_str,
                text=reminder.reminder_text,
            )
            keyboard = get_pre_reminder_notice_keyboard(
                reminder.id,
                l10n,
                cycle_due_ts=(
                    int(to_utc_aware(reminder.execution_time).timestamp()) if reminder.is_recurring else None
                ),
            )
            try:
                await self.bot.send_message(
                    chat_id=reminder.user_id,
                    text=notice_text,
                    reply_markup=keyboard,
                    parse_mode=None,
                )
            except TelegramForbiddenError:
                reminder.forbidden_strikes = int(reminder.forbidden_strikes or 0) + 1
                if getattr(user, "bot_blocked_at", None) is None:
                    user.bot_blocked_at = now_utc_naive
                await session.commit()
                return
            except TelegramBadRequest as e:
                logger.error("Pre-reminder for %s rejected by Telegram: %s", reminder_id, e)
                return
            except Exception as e:
                logger.error("Failed to send pre-reminder for %s: %s", reminder_id, e, exc_info=True)
                self.schedule_pre_reminder_retry(reminder_id)
                return

            self._crash_retry_counts.pop(f"pre_{reminder_id}", None)
            reminder.pre_reminded_for_time = reminder.execution_time
            await session.commit()

    async def _execute_focus_timer(
        self, user_id: int, reminder_id: int, duration_minutes: int,
        *, cycle_due_ts: Optional[int] = None, paused_nag: Optional[dict] = None,
    ) -> None:
        """Notify the user that their focus session for *reminder_id* finished."""
        async with self.session_pool() as session:
            result = await session.execute(select(Reminder).where(Reminder.id == reminder_id))
            reminder = result.scalar_one_or_none()
            if (
                not reminder
                or reminder.user_id != user_id
                or reminder.status == "completed"
                or reminder.pending_delete_at is not None
            ):
                return
            user = await UserDAO(session).get_by_id(user_id)
            if not user or user.bot_blocked_at is not None:
                return

            self._resume_paused_nag(reminder, paused_nag)
            l10n = get_l10n(user.language)
            text = l10n["focus_finished"].format(
                minutes=duration_minutes,
                text=reminder.reminder_text,
            )
            keyboard = get_focus_finished_keyboard(reminder.id, l10n, cycle_due_ts=cycle_due_ts)
            try:
                await self.bot.send_message(
                    chat_id=user_id,
                    text=text,
                    reply_markup=keyboard,
                    parse_mode=None,
                )
            except TelegramForbiddenError:
                if getattr(user, "bot_blocked_at", None) is None:
                    user.bot_blocked_at = datetime.now(timezone.utc).replace(tzinfo=None)
                    await session.commit()
            except Exception as e:
                logger.error("Failed to send focus-finished notice for reminder %s: %s", reminder_id, e, exc_info=True)
