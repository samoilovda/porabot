"""Quick text replies to a fired reminder: "+" / "готово" marks it done,
"+30" / "30" / "1ч" / "отложить" snoozes it — typed straight into the
phone's notification "Reply" field, without opening the chat.

Telegram does not let a bot put its own buttons on the system
notification, so this is the only way to act on a reminder from there.

Which reminder a reply is about:
  1. The reply quotes a reminder notification (iOS/desktop, or a manual
     reply in the chat) — that notification's own Done button says.
  2. No quote (Android's notification reply may send a plain message) —
     the last notification delivered to this user, if it went out within
     QUICK_REPLY_WINDOW (see User.last_reminder_*).
Otherwise the handler steps aside (SkipHandler) and the text goes on to
normal task creation, exactly as before this feature existed.

The actual done/snooze work is delegated to the existing inline-button
handlers (callback_task_done, callback_snooze_act) through a minimal
callback stand-in, so habits, cycles, streaks and snooze jobs behave
exactly as if the button had been tapped.
"""

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Filter, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import Chat, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.database.dao.habit_event import HabitEventDAO
from bot.database.dao.reminder import ReminderDAO
from bot.database.models import User
from bot.handlers.reminders_completion import callback_task_done
from bot.handlers.reminders_snooze import callback_snooze_act
from bot.services.scheduler import TELEGRAM_CAPTION_LIMIT, SchedulerService
from bot.utils.time_ext import format_time

router = Router(name="reminders_quick_reply")
logger = logging.getLogger(__name__)

QUICK_REPLY_WINDOW = timedelta(hours=3)

DONE_WORDS = frozenset({
    "+", "✅", "✔", "✔️", "👍",
    "готово", "сделано", "выполнено", "сделал", "сделала",
    "done",
    "hecho", "listo",
    "feito", "pronto",
})
SNOOZE_WORDS = frozenset({"отложить", "snooze", "later", "posponer", "adiar"})

# Only the intervals the snooze buttons themselves offer.
_SNOOZE_ACTIONS = {15: "15m", 30: "30m", 60: "1h", 120: "2h"}
_SNOOZE_RE = re.compile(
    r"^\+?\s*(\d{1,3})\s*(м|мин|min|m|ч|час|h|hr)?$"
)
_HOUR_UNITS = {"ч", "час", "h", "hr"}


def parse_quick_reply(text: str) -> Optional[tuple[str, Optional[str]]]:
    """("done", None), ("snooze", "<action>") or None if the text is not a
    quick reply command."""
    normalized = (text or "").strip().lower().rstrip("!. ")
    if normalized in DONE_WORDS:
        return "done", None
    if normalized in SNOOZE_WORDS:
        return "snooze", "30m"
    match = _SNOOZE_RE.match(normalized)
    if match:
        amount = int(match.group(1))
        minutes = amount * 60 if match.group(2) in _HOUR_UNITS else amount
        action = _SNOOZE_ACTIONS.get(minutes)
        if action:
            return "snooze", action
    return None


class QuickReplyFilter(Filter):
    async def __call__(self, message: Message) -> bool | dict[str, Any]:
        parsed = parse_quick_reply(message.text or "")
        return {"quick_action": parsed} if parsed else False


def _done_data_from_markup(markup: Any) -> Optional[str]:
    for row in getattr(markup, "inline_keyboard", None) or []:
        for button in row:
            data = getattr(button, "callback_data", None) or ""
            if data.startswith("done_task_"):
                return data
    return None


def _parse_done_data(done_data: str) -> tuple[Optional[int], Optional[int]]:
    parts = done_data.split("::", 1)[0][len("done_task_"):].split("_")
    try:
        reminder_id = int(parts[0])
    except (IndexError, ValueError):
        return None, None
    cycle_due_ts = None
    if len(parts) >= 2:
        try:
            cycle_due_ts = int(parts[1])
        except ValueError:
            cycle_due_ts = None
    return reminder_id, cycle_due_ts


class _QuickCallback:
    """Just enough of a CallbackQuery for the button handlers: data,
    message, and answer() — collected here instead of a toast, since a
    toast has nowhere to show for a text message."""

    def __init__(self, data: str, message: Any, from_user: Any = None) -> None:
        self.data = data
        self.message = message
        self.from_user = from_user
        self.answers: list[tuple[Optional[str], bool]] = []

    async def answer(self, text: Optional[str] = None, show_alert: bool = False, **_: Any) -> None:
        self.answers.append((text, bool(show_alert)))


