"""Snooze actions on a fired reminder, plus the catch-all handler for a
non-text message outside any FSM flow (4.1 — split out of the original
bot/handlers/reminders.py; see bot/handlers/reminders.py's module
docstring for the full module family and why). The catch-all is
registered last within this router — and this router is included last
among the reminders_* sub-routers in bot/handlers/reminders.py — so every
more specific handler across the whole family gets first refusal.
"""

import logging
from datetime import datetime, timedelta
from typing import Any

import pytz
from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from bot.database.dao.reminder import ReminderDAO
from bot.database.models import User
from bot.handlers.reminders_shared import (
    _edit_message_text_or_caption,
    active_habit_cycle_ts,
    is_historical_habit_cycle,
    series_next_line,
    stale_one_off_snooze,
    start_draft,
)
from bot.keyboards.inline import get_snooze_keyboard, get_time_selection_keyboard
from bot.services.scheduler import SchedulerService, sync_pre_reminder
from bot.states.reminder import ReminderWizard
from bot.utils.markdown import escape_markdown, escape_markdown_v2
from bot.utils.time_ext import format_time, local_time_today_or_tomorrow, to_utc_aware, to_utc_naive
from bot.utils.timezone import resolve_timezone

router = Router(name="reminders_snooze")
logger = logging.getLogger(__name__)


def _cycle_from_done_button(message: Message, reminder_id: int) -> int | None:
    markup = getattr(message, "reply_markup", None)
    if not markup:
        return None
    prefix = f"done_task_{reminder_id}_"
    for row in markup.inline_keyboard:
        for button in row:
            data = button.callback_data or ""
            if data.startswith(prefix):
                try:
                    timestamp = int(data[len(prefix):].split("::", 1)[0].split("_", 1)[0])
                    datetime.fromtimestamp(timestamp, pytz.UTC)
                except (ValueError, OverflowError, OSError):
                    continue
                return timestamp
    return None


async def _clear_markup_safe(message: Any) -> None:
    if message is None or not hasattr(message, "edit_reply_markup"):
        return
    try:
        await message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("snooze_show_"))
