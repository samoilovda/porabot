"""Shared state, constants, and helpers for the bot.handlers.reminders_*
family of modules (4.1: split out of the original 2300-line
bot/handlers/reminders.py — see that file's module docstring for why).

Nothing in this module registers a handler or owns a Router; it exists so
reminders_wizard/repeat/listing/completion/snooze.py — and bot/handlers/
habits.py, bot/handlers/menu.py, bot/__main__.py, which import a few of
these directly — share one copy of this state instead of each
reimplementing it.
"""

import asyncio
import logging
import random
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from bot.database.dao.errors import user_message
from bot.database.dao.reminder import ReminderDAO
from bot.database.models import Reminder, User, is_habit_like
from bot.keyboards.inline import (
    get_parse_confirmation_keyboard,
    get_repeat_builder_keyboard,
    get_saved_task_keyboard,
    get_time_selection_keyboard,
)
from bot.lexicon import ALL_MENU_BUTTON_TEXTS
from bot.services.scheduler import SchedulerService
from bot.states.reminder import ReminderWizard
from bot.utils.markdown import escape_markdown, escape_markdown_v2
from bot.utils.tags import extract_tags_and_priority
from bot.utils.telegram import safe_edit_text
from bot.utils.time_ext import (
    format_time,
    next_occurrence_after_completion_utc,
    next_occurrence_utc,
    to_utc_aware,
    to_utc_naive,
)

logger = logging.getLogger(__name__)

# asyncio.Task registry for auto-removing inline keyboards after 5 s
active_auto_delete_tasks: dict[tuple[int, int], asyncio.Task] = {}

# B-12: seconds a deleted reminder stays restorable. 5s was shorter than it
# takes to notice a mis-tap, while the task list keeps its Undo button
# until the next redraw — so most Undo taps landed "too late".
_UNDO_DELETE_WINDOW = 30

_MENU_TEXTS = ALL_MENU_BUTTON_TEXTS
_MAX_INPUT = 3000
_NAG_LIMIT_MIN = 0
_NAG_LIMIT_MAX = 20
_COMPLETED_HISTORY_DAYS = 7
# 1.5: caps the "recently completed" screen's item count — see limit_items'
# module docstring (bot/utils/pagination.py) for why this is needed at all.
_COMPLETED_HISTORY_LIMIT = 20
_PARSE_CONFIDENCE_THRESHOLD = 0.7
_TELEGRAM_CAPTION_LIMIT = 1024