def _stand_in_notification(message: Message, user: User, done_data: str, text: str, *, has_media: bool) -> Message:
    """The stored last notification, rebuilt just enough for the button
    handlers to edit it in place (by chat + message id) and read its cycle
    from its Done button."""
    sent_at = user.last_reminder_sent_at or datetime.now(timezone.utc).replace(tzinfo=None)
    return Message(
        message_id=int(user.last_reminder_message_id),
        date=sent_at.replace(tzinfo=timezone.utc),
        chat=Chat(id=message.chat.id, type="private"),
        # Same choice as SchedulerService._send_telegram_message: an attachment
        # carries the text as its caption unless it is too long for one.
        **{"caption" if has_media and len(text) <= TELEGRAM_CAPTION_LIMIT else "text": text},
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="✅", callback_data=done_data)]]
        ),
    ).as_(message.bot)


def _recent_done_data(user: User, now_utc_naive: datetime) -> Optional[str]:
    sent_at = getattr(user, "last_reminder_sent_at", None)
    if (
        sent_at is None
        or getattr(user, "last_reminder_message_id", None) is None
        or not getattr(user, "last_reminder_done_data", None)
    ):
        return None
    if sent_at.tzinfo is not None:
        sent_at = sent_at.astimezone(timezone.utc).replace(tzinfo=None)
    if now_utc_naive - sent_at > QUICK_REPLY_WINDOW:
        return None
    return user.last_reminder_done_data


def _forget_last_reminder(user: User) -> None:
    user.last_reminder_message_id = None
    user.last_reminder_sent_at = None
    user.last_reminder_done_data = None


def _cycle_already_done(reminder: Any) -> bool:
    if getattr(reminder, "status", None) == "completed":
        return True
    completed_for = getattr(reminder, "completed_for_execution_time", None)
    return bool(
        getattr(reminder, "is_recurring", False)
        and completed_for is not None
        and reminder.execution_time is not None
        and completed_for >= reminder.execution_time
    )


@router.message(StateFilter(None), F.text, QuickReplyFilter())
async def handle_quick_reply(
    message: Message,
    quick_action: tuple[str, Optional[str]],
    state: FSMContext,
    user: User,
    l10n: dict[str, Any],
    reminder_dao: ReminderDAO,
    habit_event_dao: HabitEventDAO,
    scheduler_service: SchedulerService,
) -> None:
    now_utc_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    replied = message.reply_to_message
    from_stored = False
    if replied is not None:
        done_data = _done_data_from_markup(getattr(replied, "reply_markup", None))
        if done_data is None:
            # A reply to something that is not a live reminder notification
            # (a task card, a done message, ...) keeps its existing meaning.
            raise SkipHandler()
    else:
        done_data = _recent_done_data(user, now_utc_naive)
        if done_data is None:
            raise SkipHandler()
        from_stored = True

    reminder_id, cycle_due_ts = _parse_done_data(done_data)
    reminder = await reminder_dao.get_owned(reminder_id, user.id) if reminder_id is not None else None
    if reminder is None:
        if from_stored:
            _forget_last_reminder(user)
        raise SkipHandler()

    if from_stored:
        target = _stand_in_notification(
            message, user, done_data, f"{l10n['reminder_prefix']}{reminder.reminder_text}",
            has_media=bool(getattr(reminder, "media_file_id", None)),
        )
    else:
        target = replied

    kind, snooze_action = quick_action
    if kind == "done":
        expected = l10n["btn_done"]
        callback = _QuickCallback(done_data, target, message.from_user)
        await callback_task_done(callback, reminder_dao, habit_event_dao, scheduler_service, user, l10n)
    else:
        if _cycle_already_done(reminder):
            if from_stored:
                _forget_last_reminder(user)
            await message.reply(l10n["already_done"], parse_mode=None)
            return
        expected = l10n["snoozed_toast"]
        cycle = f"_{cycle_due_ts}" if reminder.is_recurring and cycle_due_ts is not None else ""
        callback = _QuickCallback(f"snooze_act_{reminder.id}_{snooze_action}{cycle}", target, message.from_user)
        await callback_snooze_act(callback, reminder_dao, scheduler_service, state, user, l10n)

    if from_stored:
        _forget_last_reminder(user)

    answer_text = callback.answers[-1][0] if callback.answers else None
    if answer_text != expected:
        if answer_text:
            await message.reply(answer_text, parse_mode=None)
        return

    if kind == "done":
        reply = l10n["quick_done_ok"].format(text=reminder.reminder_text)
    else:
        new_time = reminder.snoozed_until if reminder.is_recurring else reminder.execution_time
        friendly = format_time(new_time, user.timezone, user.show_utc_offset, "%H:%M") if new_time else ""
        reply = l10n["quick_snooze_ok"].format(time=friendly, text=reminder.reminder_text)
    await message.reply(reply, parse_mode=None)