async def callback_snooze_show(
    callback: CallbackQuery,
    l10n: dict[str, Any],
    reminder_dao: ReminderDAO | None = None,
    user: User | None = None,
) -> None:
    try:
        reminder_id = int(callback.data.split("snooze_show_")[1])
    except (IndexError, ValueError) as e:
        logger.error("Malformed snooze_show callback data %r: %s", callback.data, e)
        return await callback.answer(l10n["invalid_action"], show_alert=True)
    if reminder_dao is not None and user is not None:
        reminder = await reminder_dao.get_owned(reminder_id, user.id)
        if not reminder:
            await _clear_markup_safe(callback.message)
            return await callback.answer(l10n["item_not_found"], show_alert=True)
        if getattr(reminder, "status", None) == "completed":
            await _clear_markup_safe(callback.message)
            return await callback.answer(l10n.get("already_done", "Already done ✅"))
    try:
        await callback.message.edit_reply_markup(reply_markup=get_snooze_keyboard(reminder_id, l10n))
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("snooze_act_"))
async def callback_snooze_act(
    callback: CallbackQuery, reminder_dao: ReminderDAO, scheduler_service: SchedulerService,
    state: FSMContext, user: User, l10n: dict[str, Any],
) -> None:
    try:
        parts = callback.data.split("_", 3)
        if len(parts) < 4:
            raise ValueError("Too few parts in callback data")
        reminder_id = int(parts[2])
        action, separator, cycle = parts[3].partition("_")
        cycle_due_ts = int(cycle) if separator else None
        if cycle_due_ts is not None:
            datetime.fromtimestamp(cycle_due_ts, pytz.UTC)
    except (IndexError, ValueError, OverflowError, OSError) as e:
        logger.error("Malformed snooze callback data %r: %s", callback.data, e)
        return await callback.answer(l10n["invalid_action"], show_alert=True)

    reminder = await reminder_dao.get_owned(reminder_id, user.id)
    if not reminder:
        await _clear_markup_safe(callback.message)
        return await callback.answer(l10n["task_not_found"], show_alert=True)
    if getattr(reminder, "status", None) == "completed":
        await _clear_markup_safe(callback.message)
        return await callback.answer(l10n.get("already_done", "Already done ✅"))
    if cycle_due_ts is None:
        cycle_due_ts = _cycle_from_done_button(callback.message, reminder_id)
    if stale_one_off_snooze(reminder, cycle_due_ts):
        await _clear_markup_safe(callback.message)
        return await callback.answer(l10n["context_expired"], show_alert=True)
    if cycle_due_ts is None and getattr(reminder, "is_recurring", False):
        cycle_due_ts = active_habit_cycle_ts(reminder)

    if action == "custom":
        await state.set_state(ReminderWizard.choosing_time)
        draft_id = await start_draft(state)
        await state.update_data(
            edit_reminder_id=reminder.id,
            text=reminder.reminder_text,
            tags=reminder.tags,
            priority=reminder.priority,
            is_snooze_mode=True,
            snooze_cycle_due_ts=cycle_due_ts,
        )
        prompt = l10n["ask_time"].format(text=escape_markdown(reminder.reminder_text))
        keyboard = get_time_selection_keyboard(user.timezone, l10n, user.show_utc_offset, draft_id=draft_id)
        if getattr(callback.message, "text", None) is None and getattr(callback.message, "caption", None) is not None:
            # A reminder with an attachment has no text to replace, and the
            # attachment should stay: ask in a message of its own.
            await _clear_markup_safe(callback.message)
            await callback.message.answer(prompt, reply_markup=keyboard)
        else:
            await callback.message.edit_text(prompt, reply_markup=keyboard)
        await callback.answer()
        return

    try:
        user_tz = resolve_timezone(user.timezone)
    except Exception:
        user_tz = pytz.UTC
    now = datetime.now(user_tz)

    delta_map = {"15m": timedelta(minutes=15), "30m": timedelta(minutes=30), "1h": timedelta(hours=1), "2h": timedelta(hours=2), "1d": timedelta(days=1)}
    hour_map = {"morning": 9, "day": 13, "evening": 19, "night": 23}

    if action in delta_map:
        new_time = now + delta_map[action]
    elif action in hour_map:
        # 1.3: DST-safe — see local_time_today_or_tomorrow's docstring for
        # why this replaced a plain now.replace(hour=...) + timedelta(days=1).
        new_time = local_time_today_or_tomorrow(user.timezone, hour_map[action])
    else:
        await callback.answer(l10n.get("unknown_snooze", "❌ Unknown action"), show_alert=True)
        return

    new_time_utc_naive = to_utc_naive(new_time)
    historical = is_historical_habit_cycle(reminder, cycle_due_ts)
    previous_snooze_job = None
    if reminder.is_recurring and getattr(reminder, "snoozed_until", None) is not None:
        previous_snooze_job = scheduler_service.get_snooze_job(reminder.id)

    # A-02/A-03: for ANY recurring reminder (not just habit-like — that
    # restriction was the actual bug), we must NOT overwrite
    # execution_time. The scheduler now anchors the rrule on the separate,
    # never-touched rrule_dtstart (see Reminder.rrule_dtstart's docstring)
    # rather than execution_time, so overwriting execution_time here is no
    # longer strictly required to prevent permanent drift the way it used
    # to be — but it's still the right behavior: a snooze changes when
    # TODAY's cycle fires, not the series' own schedule, and leaving
    # execution_time at whatever the scheduler already advanced it to
    # keeps daily briefs/the task list showing the correct upcoming
    # occurrence instead of today's now-superseded snoozed time. Instead,
    # we only reschedule the current APScheduler job to fire later.
    if not reminder.is_recurring:
        reminder.execution_time = new_time_utc_naive
    else:
        # B-11: visible "snoozed until" and a separate job, so the series'
        # own next occurrence still fires.
        reminder.snoozed_until = new_time_utc_naive

    if not historical:
        reminder.last_nag_chat_id = None
        reminder.last_nag_message_id = None
        reminder.snooze_count = int(reminder.snooze_count or 0) + 1
    try:
        if reminder.is_recurring:
            if cycle_due_ts is not None:
                await reminder_dao.save_snooze_cycle(reminder, cycle_due_ts)
            scheduler_service.schedule_snooze(
                reminder.id, to_utc_aware(new_time_utc_naive), is_nagging=reminder.is_nagging,
                cycle_due_ts=cycle_due_ts,
            )
        else:
            scheduler_service.schedule_reminder(
                reminder.id,
                to_utc_aware(new_time_utc_naive),
                is_nagging=reminder.is_nagging,
            )
            sync_pre_reminder(scheduler_service, reminder)
    except Exception:
        await reminder_dao.session.rollback()
        await callback.answer(l10n.get("schedule_error", "❌ Failed to schedule. Please try again."), show_alert=True)
        return

    # 1.3/2.2: commit BEFORE editing the confirmation message. Without
    # this, a later commit failure (DatabaseMiddleware's own implicit one)
    # would leave the job already rescheduled above pointing somewhere the
    # DB row never actually reflects.
    try:
        await reminder_dao.session.commit()
    except Exception as e:
        logger.error("Failed to commit snooze for reminder %s: %s", reminder.id, e, exc_info=True)
        await reminder_dao.session.rollback()
        try:
            # reminder.execution_time reflects the true (rolled-back)
            # committed state either way — unchanged for a habit-like
            # recurring reminder (anti-drift guard already left it alone
            # above), reverted to its pre-snooze value otherwise.
            await reminder_dao.session.refresh(reminder)
            if reminder.is_recurring:
                scheduler_service.restore_snooze_job(reminder.id, previous_snooze_job)
            else:
                scheduler_service.schedule_reminder(
                    reminder.id, to_utc_aware(reminder.execution_time), is_nagging=reminder.is_nagging
                )
                sync_pre_reminder(scheduler_service, reminder)
        except Exception as restore_e:
            logger.error(
                "Failed to restore prior job for reminder %s after commit failure: %s",
                reminder.id, restore_e, exc_info=True,
            )
            scheduler_service.remove_reminder_job(reminder.id)
        await callback.answer(l10n.get("schedule_error", "❌ Failed to schedule. Please try again."), show_alert=True)
        return

    if not historical:
        scheduler_service.remove_nagging_job(reminder.id)

    if historical or reminder.snooze_count <= 1:
        friendly_time = format_time(new_time_utc_naive, user.timezone, user.show_utc_offset, "%d.%m %H:%M")
        snoozed_line = l10n["snoozed_until"].format(time=escape_markdown_v2(friendly_time))
        series_line = series_next_line(reminder, new_time_utc_naive if reminder.is_recurring else None, user, l10n)
        if series_line:
            snoozed_line = f"{snoozed_line}\n{series_line}"
        # callback.message.text is None for a media message — fall back to
        # the caption, then an empty string, instead of escape_markdown_v2
        # crashing on None.
        original_text = callback.message.text or getattr(callback.message, "caption", None) or ""
        snooze_text = f"{escape_markdown_v2(original_text)}\n\n{snoozed_line}"
        try:
            await _edit_message_text_or_caption(
                callback.message,
                snooze_text,
                reply_markup=None,
                parse_mode="MarkdownV2",
            )
        except TelegramBadRequest as e:
            logger.warning("Could not edit snooze confirmation for reminder %s: %s", reminder.id, e)
    else:
        # 2nd+ snooze of the same cycle: leaving another "Postponed until
        # ..." message behind every time floods the chat over a day of
        # repeated postpones. The count itself already lives in
        # reminder.snooze_count, so just make this one disappear instead.
        try:
            await callback.message.delete()
        except TelegramBadRequest as e:
            logger.warning("Could not delete snooze confirmation for reminder %s: %s", reminder.id, e)
            await _clear_markup_safe(callback.message)
    await callback.answer(l10n["snoozed_toast"])


