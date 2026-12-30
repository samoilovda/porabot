"""Task focus-timer callbacks (Pomodoro / "Focus 25m").

Starts a persistent APScheduler timer tied to a specific reminder so the user
gets a clean check-in when the focus block finishes (Done / +25 min / +15 min /
Snooze), pausing active nagging while they work on the task.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery

from bot.database.dao.reminder import ReminderDAO
from bot.database.models import User, is_completion_based, is_habit_like
from bot.handlers.reminders_shared import _parse_id_suffix, active_habit_cycle_ts
from bot.handlers.reminders_snooze import _cycle_from_done_button
from bot.keyboards.inline import get_focus_running_keyboard
from bot.services.scheduler import SchedulerService
from bot.utils.time_ext import format_time, to_utc_aware

router = Router(name="reminders_focus")
logger = logging.getLogger(__name__)

_MIN_FOCUS_MINUTES = 1
_MAX_FOCUS_MINUTES = 180
_DEFAULT_FOCUS_MINUTES = 25


# How long after a calendar reminder rang a focus session started from its card
# is still about that occurrence rather than the next one.
_JUST_RANG = timedelta(hours=12)


def _cycle_in_work(message: Any, reminder: Any) -> Optional[int]:
    """Which occurrence of a series the session is about, for the Done button
    on its messages. None — a one-off, or the occurrence that already rang and
    needs no label (see ReminderDAO.mark_done)."""
    if not reminder.is_recurring:
        return None
    done_prefix = f"done_task_{reminder.id}"
    markup = getattr(message, "reply_markup", None)
    for row in getattr(markup, "inline_keyboard", None) or []:
        for button in row:
            data = button.callback_data or ""
            if data == done_prefix or data.startswith(f"{done_prefix}_"):
                return _cycle_from_done_button(message, reminder.id)
    if is_habit_like(reminder) and not is_completion_based(reminder):
        return active_habit_cycle_ts(reminder)
    fired = reminder.last_fired_at
    if (
        fired is not None
        and not is_completion_based(reminder)
        and datetime.now(timezone.utc).replace(tzinfo=None) - fired < _JUST_RANG
        and (reminder.completed_at is None or reminder.completed_at < fired)
    ):
        return None
    return int(to_utc_aware(reminder.execution_time).timestamp())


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

    cycle_due_ts = _cycle_in_work(callback.message, reminder)
    try:
        end_at_utc = scheduler_service.schedule_focus_timer(
            user.id, reminder.id, minutes, cycle_due_ts=cycle_due_ts
        )
    except Exception as e:
        logger.error("Failed to schedule focus timer for reminder %s: %s", reminder.id, e, exc_info=True)
        return await callback.answer(
            l10n.get("schedule_error", "❌ Failed to schedule. Please try again."),
            show_alert=True,
        )

    # Pause nagging while the user is actively working on this task; the
    # focus job keeps what it needs to resume it.
    scheduler_service.remove_nagging_job(reminder.id)

    end_str = format_time(end_at_utc, user.timezone, user.show_utc_offset, "%H:%M")
    text = l10n["focus_started"].format(
        minutes=minutes,
        text=reminder.reminder_text,
        end_time=end_str,
    )
    await callback.message.answer(
        text,
        reply_markup=get_focus_running_keyboard(reminder.id, l10n, cycle_due_ts=cycle_due_ts),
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

    # Stopping the timer is not finishing the task.
    scheduler_service.cancel_focus_timer(
        user.id, reminder.id, resume_nag_for=reminder if reminder.pending_delete_at is None else None
    )
    cancelled_text = l10n["focus_cancelled"].format(text=reminder.reminder_text)
    try:
        await callback.message.edit_text(cancelled_text, reply_markup=None, parse_mode=None)
    except TelegramBadRequest:
        pass
    await callback.answer(l10n.get("focus_cancelled_toast", "⏹ Timer stopped"))
