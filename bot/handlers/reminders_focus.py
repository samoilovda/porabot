"""Task focus-timer callbacks (Pomodoro / "Focus 25m").

Starts a persistent APScheduler timer tied to a specific reminder so the user
gets a clean check-in when the focus block finishes (Done / +25 min / +15 min /
Snooze), pausing active nagging while they work on the task.
"""

import logging
from typing import Any

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery

from bot.database.dao.reminder import ReminderDAO
from bot.database.models import User
from bot.handlers.reminders_shared import _parse_id_suffix
from bot.keyboards.inline import get_focus_running_keyboard
from bot.services.scheduler import SchedulerService
from bot.utils.time_ext import format_time

router = Router(name="reminders_focus")
logger = logging.getLogger(__name__)

_MIN_FOCUS_MINUTES = 1
_MAX_FOCUS_MINUTES = 180
_DEFAULT_FOCUS_MINUTES = 25


@router.callback_query(F.data.startswith("focus_start_"))
async def callback_focus_start(
    callback: CallbackQuery,
    reminder_dao: ReminderDAO,
    scheduler_service: SchedulerService,
    user: User,
    l10n: dict[str, Any],
) -> None:
    payload = callback.data[len("focus_start_"):]
    parts = payload.split("_")
    try:
        reminder_id = int(parts[0])
        minutes = int(parts[1]) if len(parts) >= 2 else _DEFAULT_FOCUS_MINUTES
    except (IndexError, ValueError):
        return await callback.answer(l10n["invalid_action"], show_alert=True)

    if not (_MIN_FOCUS_MINUTES <= minutes <= _MAX_FOCUS_MINUTES):
        return await callback.answer(l10n["invalid_action"], show_alert=True)

    reminder = await reminder_dao.get_owned(reminder_id, user.id)
    if not reminder:
        return await callback.answer(l10n["item_not_found"], show_alert=True)
    if reminder.status == "completed":
        return await callback.answer(l10n.get("already_done", "Already done ✅"))

    try:
        end_at_utc = scheduler_service.schedule_focus_timer(user.id, reminder.id, minutes)
    except Exception as e:
        logger.error("Failed to schedule focus timer for reminder %s: %s", reminder.id, e, exc_info=True)
        return await callback.answer(
            l10n.get("schedule_error", "❌ Failed to schedule. Please try again."),
            show_alert=True,
        )

    # Pause nagging while the user is actively working on this task.
    scheduler_service.remove_nagging_job(reminder.id)

    end_str = format_time(end_at_utc, user.timezone, user.show_utc_offset, "%H:%M")
    text = l10n["focus_started"].format(
        minutes=minutes,
        text=reminder.reminder_text,
        end_time=end_str,
    )
    await callback.message.answer(
        text,
        reply_markup=get_focus_running_keyboard(reminder.id, l10n),
        parse_mode=None,
    )
    await callback.answer(l10n.get("focus_started_toast", "🎯 Focus timer started"))


@router.callback_query(F.data.startswith("focus_cancel_"))
async def callback_focus_cancel(
    callback: CallbackQuery,
    reminder_dao: ReminderDAO,
    scheduler_service: SchedulerService,
    user: User,
    l10n: dict[str, Any],
) -> None:
    reminder_id = _parse_id_suffix(callback.data, "focus_cancel_")
    if reminder_id is None:
        return await callback.answer(l10n["invalid_action"], show_alert=True)

    reminder = await reminder_dao.get_owned(reminder_id, user.id, include_pending_delete=True)
    if not reminder:
        return await callback.answer(l10n["item_not_found"], show_alert=True)

    scheduler_service.cancel_focus_timer(user.id, reminder.id)
    cancelled_text = l10n["focus_cancelled"].format(text=reminder.reminder_text)
    try:
        await callback.message.edit_text(cancelled_text, reply_markup=None, parse_mode=None)
    except TelegramBadRequest:
        pass
    await callback.answer(l10n.get("focus_cancelled_toast", "⏹ Timer stopped"))