# ---------------------------------------------------------------------------
# Catch-all: unrecognized slash commands
# ---------------------------------------------------------------------------
# 2.5: reminders_wizard.py's handle_task_text excludes slash-prefixed text
# from its idle-state free-text-parses-as-task catch-all specifically so a
# command can fall through the router tree to wherever it's actually
# registered (admin.py, commands.py, donate.py, reminders_listing.py's
# /find, ...) instead of being swallowed there first. This is the true
# last resort, for a command that ISN'T registered anywhere — "/settings",
# "/stats", a typo — which otherwise got no response at all. Registered
# here (the last sub-router in the reminders_* family, itself the last
# top-level router — see bot/handlers/reminders.py and bot/handlers/
# __init__.py) so every real command handler across the whole dispatcher
# gets first refusal, same reasoning as handle_non_text_message below.

@router.message(StateFilter(None), F.text.regexp(r"^/\w+"))
async def handle_unknown_command(message: Message, l10n: dict[str, Any]) -> None:
    await message.answer(
        l10n.get("unknown_command", "❓ Unknown command. See /help for the list of commands.")
    )


# ---------------------------------------------------------------------------
# Catch-all: non-text messages outside any FSM flow
# ---------------------------------------------------------------------------
# Without this, nothing responded to a photo/voice/video/sticker/etc.
# sent with StateFilter(None) — the bot looked broken, silently swallowing
# the update. Registered last so every more specific handler (forwarded
# messages, FSM-state text handlers, callbacks) gets first refusal; ~F.text
# means an ordinary text message never reaches this either way, since
# handle_task_text above already claims those.

@router.message(StateFilter(None), ~F.text)
async def handle_non_text_message(message: Message, l10n: dict[str, Any]) -> None:
    await message.answer(l10n.get("text_only_hint", "📝 I can only understand text right now. Send your reminder as a text message."))


@router.callback_query()
async def stale_callback(callback: CallbackQuery, l10n: dict[str, Any]) -> None:
    await callback.answer(l10n["context_expired"],show_alert=True)