def _extract_media(message: Any, l10n: dict[str, Any]) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Return (file_id, media_type, default_label) for supported attachments,
    or (None, None, None) for plain text / unsupported message kinds."""
    photo = getattr(message, "photo", None)
    if photo:
        best = photo[-1] if isinstance(photo, (list, tuple)) else photo
        file_id = getattr(best, "file_id", None)
        if file_id:
            return file_id, "photo", l10n.get("media_label_photo", "📷 Photo")

    document = getattr(message, "document", None)
    if document is not None and getattr(document, "file_id", None):
        file_name = (getattr(document, "file_name", None) or "").strip()
        label = f"📄 {file_name}" if file_name else l10n.get("media_label_document", "📄 Document")
        return document.file_id, "document", label

    video = getattr(message, "video", None)
    if video is not None and getattr(video, "file_id", None):
        return video.file_id, "video", l10n.get("media_label_video", "🎬 Video")

    audio = getattr(message, "audio", None)
    if audio is not None and getattr(audio, "file_id", None):
        title = (getattr(audio, "title", None) or getattr(audio, "file_name", None) or "").strip()
        label = f"🎵 {title}" if title else l10n.get("media_label_audio", "🎵 Audio")
        return audio.file_id, "audio", label

    voice = getattr(message, "voice", None)
    if voice is not None and getattr(voice, "file_id", None):
        return voice.file_id, "voice", l10n.get("media_label_voice", "🎤 Voice message")

    return None, None, None


async def _edit_message_text_or_caption(
    message: Any,
    text: str,
    *,
    reply_markup: Any = None,
    parse_mode: Optional[str] = None,
) -> None:
    """Edit a notification message whether it was sent as text or as media+caption."""
    if getattr(message, "text", None) is not None or not hasattr(message, "edit_caption"):
        await message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
    else:
        caption = text if len(text) <= _TELEGRAM_CAPTION_LIMIT else text[: _TELEGRAM_CAPTION_LIMIT - 1] + "…"
        await message.edit_caption(caption=caption, reply_markup=reply_markup, parse_mode=parse_mode)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_RRULE_WEEKDAY_CODES = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
_RRULE_WEEKDAYS_SET = {"MO", "TU", "WE", "TH", "FR"}
_RRULE_WEEKEND_SET = {"SA", "SU"}


def _parse_rrule_parts(rrule_string: str) -> dict[str, str]:
    """Parse a flat RRULE string ("FREQ=DAILY;INTERVAL=2") into a dict.

    Deliberately not using dateutil.rrule here — we only need the raw
    key/value pairs for rendering and for reconstructing a new rule on top
    of an existing one, not date math.
    """
    parts: dict[str, str] = {}
    for chunk in (rrule_string or "").split(";"):
        if "=" in chunk:
            key, _, value = chunk.partition("=")
            parts[key.strip().upper()] = value.strip()
    return parts


def _rrule_end_label(rrule_string: Optional[str], l10n: dict[str, Any]) -> str:
    """Human-readable label for the COUNT=/UNTIL= end-condition of a rule."""
    if not rrule_string:
        return l10n.get("repeat_end_none", "unlimited")
    parts = _parse_rrule_parts(rrule_string)
    count = parts.get("COUNT")
    until = parts.get("UNTIL")
    if count:
        return l10n.get("repeat_end_count_label", "{count} times").format(count=count)
    if until:
        try:
            date_part = until[:8]
            d = datetime.strptime(date_part, "%Y%m%d").date()
            return l10n.get("repeat_end_until_label", "until {date}").format(date=d.strftime("%d.%m.%Y"))
        except ValueError:
            pass
    return l10n.get("repeat_end_none", "unlimited")


def _format_remind_before_label(minutes: Optional[int], l10n: dict[str, Any]) -> str:
    """Human-readable label for a pre-reminder offset in minutes."""
    val = int(minutes or 0)
    if val <= 0:
        return l10n["status_off"]
    if val == 5:
        return l10n.get("pre_opt_5m", "5 min")
    if val == 15:
        return l10n.get("pre_opt_15m", "15 min")
    if val == 30:
        return l10n.get("pre_opt_30m", "30 min")
    if val == 60:
        return l10n.get("pre_opt_1h", "1 hour")
    if val == 1440:
        return l10n.get("pre_opt_1d", "1 day")
    if val % 1440 == 0:
        return l10n.get("pre_custom_days", "{n} d").format(n=val // 1440)
    if val % 60 == 0:
        return l10n.get("pre_custom_hours", "{n} h").format(n=val // 60)
    return l10n.get("pre_custom_minutes", "{n} min").format(n=val)


def _sync_pre_reminder(scheduler_service: Any, reminder: Any, execution_time_utc: datetime) -> None:
    """Keep the ``pre_<id>`` job in sync with *reminder.remind_before_minutes*."""
    if not hasattr(scheduler_service, "schedule_pre_reminder"):
        return
    minutes = getattr(reminder, "remind_before_minutes", None)
    if minutes and int(minutes) > 0:
        scheduler_service.schedule_pre_reminder(reminder.id, to_utc_aware(execution_time_utc), int(minutes))
    elif hasattr(scheduler_service, "remove_pre_reminder_job"):
        scheduler_service.remove_pre_reminder_job(reminder.id)


def advance_after_completion_if_needed(
    reminder: Any,
    user_tz: str,
    scheduler_service: Any,
    now_utc_naive: Optional[datetime] = None,
) -> Optional[datetime]:
    """Advance a ``repeat_after_completion`` reminder relative to completion time
    and reschedule its main + pre-reminder jobs. Returns the new naive-UTC
    ``execution_time``, or None when not applicable."""
    if not (
        getattr(reminder, "is_recurring", False)
        and getattr(reminder, "rrule_string", None)
        and getattr(reminder, "repeat_after_completion", False)
    ):
        return None
    completed_at = now_utc_naive or datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        next_run = next_occurrence_after_completion_utc(
            reminder.rrule_string,
            reminder.execution_time,
            user_tz,
            completed_at,
        )
    except (ValueError, TypeError) as e:
        logger.error("Invalid rrule on completion-based advance for reminder %s: %s", reminder.id, e)
        return None
    if not next_run:
        reminder.status = "completed"
        reminder.completed_for_execution_time = reminder.execution_time
        return None
    reminder.status = "pending"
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
    reminder.completed_at = completed_at
    scheduler_service.schedule_reminder(
        reminder.id,
        to_utc_aware(next_run),
        is_nagging=bool(reminder.is_nagging),
    )
    _sync_pre_reminder(scheduler_service, reminder, next_run)
    return next_run


def _rrule_text(reminder, l10n: dict[str, Any]) -> str:
    """Return a human-readable recurrence label for arbitrary RRULE strings.

    Recognizes every shape the 3.1 repeat builder can produce: every-N-days,
    specific weekdays, weekdays/weekend presets, monthly-by-day, last-weekday-
    of-month, plus a COUNT=/UNTIL= end-condition suffix — not just the four
    canned patterns the old cycling button offered.
    """
    if not reminder.is_recurring or not reminder.rrule_string:
        return l10n["repeat_none"]

    rrule_string = reminder.rrule_string
    parts = _parse_rrule_parts(rrule_string)
    freq = parts.get("FREQ", "")
    try:
        interval = max(1, int(parts.get("INTERVAL", "1") or 1))
    except ValueError:
        interval = 1
    byday = parts.get("BYDAY")
    bymonthday = parts.get("BYMONTHDAY")
    bysetpos = parts.get("BYSETPOS")

    if freq == "DAILY":
        base = l10n["repeat_day"] if interval == 1 else l10n.get("repeat_every_n_days", "Every {n} days").format(n=interval)
    elif freq == "WEEKLY":
        if byday:
            days = {d.strip() for d in byday.split(",") if d.strip()}
            if days == _RRULE_WEEKDAYS_SET:
                base = l10n["repeat_weekdays"]
            elif days == _RRULE_WEEKEND_SET:
                base = l10n.get("repeat_weekend", "Weekend")
            else:
                names = l10n.get("weekday_names") or ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
                ordered = [c for c in _RRULE_WEEKDAY_CODES if c in days]
                base = ", ".join(
                    names[_RRULE_WEEKDAY_CODES.index(c)] for c in ordered if _RRULE_WEEKDAY_CODES.index(c) < len(names)
                ) or l10n["repeat_week"]
        else:
            base = l10n["repeat_week"] if interval == 1 else l10n.get("repeat_every_n_weeks", "Every {n} weeks").format(n=interval)
    elif freq == "MONTHLY":
        if bysetpos == "-1" and byday:
            base = l10n.get("repeat_last_weekday", "Last workday of the month")
        elif bymonthday:
            base = l10n.get("repeat_monthly_day", "Day {day} of the month").format(day=bymonthday)
        else:
            base = l10n.get("repeat_month", "Monthly")
    else:
        base = l10n["repeat_none"]

    end_label = _rrule_end_label(rrule_string, l10n)
    if end_label != l10n.get("repeat_end_none", "unlimited"):
        base = f"{base} · {end_label}"
    if getattr(reminder, "repeat_after_completion", False):
        base = f"{base} · {l10n.get('repeat_mode_after_done', 'after completion')}"
    return base


def _rrule_base_key(rrule_string: Optional[str]) -> tuple:
    """*rrule_string* with COUNT=/UNTIL= stripped, as a hashable key — two
    rrule strings that only differ by their end-condition compare equal.
    Used by _apply_repeat_change (A-02) to tell "the user picked a new base
    pattern" (reset the series anchor) apart from "the user only changed
    when this same pattern stops" (keep counting COUNT= from where the
    series actually started)."""
    parts = _parse_rrule_parts(rrule_string or "")
    parts.pop("COUNT", None)
    parts.pop("UNTIL", None)
    return tuple(sorted(parts.items()))


async def _apply_repeat_change(
    reminder,
    user: User,
    scheduler_service: SchedulerService,
    reminder_dao: ReminderDAO,
    is_recurring: bool,
    rrule_string: Optional[str],
) -> bool:
    """Persist a new repeat rule and reschedule. Returns False (and rolls
    back) if scheduling OR the commit fails — the single choke point every
    rrb_* repeat-builder callback in reminders_repeat.py goes through via
    _apply_and_refresh, so fixing commit-before-reply here covers all of
    them at once (2.2)."""
    # A-02: reset the series anchor (rrule_dtstart) only when the BASE
    # pattern actually changes (including off->on) — an end-condition-only
    # tweak (rrb_endcount_/rrb_enduntil_/rrb_endnone_, which strip and
    # rebuild on top of the existing base via _strip_end_condition) must
    # keep counting COUNT= from the series' true start, not restart it from
    # "now" on every such tweak.
    old_base = _rrule_base_key(reminder.rrule_string) if reminder.is_recurring else None
    new_base = _rrule_base_key(rrule_string) if is_recurring else None
    reminder.is_recurring = is_recurring
    reminder.rrule_string = rrule_string
    reminder.snoozed_until = None  # a changed rule replaces the series: drop a postponed occurrence
    if not is_recurring:
        reminder.rrule_dtstart = None
        reminder.repeat_after_completion = False
    elif getattr(reminder, "rrule_dtstart", None) is None or old_base != new_base:
        reminder.rrule_dtstart = reminder.execution_time
    await reminder_dao.session.flush()
    try:
        _reschedule_current_execution(reminder, user, scheduler_service)
    except Exception:
        await reminder_dao.session.rollback()
        return False

    # 2.2: commit BEFORE the caller re-renders the repeat-builder screen —
    # see _save_and_show_edit's comment for why an implicit commit failing
    # after the job was already (re)scheduled above would otherwise
    # mislead the user.
    try:
        await reminder_dao.session.commit()
    except Exception as e:
        logger.error("Failed to commit repeat change for reminder %s: %s", reminder.id, e, exc_info=True)
        await reminder_dao.session.rollback()
        try:
            # is_recurring/rrule_string are back to their pre-change values
            # after rollback + refresh — re-running the exact same
            # reschedule call with those reverted values is what puts the
            # job back in sync.
            await reminder_dao.session.refresh(reminder)
            _reschedule_current_execution(reminder, user, scheduler_service)
        except Exception as restore_e:
            logger.error(
                "Failed to restore prior job for reminder %s after commit failure: %s",
                reminder.id, restore_e, exc_info=True,
            )
            scheduler_service.remove_reminder_job(reminder.id)
        return False
    if hasattr(scheduler_service, "remove_snooze_job"):
        scheduler_service.remove_snooze_job(reminder.id)
    return True


async def _render_repeat_builder(message: Message, reminder, l10n: dict[str, Any]) -> None:
    end_label = _rrule_end_label(reminder.rrule_string if reminder.is_recurring else None, l10n)
    title = l10n.get("repeat_builder_title", "🔁 Configure repeat:")
    current = escape_markdown(_rrule_text(reminder, l10n))
    await safe_edit_text(
        message,
        f"{title}\n`{current}`",
        reply_markup=get_repeat_builder_keyboard(
            reminder.id,
            l10n,
            end_label,
            repeat_after_completion=bool(getattr(reminder, "repeat_after_completion", False)),
        ),
    )


def _reschedule_current_execution(reminder, user: User, scheduler_service: SchedulerService) -> None:
    """(Re)schedule *reminder*'s job without firing an instant duplicate.

    Used after toggling settings (repeat/nagging) that don't change
    execution_time. If it's already in the past, advance a recurring
    reminder to its next occurrence instead of scheduling the stale
    date-job, which APScheduler would otherwise run immediately.
    """
    now = datetime.now(timezone.utc)
    run_at = to_utc_aware(reminder.execution_time)
    if run_at > now:
        scheduler_service.schedule_reminder(reminder.id, run_at, is_nagging=reminder.is_nagging)
        _sync_pre_reminder(scheduler_service, reminder, run_at)
        return

    if reminder.is_recurring and reminder.rrule_string:
        try:
            next_run_utc_naive = next_occurrence_utc(
                reminder.rrule_string,
                getattr(reminder, "rrule_dtstart", None) or reminder.execution_time,  # A-02
                user.timezone,
                now.replace(tzinfo=None),
            )
        except (ValueError, TypeError):
            next_run_utc_naive = None
        if next_run_utc_naive:
            reminder.execution_time = next_run_utc_naive
            reminder.pre_reminded_for_time = None
            scheduler_service.schedule_reminder(
                reminder.id, to_utc_aware(next_run_utc_naive), is_nagging=reminder.is_nagging
            )
            _sync_pre_reminder(scheduler_service, reminder, next_run_utc_naive)
            return

    scheduler_service.remove_reminder_job(reminder.id)


# ---------------------------------------------------------------------------
# Quick filters — step 8 (2026-09-26 audit remediation): a real, paginable
# view per filter kind, and a way for an action taken inside one (right now
# just "Done" — see callback_task_done in reminders_completion.py) to
# return to that same filtered page afterward instead of losing it.
# ---------------------------------------------------------------------------


def _parse_id_suffix(data: str, prefix: str) -> Optional[int]:
    """A-22: parse the trailing "<prefix><id>" shape most callback_data
    values in this codebase use (e.g. "del_task_42" with prefix
    "del_task_"), returning None instead of raising on a malformed value.

    callback_data is client-controlled — Telegram doesn't cryptographically
    bind it to the keyboard actually shown, so a forged or a stale value
    from an old message (edited keyboard, changed id scheme, ...) must not
    crash the handler. Before this helper existed, roughly a dozen call
    sites did a bare `int(callback.data.split(prefix)[1])` with no guard —
    an uncaught IndexError/ValueError there propagated all the way to
    bot/__main__.py's handle_dispatcher_error, which shows the user a
    generic "❌ Something went wrong" alert instead of the specific,
    already-existing "invalid_action" one every guarded call site uses.
    """
    try:
        return int(data.split(prefix)[1])
    except (IndexError, ValueError):
        return None


def _message_task_key(message: Message) -> tuple[int, int]:
    """Use chat+message id to avoid cross-chat key collisions."""
    return (message.chat.id, message.message_id)


async def _remove_keyboard_after_delay(message: Message, delay: int = 5) -> None:
    """Background task: remove an inline keyboard after *delay* seconds."""
    try:
        await asyncio.sleep(delay)
        await message.edit_reply_markup(reply_markup=None)
    except asyncio.CancelledError:
        pass
    except TelegramBadRequest:
        pass
    finally:
        active_auto_delete_tasks.pop(_message_task_key(message), None)


# NOTE: the actual hard-delete is NOT driven by an in-memory asyncio.Task
# any more — that made deletion invisible to a process restart mid-window:
# the DB row stayed a completely normal status='pending' reminder with its
# scheduler job already removed, so reconcile_jobs_with_db would create a
# fresh job for it on the next startup, resurrecting a task the user just
# deleted. Instead, `reminder.pending_delete_at` is set and committed
# synchronously (see callback_edit_delete/callback_delete_task below) —
# every query that lists, schedules, sweeps, or recovers reminders excludes
# rows with it set — and bot/services/delete_cleanup.py's minutely sweep
# hard-deletes them once the deadline passes, restart or not.


async def _soft_delete_reminder(
    reminder,
    reminder_dao: ReminderDAO,
    scheduler_service: SchedulerService,
) -> bool:
    """A-14: set pending_delete_at and commit FIRST, only remove the
    scheduler job once that's durable. Every one of this function's three
    call sites (callback_delete_task, callback_edit_delete, habits.py's
    cb_del_habit) used to do this in the opposite order — remove the job,
    THEN set pending_delete_at and commit, with no handling for that
    commit failing. A failed commit there left the reminder genuinely
    still active in the DB (pending_delete_at never actually set) while
    its job had already been torn down — it would sit with no job at all,
    silently never firing again, until the next restart's
    reconcile_jobs_with_db happened to notice and recreate one. Same
    "commit before anything externally visible" ordering this module's
    other mutating flows already follow (see _save_and_show_edit's
    comment on the same pattern).

    Returns False (and rolls back) on a commit failure — callers should
    show schedule_error and stop; nothing about the reminder or its job
    has changed at that point.
    """
    reminder.pending_delete_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(
        seconds=_UNDO_DELETE_WINDOW
    )
    reminder.snoozed_until = None  # a deleted reminder has no postponed occurrence left
    try:
        await reminder_dao.session.commit()
    except Exception as e:
        logger.error("Failed to commit soft-delete for reminder %s: %s", reminder.id, e, exc_info=True)
        await reminder_dao.session.rollback()
        return False
    scheduler_service.remove_reminder_job(reminder.id)  # also removes the snz_ job
    scheduler_service.remove_nagging_job(reminder.id)
    return True


def _reset_auto_delete(message: Message) -> None:
    """Cancel the pending keyboard-removal task for *message* (if any)."""
    task = active_auto_delete_tasks.get(_message_task_key(message))
    if task and not task.done():
        task.cancel()


def _cleanup_stale_timers() -> None:
    """Drop finished tasks from active_auto_delete_tasks.

    _remove_keyboard_after_delay already pops its own entry in a finally
    block, but a task cancelled via _reset_auto_delete before it starts
    sleeping, or one that errors before reaching the finally, can leave a
    stale reference behind. Registered as a periodic job in bot/__main__.py
    so the dict can't grow unbounded over a long-running process.
    """
    for key, task in list(active_auto_delete_tasks.items()):
        if task.done():
            active_auto_delete_tasks.pop(key, None)


def _pick_done_reply(l10n: dict[str, Any]) -> str:
    """Return a randomized done-reply phrase with compatibility fallback."""
    options = l10n.get("task_done_replies")
    if isinstance(options, list):
        normalized = [str(item) for item in options if item]
        if normalized:
            return random.choice(normalized)
    return str(l10n.get("task_done_reply", "✅ *Great\\!*"))


async def time_prompt_context(
    state: FSMContext, user: User, l10n: dict[str, Any], display_text: str,
) -> tuple[Optional[date], str]:
    """Context for RE-asking the time within the same draft.

    If the user already picked a day (``time_base_date`` in the FSM) and that
    day still has bookable slots, return ``(that date, "<ask_hour_for_date>
    note")`` so the new keyboard keeps the day. Otherwise (no day, the day is
    in the past, or today has no slots left) drop the stale value from the
    FSM and return ``(None, "")`` — the general keyboard.
    """
    from bot.keyboards.inline import base_date_has_slots

    raw = (await state.get_data()).get("time_base_date")
    if not raw:
        return None, ""
    try:
        base = date.fromisoformat(raw)
    except ValueError:
        base = None
    if base is None or not base_date_has_slots(user.timezone, base):
        await state.update_data(time_base_date=None)
        return None, ""
    note = l10n["ask_hour_for_date"].format(
        text=escape_markdown(display_text), date=_weekday_date_label(base, l10n),
    )
    return base, note


async def start_draft(state: FSMContext, *, keep_day: bool = False) -> str:
    """Begin a NEW wizard draft: a fresh random token in the FSM data.

    Time/confirm keyboards embed it (see get_time_selection_keyboard), so a
    button from an older draft's message no longer matches and is rejected."""
    draft_id = secrets.token_hex(4)
    # A day picked for an earlier draft must not leak into this one.
    if keep_day:
        await state.update_data(draft_id=draft_id)
    else:
        await state.update_data(draft_id=draft_id, time_base_date=None)
    return draft_id


async def ensure_draft(state: FSMContext) -> str:
    """Keep the current draft's token (a re-prompt for the same draft), or
    start one if the FSM data has none."""
    draft_id = (await state.get_data()).get("draft_id")
    if not draft_id:
        draft_id = await start_draft(state, keep_day=True)
    return draft_id


def active_habit_cycle_ts(reminder: Reminder) -> Optional[int]:
    if is_habit_like(reminder):
        due_at = getattr(reminder, "habit_active_due_at", None) or reminder.execution_time
        return int(to_utc_aware(due_at).timestamp())
    return None


def is_historical_habit_cycle(reminder: Reminder, cycle_due_ts: Optional[int]) -> bool:
    if cycle_due_ts is None or not is_habit_like(reminder):
        return False
    current = active_habit_cycle_ts(reminder) if reminder.is_recurring else int(to_utc_aware(reminder.execution_time).timestamp())
    return current is not None and cycle_due_ts < current


def stale_one_off_snooze(reminder: Reminder, cycle_due_ts: Optional[int]) -> bool:
    return (
        cycle_due_ts is not None and not reminder.is_recurring
        and cycle_due_ts != int(to_utc_aware(reminder.execution_time).timestamp())
    )


async def pending_snooze_matches(
    reminder: Reminder, cycle_due_ts: Optional[int], dao: ReminderDAO, scheduler: SchedulerService,
) -> bool:
    if getattr(reminder, "snoozed_until", None) is None:
        return False
    if cycle_due_ts is None:
        return True
    pending_cycle = await dao.get_snooze_cycle(reminder)
    if pending_cycle is None:
        pending_cycle = scheduler.get_snooze_cycle_due_ts(reminder.id)
    if pending_cycle is None:
        pending_cycle = active_habit_cycle_ts(reminder)
    return pending_cycle in (None, cycle_due_ts)


def series_next_line(reminder, snoozed_utc_naive, user, l10n: dict[str, Any]) -> str:
    """MarkdownV2 line "Next scheduled repeat — DD.MM HH:MM" for a snooze of a
    RECURRING reminder whose series occurrence comes BEFORE the snoozed time
    (so the user sees both). Empty string otherwise."""
    next_run = getattr(reminder, "execution_time", None)
    if not getattr(reminder, "is_recurring", False) or next_run is None or snoozed_utc_naive is None:
        return ""
    if next_run >= snoozed_utc_naive:
        return ""
    when = format_time(next_run, user.timezone, user.show_utc_offset, "%d.%m %H:%M")
    return l10n["snoozed_next_series"].format(time=escape_markdown_v2(when))


async def _handle_parsed_result(
    source_message: Message,
    state: FSMContext,
    user: User,
    l10n: dict[str, Any],
    result,
    reminder_dao: ReminderDAO,
    scheduler_service: SchedulerService,
    *,
    media_file_id: Optional[str] = None,
    media_type: Optional[str] = None,
) -> None:
    # 4.3: pull #tags and !priority out of the phrase before anything else
    # touches clean_text — everything downstream (confirmation prompt,
    # preview, stored reminder_text) should see the phrase without them.
    raw_text = result.clean_text or l10n.get("task_untitled", "Untitled task")
    clean_text, tags_csv, priority = extract_tags_and_priority(raw_text)
    clean_text = clean_text or l10n.get("task_untitled", "Untitled task")
    # A new task text is a new draft: buttons of any earlier draft expire.
    await start_draft(state)
    await state.update_data(
        text=clean_text, tags=tags_csv, priority=priority,
        user_timezone=user.timezone, chat_id=source_message.chat.id,
        # 1: a recurrence phrase ("каждый день"/"every weekday"/…) detected
        # by the parser must survive the ask-time round trip (the user may
        # still need to pick/confirm a time before _save_and_show_edit
        # actually creates the reminder) — stored here, consumed there.
        # Always overwritten (even to None) so a stale value from an
        # earlier, unrelated flow in the same FSM session can't leak in.
        recurrence_rrule=getattr(result, "rrule_string", None),
        repeat_after_completion=bool(getattr(result, "repeat_after_completion", False)),
        remind_before_minutes=getattr(result, "remind_before_minutes", None),
        media_file_id=media_file_id,
        media_type=media_type,
    )

    if result.parsed_datetime:
        await _resolve_time_and_respond(
            source_message, state, user, l10n, result, reminder_dao, scheduler_service, clean_text,
        )
        return

    await state.set_state(ReminderWizard.choosing_time)
    await source_message.answer(
        l10n["ask_time"].format(text=escape_markdown(clean_text)),
        reply_markup=get_time_selection_keyboard(
            user.timezone, l10n, user.show_utc_offset, draft_id=await ensure_draft(state),
        ),
    )


def _weekday_date_label(dt: datetime | date, l10n: dict[str, Any]) -> str:
    names = l10n.get("weekday_names") or ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    return f"{names[dt.weekday()]} {dt.strftime('%d.%m')}"


async def _resolve_time_and_respond(
    source_message: Message,
    state: FSMContext,
    user: User,
    l10n: dict[str, Any],
    result,
    reminder_dao: ReminderDAO,
    scheduler_service: SchedulerService,
    display_text: str,
) -> None:
    """Single router for "the parser found a datetime — now what" (step 3,
    2026-09-26 audit remediation), used by task creation, manual time entry
    (state_choosing_time_text_input), and the edit-time flow (which re-enters
    the same handler) so all three behave identically:

      - confident parse            -> save outright.
      - a day but no clock time    -> ask only for the hour, keeping that
                                       day (never fall back to today/
                                       tomorrow-based quick buttons).
      - anything else low-confidence (an explicit hour the parser is only
        somewhat sure about) -> ask the user to confirm the specific parsed
        time. The confidence number itself is never shown to the user —
        callers log it (see handle_task_text's logger.info) instead.
    """
    from datetime import date
    from types import SimpleNamespace

    from bot.utils.time_ext import is_clock_input, local_time_on_date
    from bot.utils.timezone import resolve_timezone
    data = await state.get_data()
    if data.get("time_base_date") and is_clock_input(getattr(source_message,"text","")) and not getattr(result,"date_only",False):
        local = result.parsed_datetime.astimezone(resolve_timezone(user.timezone)) if result.parsed_datetime.tzinfo else result.parsed_datetime
        corrected = local_time_on_date(user.timezone,date.fromisoformat(data["time_base_date"]),local.hour,local.minute)
        result = SimpleNamespace(**{**vars(result),"parsed_datetime":corrected})
    await state.update_data(execution_time=result.parsed_datetime.isoformat())
    confidence = float(getattr(result, "confidence", 0.0) or 0.0)

    if confidence >= _PARSE_CONFIDENCE_THRESHOLD and not getattr(result,"date_only",False):
        await _save_and_show_edit(source_message, state, l10n, user, reminder_dao, scheduler_service)
        return

    if getattr(result, "date_only", False):
        local_date = result.parsed_datetime.date()
        await state.update_data(time_base_date=local_date.isoformat())
        await state.set_state(ReminderWizard.choosing_time)
        await source_message.answer(
            l10n["ask_hour_for_date"].format(
                text=escape_markdown(display_text),
                date=_weekday_date_label(result.parsed_datetime, l10n),
            ),
            reply_markup=get_time_selection_keyboard(
                user.timezone, l10n, user.show_utc_offset, base_date=local_date,
                draft_id=await ensure_draft(state),
            ),
        )
        return

    await state.set_state(ReminderWizard.confirming_parse)
    parsed_time = format_time(
        result.parsed_datetime, user.timezone, user.show_utc_offset, "%d.%m.%Y %H:%M",
    )
    await source_message.answer(
        l10n["parse_confirmation_prompt"].format(text=escape_markdown(display_text), time=parsed_time),
        reply_markup=get_parse_confirmation_keyboard(l10n, draft_id=await ensure_draft(state)),
    )


async def _save_and_show_edit(
    source_message: Message,
    state: FSMContext,
    l10n: dict[str, Any],
    user: User,
    reminder_dao: ReminderDAO,
    scheduler_service: SchedulerService,
) -> None:
    """Persist reminder to DB, schedule it, send confirmation with edit keyboard."""
    data = await state.get_data()
    text = data.get("text")
    tags_csv = data.get("tags")
    priority = data.get("priority")
    execution_time_raw = datetime.fromisoformat(data["execution_time"])
    execution_time = to_utc_naive(execution_time_raw)
    edit_reminder_id = data.get("edit_reminder_id")
    is_snooze_mode = bool(data.get("is_snooze_mode", False))
    cycle_due_ts = data.get("snooze_cycle_due_ts") if is_snooze_mode else None
    previous_snooze_job = None
    schedule_snooze = False
    historical_snooze = False
    # 1: a recurrence phrase the parser detected earlier (see
    # _handle_parsed_result) — only applied when creating a brand-new
    # reminder, not when re-typing the text of an existing one; changing
    # an existing reminder's repeat rule is the repeat builder's job
    # (reminders_repeat.py), not a side effect of an unrelated text edit.
    recurrence_rrule = data.get("recurrence_rrule") if not edit_reminder_id else None
    repeat_after_completion = bool(data.get("repeat_after_completion", False)) if not edit_reminder_id else False
    remind_before_minutes = data.get("remind_before_minutes") if not edit_reminder_id else None

    now_utc_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    if execution_time <= now_utc_naive + timedelta(minutes=1):
        await state.set_state(ReminderWizard.choosing_time)
        base_date, day_note = await time_prompt_context(state, user, l10n, text or "")
        past_text = l10n.get("time_in_past", "⏰ This time has already passed. Please choose a future time.")
        await source_message.answer(
            f"{past_text}\n\n{day_note}" if day_note else past_text,
            reply_markup=get_time_selection_keyboard(
                user.timezone, l10n, user.show_utc_offset, base_date=base_date,
                draft_id=await ensure_draft(state),
            ),
        )
        return

    if edit_reminder_id:
        new_reminder = await reminder_dao.get_owned(edit_reminder_id, user.id)
        if new_reminder:
            if is_snooze_mode and getattr(new_reminder, "status", None) == "completed":
                await state.clear()
                await source_message.answer(l10n.get("already_done", "Already done ✅"))
                return
            if stale_one_off_snooze(new_reminder, cycle_due_ts):
                await state.clear()
                await source_message.answer(l10n["context_expired"])
                return
            schedule_snooze = is_snooze_mode and new_reminder.is_recurring
            if schedule_snooze:
                if cycle_due_ts is None:
                    cycle_due_ts = active_habit_cycle_ts(new_reminder)
                historical_snooze = is_historical_habit_cycle(new_reminder, cycle_due_ts)
                if getattr(new_reminder, "snoozed_until", None) is not None:
                    previous_snooze_job = scheduler_service.get_snooze_job(new_reminder.id)
            if new_reminder.is_recurring and new_reminder.rrule_string and not data.get("is_snooze_mode"):
                try:
                    next_run = next_occurrence_utc(new_reminder.rrule_string, execution_time, user.timezone, execution_time - timedelta(seconds=1))
                except (ValueError, TypeError):
                    next_run = None
                if next_run is None:
                    await source_message.answer(l10n["series_expired"])
                    await state.set_state(ReminderWizard.choosing_time)
                    return
                execution_time = next_run
                if not data.get("series_confirmed"):
                    await state.update_data(execution_time=execution_time.isoformat())
                    from aiogram.utils.keyboard import InlineKeyboardBuilder
                    builder = InlineKeyboardBuilder()
                    import secrets
                    nonce=secrets.token_hex(4)
                    await state.update_data(series_nonce=nonce,series_rule=new_reminder.rrule_string,series_zone=user.timezone)
                    builder.button(text=l10n["confirm_save"], callback_data=f"series_confirm:{nonce}")
                    builder.button(text=l10n["btn_cancel"], callback_data="cancel_wizard")
                    await state.set_state(ReminderWizard.confirming_schedule)
                    await source_message.answer(l10n["series_confirm"].format(rule=_rrule_text(new_reminder, l10n), time=format_time(execution_time, user.timezone, fmt="%d.%m.%Y %H:%M"), limit_note=l10n["series_restart_count"] if "COUNT=" in new_reminder.rrule_string.upper() else ""), reply_markup=builder.adjust(1).as_markup(), parse_mode=None)
                    return
            new_reminder.reminder_text = text
            new_reminder.tags = tags_csv
            new_reminder.priority = priority
            # A-02/A-03: same widening as reminders_snooze.py's quick-snooze
            # handler — ANY recurring reminder's execution_time must stay
            # untouched by a snooze (custom "own time" included here), not
            # just a habit-like one. See Reminder.rrule_dtstart's docstring.
            if not (is_snooze_mode and new_reminder.is_recurring):
                new_reminder.execution_time = execution_time
                new_reminder.pre_reminded_for_time = None
                # A deliberate time edit (not a snooze) on a recurring
                # reminder moves the whole series, so the anchor moves with
                # it. Leaving rrule_dtstart alone made next_occurrence_utc
                # rebuild the old time-of-day from the old anchor and undo
                # the edit on the very next fire. The edited occurrence
                # becomes the series' new start; a COUNT= limit therefore
                # restarts from it, same as picking a new repeat rule does.
                if new_reminder.is_recurring and new_reminder.rrule_string:
                    new_reminder.rrule_dtstart = execution_time
            else:
                # B-11: a recurring "only this occurrence" snooze is shown
                # as snoozed_until and fires on its own snz_ job below.
                new_reminder.snoozed_until = execution_time
            if is_snooze_mode and not historical_snooze:
                new_reminder.snooze_count = int(new_reminder.snooze_count or 0) + 1
                # Same as the quick-snooze path: a postponed task must stop
                # its repeated-signal chain (nag job removed after commit).
                new_reminder.last_nag_chat_id = None
                new_reminder.last_nag_message_id = None
            elif not is_snooze_mode and new_reminder.is_recurring:
                new_reminder.snoozed_until = None  # editing the series drops a pending snooze
        else:
            logger.warning("Reminder %s not found during edit.", edit_reminder_id)
            await state.clear()
            await source_message.answer(l10n["item_not_found"])
            return
    else:
        if recurrence_rrule:
            # The parsed clock time is just "the next time this hour comes
            # up" — for a rule like weekdays-only it may land on a day the
            # rule excludes (e.g. "по будням в 8" parsed on a Saturday).
            # Snap forward to the first occurrence the rule actually allows,
            # same helper _reschedule_current_execution uses to advance an
            # existing recurring reminder past a stale execution_time.
            try:
                snapped_time = next_occurrence_utc(
                    recurrence_rrule, execution_time, user.timezone, execution_time - timedelta(seconds=1)
                )
            except (ValueError, TypeError) as e:
                logger.warning("Invalid recurrence rrule %r for user %s: %s", recurrence_rrule, user.id, e)
                snapped_time = None
            if snapped_time:
                execution_time = snapped_time
        try:
            create_kwargs: dict[str, Any] = {
                "user_id": user.id,
                "text": text,
                "execution_time": execution_time,
                "is_recurring": bool(recurrence_rrule),
                "rrule_string": recurrence_rrule,
                "is_nagging": False,
                "tags": tags_csv,
                "priority": priority,
            }
            if data.get("media_file_id") and data.get("media_type"):
                create_kwargs["media_file_id"] = data["media_file_id"]
                create_kwargs["media_type"] = data["media_type"]
            if repeat_after_completion and recurrence_rrule:
                create_kwargs["repeat_after_completion"] = True
            if remind_before_minutes and int(remind_before_minutes) > 0:
                create_kwargs["remind_before_minutes"] = int(remind_before_minutes)
            new_reminder = await reminder_dao.create_reminder(**create_kwargs)
        except ValueError as ve:
            logger.warning("Validation error for user %s: %s", user.id, ve)
            await source_message.answer(user_message(ve, l10n))
            await state.clear()
            return

    try:
        # For habit-like recurring snooze, new_reminder.execution_time is left
        # untouched above (anti-drift guard), but the job itself must still
        # fire at the time the user picked — schedule from `execution_time`,
        # not the (possibly stale) DB field.
        if schedule_snooze:
            if cycle_due_ts is not None:
                await reminder_dao.save_snooze_cycle(new_reminder, cycle_due_ts)
            scheduler_service.schedule_snooze(
                new_reminder.id, to_utc_aware(execution_time), is_nagging=new_reminder.is_nagging,
                cycle_due_ts=cycle_due_ts,
            )
        else:
            scheduler_service.schedule_reminder(
                new_reminder.id,
                to_utc_aware(execution_time),
                is_nagging=new_reminder.is_nagging,
            )
            _sync_pre_reminder(scheduler_service, new_reminder, execution_time)
    except Exception as e:
        logger.error("Failed to schedule reminder %s: %s", new_reminder.id, e, exc_info=True)
        # Critical: rollback DAO changes when scheduling failed, otherwise reminder
        # would be committed but never executed.
        await reminder_dao.session.rollback()
        await source_message.answer(l10n.get("schedule_error", "❌ Failed to schedule. Please try again."))
        await state.clear()
        return

    # 1.3: commit BEFORE replying "created"/showing the edit keyboard, not
    # after (DatabaseMiddleware's own commit, which runs once this handler
    # returns). schedule_reminder above already wrote a job into
    # jobs.sqlite and, without this, the user would see the "✅ saved"
    # preview before the DB row is durable — if the implicit commit later
    # failed (a collision with one of the per-minute cron jobs writing to
    # the same SQLite file, a disk error), the user would have been told
    # it worked while the reminder row never actually existed, with an
    # orphaned job left ticking in the background.
    try:
        await reminder_dao.session.commit()
    except Exception as e:
        logger.error("Failed to commit reminder %s: %s", new_reminder.id, e, exc_info=True)
        await reminder_dao.session.rollback()
        if edit_reminder_id:
            # This reminder existed before this edit — schedule_reminder
            # above already REPLACED its job with one pointing at the new
            # (now rolled-back) execution_time. Put the job back in sync
            # with the row's actual (old, still-committed) state instead
            # of leaving it with no job at all until the next restart's
            # reconcile_jobs_with_db notices.
            try:
                await reminder_dao.session.refresh(new_reminder)
                if schedule_snooze:
                    scheduler_service.restore_snooze_job(new_reminder.id, previous_snooze_job)
                else:
                    scheduler_service.schedule_reminder(
                        new_reminder.id, to_utc_aware(new_reminder.execution_time), is_nagging=new_reminder.is_nagging,
                    )
            except Exception as restore_e:
                logger.error(
                    "Failed to restore prior job for reminder %s after commit failure: %s",
                    new_reminder.id, restore_e, exc_info=True,
                )
                scheduler_service.remove_reminder_job(new_reminder.id)
        else:
            # A brand-new reminder — its INSERT was rolled back too, so
            # the row (and any reason to keep a job) no longer exists.
            scheduler_service.remove_reminder_job(new_reminder.id)
        await source_message.answer(l10n.get("schedule_error", "❌ Failed to schedule. Please try again."))
        await state.clear()
        return

    if edit_reminder_id and not schedule_snooze and hasattr(scheduler_service, "remove_snooze_job"):
        scheduler_service.remove_snooze_job(new_reminder.id)

    if edit_reminder_id and is_snooze_mode and not historical_snooze:
        try:
            scheduler_service.remove_nagging_job(new_reminder.id)
        except Exception as e:
            logger.error("Failed to remove nag job for snoozed reminder %s: %s", new_reminder.id, e, exc_info=True)

    await state.clear()

    date_str = format_time(execution_time, user.timezone, user.show_utc_offset, "%d.%m.%Y %H:%M")
    safe_preview = l10n["preview"].format(
        text=escape_markdown_v2(new_reminder.reminder_text),
        time=escape_markdown_v2(date_str),
    )
    if getattr(new_reminder, "media_file_id", None):
        safe_preview = f"{safe_preview}\n{escape_markdown_v2(l10n.get('media_attached_note', '📎 Attachment saved'))}"
    if getattr(new_reminder, "remind_before_minutes", None):
        pre_lbl = _format_remind_before_label(new_reminder.remind_before_minutes, l10n)
        safe_preview = f"{safe_preview}\n{escape_markdown_v2(l10n.get('pre_reminder_preview', '⏳ Advance notice: {value}').format(value=pre_lbl))}"
    if getattr(new_reminder, "repeat_after_completion", False):
        safe_preview = f"{safe_preview}\n{escape_markdown_v2(l10n.get('repeat_after_done_preview', '🔄 Repeats after completion: {rule}').format(rule=_rrule_text(new_reminder, l10n)))}"
    # Step 4 (2026-09-26 audit remediation): a compact "✅ saved" card with
    # only Edit/Delete/Close, not get_edit_keyboard's full options menu —
    # and, since there's no wizard in progress once a task is saved, no
    # "cancel_wizard" escape hatch that used to delete this very
    # confirmation and claim the (already persisted) task was cancelled.
    # No auto-hide timer either: the card stays until the user acts on it.
    keyboard = get_saved_task_keyboard(new_reminder.id, l10n)
    if edit_reminder_id and data.get("is_snooze_mode"):
        next_line = series_next_line(new_reminder, getattr(new_reminder, "snoozed_until", None), user, l10n)
        if next_line:
            safe_preview = f"{safe_preview}\n{next_line}"
    await source_message.answer(safe_preview, reply_markup=keyboard, parse_mode="MarkdownV2")

    if data.get("nav_token"):
        from bot.handlers.experience import return_to_list
        await return_to_list(source_message,data,reminder_dao,user,l10n)
