"""Reminder creation wizard: free-text entry -> time selection -> save, plus
the parse-confidence confirmation step and re-opening the time picker from
an existing reminder's edit screen (4.1 — split out of the original
bot/handlers/reminders.py; see bot/handlers/reminders.py's module
docstring for the full module family and why).
"""

import logging
import re
import secrets
from collections import OrderedDict
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytz
from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy.exc import OperationalError

from bot.database.dao.errors import user_message
from bot.database.dao.reminder import ReminderDAO
from bot.database.models import User
from bot.handlers.reminders_shared import (
    _MAX_INPUT,
    _MENU_TEXTS,
    _extract_media,
    _handle_parsed_result,
    _parse_id_suffix,
    _reset_auto_delete,
    _resolve_time_and_respond,
    _save_and_show_edit,
    ensure_draft,
    start_draft,
    time_prompt_context,
)
from bot.keyboards.inline import get_time_selection_keyboard
from bot.services.parser import InputParser
from bot.services.scheduler import SchedulerService
from bot.states.reminder import ReminderWizard
from bot.utils.markdown import escape_markdown
from bot.utils.time_ext import local_time_tomorrow
from bot.utils.timezone import resolve_timezone

router = Router(name="reminders_wizard")
parser = InputParser()
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# FSM: text input
# ---------------------------------------------------------------------------
# NOTE: the "New Task" / "My Tasks" main-menu button handlers live in
# bot/handlers/menu.py (registered on an earlier router) so they can't be
# swallowed by another router's stateful FSM handlers.

# Telegram delivers an album as separate messages, a reminder holds one
# attachment. (chat id, media_group_id) -> the first item had a caption /
# the user has been told that only one item is kept. Lives in memory: the
# items of one album arrive within seconds.
_albums: OrderedDict[tuple[int, str], dict[str, bool]] = OrderedDict()
_MAX_ALBUMS = 200


def _album_key(message: Any) -> tuple[int, str] | None:
    group_id = getattr(message, "media_group_id", None)
    return (message.chat.id, group_id) if group_id else None


def _remember_album(message: Any) -> None:
    key = _album_key(message)
    if key is None:
        return
    known = _albums.setdefault(key, {"caption": False, "told": False})
    known["caption"] = known["caption"] or bool((message.caption or "").strip())
    while len(_albums) > _MAX_ALBUMS:
        _albums.popitem(last=False)


async def _is_album_tail(message: Message) -> bool:
    return _album_key(message) in _albums


# Registered first and for any state: the first item has usually moved the
# dialog on to picking a time already.
@router.message(F.media_group_id, _is_album_tail)
async def handle_album_tail(
    message: Message, state: FSMContext, user: User, l10n: dict[str, Any],
    reminder_dao: ReminderDAO, scheduler_service: SchedulerService,
) -> None:
    known = _albums[_album_key(message)]
    if not known["caption"] and (message.caption or "").strip():
        # The album's phrase sits on a later item: that one is the task, the
        # "when?" asked about the first item is dropped.
        await state.clear()
        handler = handle_forwarded_task if message.forward_origin else handle_media_task
        await handler(message, state, user, l10n, reminder_dao, scheduler_service)
    if not known["told"]:
        known["told"] = True
        await message.answer(l10n["media_album_one_only"], parse_mode=None)


@router.message(StateFilter(None), F.forward_origin)
async def handle_forwarded_task(
    message: Message, state: FSMContext, user: User, l10n: dict[str, Any],
    reminder_dao: ReminderDAO, scheduler_service: SchedulerService,
) -> None:
    """Extract text and/or supported media from a forwarded message and route
    it through the wizard."""
    _remember_album(message)
    text = message.text or message.caption
    media_file_id, media_type, media_label = _extract_media(message, l10n)
    if not text and not media_file_id:
        # An unsupported forwarded payload (e.g. sticker/location/empty mock)
        # with no caption still gets an explicit hint rather than silence.
        await message.answer(l10n.get("text_only_hint", "📝 I can only understand text right now. Send your reminder as a text message."))
        return

    await state.clear()

    origin_name = ""
    fwd = message.forward_origin
    if fwd:
        if fwd.type == "user":
            origin_name = fwd.sender_user.full_name
        elif fwd.type == "hidden_user":
            origin_name = fwd.sender_user_name
        elif fwd.type == "channel":
            origin_name = fwd.chat.title
        elif fwd.type == "chat":
            origin_name = fwd.sender_chat.title if getattr(fwd, "sender_chat", None) else "Group"

    if origin_name:
        prefix = f"👤 {l10n.get('forwarded_from', 'Forwarded from')} {origin_name}:\n"
    else:
        prefix = ""

    if not text:
        fallback_text = f"{prefix}{media_label}".strip()
        result = SimpleNamespace(
            clean_text=fallback_text,
            parsed_datetime=None,
            confidence=0.0,
            parse_source="media",
            rrule_string=None,
            date_only=False,
        )
    else:
        full_text = f"{prefix}{text}".strip()

        if len(full_text) > _MAX_INPUT:
            await message.answer(l10n.get("text_too_long", "❌ Text too long.").format(length=len(full_text), max_length=_MAX_INPUT))
            return

        try:
            result = await parser.parse(full_text, user.timezone, getattr(user, "language", None))
        except ValueError as ve:
            await message.answer(user_message(ve, l10n))
            return
        except OperationalError as e:
            logger.error("DB locked parsing forwarded text for user %s: %s", user.id, e)
            await message.answer(l10n.get("db_busy", "⏳ The database is busy — please try again in a few seconds."))
            return
        except Exception as e:
            logger.error(
                "Parser raised %s on forwarded text for user %s (input_len=%d)",
                type(e).__name__, user.id, len(full_text), exc_info=True,
            )
            await message.answer(l10n.get("parse_error", "Error parsing text"))
            await state.clear()
            return

    try:
        await _handle_parsed_result(
            message, state, user, l10n, result, reminder_dao, scheduler_service,
            media_file_id=media_file_id, media_type=media_type,
        )
    except ValueError as ve:
        await message.answer(user_message(ve, l10n))
    except OperationalError as e:
        logger.error("DB locked handling forwarded text for user %s: %s", user.id, e)
        await message.answer(l10n.get("db_busy", "⏳ The database is busy — please try again in a few seconds."))
    except Exception as e:
        logger.error(
            "_handle_parsed_result raised %s on forwarded text for user %s",
            type(e).__name__, user.id, exc_info=True,
        )
        await message.answer(l10n.get("parse_error", "Error parsing text"))
        await state.clear()


@router.message(ReminderWizard.entering_text, F.photo | F.document | F.video | F.audio)
@router.message(StateFilter(None), F.photo | F.document | F.video | F.audio)
async def handle_media_task(
    message: Message, state: FSMContext, user: User, l10n: dict[str, Any],
    reminder_dao: ReminderDAO, scheduler_service: SchedulerService,
) -> None:
    """Create a reminder from a direct photo/document/video/audio message.

    If a caption is present, parse it just like a text reminder; otherwise use
    a short attachment label and open the time-selection keyboard directly.
    """
    _remember_album(message)
    media_file_id, media_type, media_label = _extract_media(message, l10n)
    if not media_file_id:
        await message.answer(l10n.get("text_only_hint", "📝 I can only understand text right now. Send your reminder as a text message."))
        return

    caption = (message.caption or "").strip()
    if caption:
        if len(caption) > _MAX_INPUT:
            await message.answer(l10n.get("text_too_long", "❌ Text too long.").format(length=len(caption), max_length=_MAX_INPUT))
            return
        try:
            result = await parser.parse(caption, user.timezone, getattr(user, "language", None))
        except ValueError as ve:
            await message.answer(user_message(ve, l10n))
            return
        except OperationalError as e:
            logger.error("DB locked parsing media caption for user %s: %s", user.id, e)
            await message.answer(l10n.get("db_busy", "⏳ The database is busy — please try again in a few seconds."))
            return
        except Exception as e:
            logger.error(
                "Parser raised %s on media caption for user %s (input_len=%d)",
                type(e).__name__, user.id, len(caption), exc_info=True,
            )
            await message.answer(l10n["parse_error"])
            return
        if not (result.clean_text or "").strip():
            result = SimpleNamespace(**{**vars(result), "clean_text": media_label})
    else:
        result = SimpleNamespace(
            clean_text=media_label,
            parsed_datetime=None,
            confidence=0.0,
            parse_source="media",
            rrule_string=None,
            date_only=False,
        )

    try:
        await _handle_parsed_result(
            message, state, user, l10n, result, reminder_dao, scheduler_service,
            media_file_id=media_file_id, media_type=media_type,
        )
    except ValueError as ve:
        await message.answer(user_message(ve, l10n))
    except OperationalError as e:
        logger.error("DB locked handling media task for user %s: %s", user.id, e)
        await message.answer(l10n.get("db_busy", "⏳ The database is busy — please try again in a few seconds."))
    except Exception as e:
        logger.error(
            "_handle_parsed_result raised %s on media task for user %s",
            type(e).__name__, user.id, exc_info=True,
        )
        await message.answer(l10n["parse_error"])


# Every callback_data shape that names exactly one task: saved-task cards,
# the edit keyboard, and a fired reminder's notification (done/not today/
# not relevant/snooze — B-06: a recurring task's notification has no
# del_task_ button, so replying to it used to create a NEW task instead).
_CARD_ID_PREFIXES = (
    "task_settings_", "del_task_", "edit_edit_", "edit_delete_",
    "done_task_", "not_today_", "not_relevant_", "snooze_show_", "snooze_act_",
    "focus_start_", "focus_cancel_", "edit_pre_menu_",
)
# ux: actions that only ever appear on a task LIST, never on one task's card.
_LIST_ONLY_UX_ACTIONS = frozenset({"done", "detail", "habitdone", "habitundo", "undone", "undelete"})
_LEADING_ID_RE = re.compile(r"\d+")


def _reminder_id_from_card(replied: Message | None) -> int | None:
    """Step 12: the reminder a bot card refers to, read from the card's own
    inline keyboard — no message-id -> reminder mapping to store or lose on
    restart. None if the replied message isn't the card of exactly ONE task.

    B-05: a task list carries ux: buttons for every task on the page; it
    used to resolve to the FIRST task, so replying to the list with a new
    phrase silently rescheduled task #1. List-only buttons now disqualify
    the message, and buttons naming more than one task are ambiguous."""
    markup = getattr(replied, "reply_markup", None)
    if replied is None or not markup:
        return None
    ids: set[int] = set()
    for row in markup.inline_keyboard:
        for button in row:
            data = button.callback_data or ""
            if data.startswith("ux:"):
                parts = data.split(":")
                if len(parts) < 5:
                    continue
                if parts[3] in _LIST_ONLY_UX_ACTIONS:
                    return None
                if parts[4].isdigit():
                    ids.add(int(parts[4]))
                continue
            for prefix in _CARD_ID_PREFIXES:
                if data.startswith(prefix):
                    match = _LEADING_ID_RE.match(data, len(prefix))
                    if match:
                        ids.add(int(match.group(0)))
                    break
    return ids.pop() if len(ids) == 1 else None


@router.message(StateFilter(None), F.text, F.reply_to_message, ~F.text.startswith("/"))
async def handle_reply_to_card(
    message: Message, state: FSMContext, user: User, l10n: dict[str, Any],
    reminder_dao: ReminderDAO, scheduler_service: SchedulerService,
) -> None:
    """Step 12 (2026-09-26 audit remediation): replying to a task card with
    a time phrase ("в пятницу в 18") changes THAT task's time instead of
    creating a new task. Same parser routing as creation/manual entry
    (_resolve_time_and_respond), so a date without an hour asks for the
    hour rather than guessing. A reply to anything that isn't a known task
    card of this user falls through to normal task creation."""
    replied = message.reply_to_message
    reminder_id = _reminder_id_from_card(replied)
    if reminder_id is None:
        await handle_task_text(message, state, user, l10n, reminder_dao, scheduler_service)
        return

    reminder = await reminder_dao.get_owned(reminder_id, user.id)
    if not reminder:
        await message.answer(l10n["item_not_found"])
        return
    if len(message.text) > _MAX_INPUT:
        await message.answer(l10n.get("text_too_long", "❌ Text too long.").format(length=len(message.text), max_length=_MAX_INPUT))
        return

    try:
        result = await parser.parse(message.text, user.timezone, getattr(user, "language", None))
    except OperationalError as e:
        logger.error("DB locked parsing card reply for user %s: %s", user.id, e)
        await message.answer(l10n.get("db_busy", "⏳ The database is busy — please try again in a few seconds."))
        return
    except Exception as e:
        logger.error("Parser raised %s on card reply for user %s", type(e).__name__, user.id, exc_info=True)
        await message.answer(l10n["parse_error"])
        return

    await state.clear()
    await state.update_data(
        edit_reminder_id=reminder.id, text=reminder.reminder_text,
        tags=reminder.tags, priority=reminder.priority,
    )
    if getattr(reminder, "is_recurring", False):
        await state.update_data(scope_candidate={"time": result.parsed_datetime.isoformat() if result.parsed_datetime else None, "date_only": bool(getattr(result, "date_only", False)), "confidence": float(getattr(result, "confidence", 0))})
        await _show_scope(message, state, reminder, l10n)
        return
    if not result.parsed_datetime:
        # Ambiguous: ask for the time of THIS task, never start a new one.
        await state.set_state(ReminderWizard.choosing_time)
        draft_id = await start_draft(state)
        await message.answer(
            l10n["ask_time"].format(text=escape_markdown(reminder.reminder_text)),
            reply_markup=get_time_selection_keyboard(user.timezone, l10n, user.show_utc_offset, draft_id=draft_id),
        )
        return

    await _resolve_time_and_respond(
        message, state, user, l10n, result, reminder_dao, scheduler_service, reminder.reminder_text,
    )


@router.message(ReminderWizard.entering_text, F.text)
# 2.5: ~F.text.startswith("/") here (only on the StateFilter(None) idle
# registration, not the entering_text one above — a user who explicitly
# tapped "+ New Task" is unambiguously trying to enter a task, stray
# leading slash or not) is not just about unknown commands. Without it,
# THIS catch-all — checked before any router registered later, including
# reminders_listing.py's own Command("find") — swallowed every slash
# command not already handled by an earlier TOP-LEVEL router (admin/
# commands/donate/menu/settings/habits, all included before reminders_
# router in bot/handlers/__init__.py): /find, sent from an idle chat, was
# silently misparsed into "task: '/find milk'. When to remind?" instead of
# ever reaching cmd_find. Verified empirically against the full router
# tree before this fix.
@router.message(StateFilter(None), F.text, ~F.text.startswith("/"))
async def handle_task_text(
    message: Message, state: FSMContext, user: User, l10n: dict[str, Any],
    reminder_dao: ReminderDAO, scheduler_service: SchedulerService,
) -> None:
    """Catch-all: parse any text message as a potential reminder."""
    if message.text in _MENU_TEXTS:
        return
    if len(message.text) > _MAX_INPUT:
        await message.answer(l10n.get("text_too_long", "❌ Text too long.").format(length=len(message.text), max_length=_MAX_INPUT))
        return

    try:
        result = await parser.parse(message.text, user.timezone, getattr(user, "language", None))
    except ValueError as ve:
        await message.answer(user_message(ve, l10n))
        return
    except OperationalError as e:
        # A locked sqlite file (several per-minute cron jobs share it — see
        # bot/database/engine.py's WAL/busy_timeout comment) has nothing to
        # do with what the user typed; "check the format" would be actively
        # misleading here.
        logger.error("DB locked parsing message for user %s: %s", user.id, e)
        await message.answer(l10n.get("db_busy", "⏳ The database is busy — please try again in a few seconds."))
        return
    except Exception as e:
        # Reminder text can carry medical/personal/otherwise sensitive
        # content — never log the raw or cleaned text itself. Length plus
        # the exception's type name is enough to tell a genuine parser
        # regression from an unrelated failure downstream in
        # _handle_parsed_result (DB write, scheduler) without exposing
        # what the user wrote.
        logger.error(
            "Parser raised %s for user %s (input_len=%d)",
            type(e).__name__, user.id, len(message.text), exc_info=True,
        )
        await message.answer(l10n["parse_error"])
        return

    logger.info(
        "Parsed message for user %s: input_len=%d clean_len=%d dt_found=%s confidence=%.2f",
        user.id,
        len(message.text),
        len(result.clean_text),
        result.parsed_datetime is not None,
        result.confidence,
    )

    try:
        await _handle_parsed_result(message, state, user, l10n, result, reminder_dao, scheduler_service)
    except ValueError as ve:
        await message.answer(user_message(ve, l10n))
    except OperationalError as e:
        logger.error("DB locked handling message for user %s: %s", user.id, e)
        await message.answer(l10n.get("db_busy", "⏳ The database is busy — please try again in a few seconds."))
    except Exception as e:
        logger.error(
            "_handle_parsed_result raised %s for user %s (input_len=%d)",
            type(e).__name__, user.id, len(message.text), exc_info=True,
        )
        await message.answer(l10n["parse_error"])


# ---------------------------------------------------------------------------
# FSM: time selection
# ---------------------------------------------------------------------------

@router.message(ReminderWizard.choosing_time, F.text)
async def state_choosing_time_text_input(
    message: Message, state: FSMContext, user: User, l10n: dict[str, Any],
    reminder_dao: ReminderDAO, scheduler_service: SchedulerService,
) -> None:
    """Accept a typed time expression while the time-selection keyboard is
    showing. Without this, a user who types instead of tapping a button —
    including after tapping "⌨️ Enter manually", whose only purpose is to
    invite exactly that — got no response at all: no error, no retry
    prompt, nothing.

    The task description is already fixed in `state` from the step that led
    here (_handle_parsed_result or callback_edit_edit / callback_snooze_act);
    this only extracts a datetime from the typed text, discarding whatever
    `parser.parse` produced as clean_text.
    """
    if message.text in _MENU_TEXTS:
        return
    if len(message.text) > _MAX_INPUT:
        await message.answer(l10n.get("text_too_long", "❌ Text too long.").format(length=len(message.text), max_length=_MAX_INPUT))
        return

    try:
        result = await parser.parse(message.text, user.timezone, getattr(user, "language", None))
    except OperationalError as e:
        logger.error("DB locked parsing time input for user %s: %s", user.id, e)
        await message.answer(l10n.get("db_busy", "⏳ The database is busy — please try again in a few seconds."))
        return
    except Exception as e:
        logger.error(
            "Parser raised %s on time input for user %s (input_len=%d)",
            type(e).__name__, user.id, len(message.text), exc_info=True,
        )
        await message.answer(l10n["parse_error"])
        return

    data = await state.get_data()
    display_text = data.get("text") or l10n.get("task_untitled", "Untitled task")
    if not result.parsed_datetime:
        base_date, day_note = await time_prompt_context(state, user, l10n, display_text)
        retry_text = l10n.get("choosing_time_retry", "🕒 I couldn't find a time in that. Try again, e.g. `18:30` or `tomorrow at 9`.")
        await message.answer(
            f"{retry_text}\n\n{day_note}" if day_note else retry_text,
            reply_markup=get_time_selection_keyboard(
                user.timezone, l10n, user.show_utc_offset, base_date=base_date,
                draft_id=await ensure_draft(state),
            ),
        )
        return

    # Same router task creation goes through (_resolve_time_and_respond) —
    # step 3, 2026-09-26 audit remediation: typing "понедельник" here used
    # to save outright at whatever filler time dateparser invented for the
    # missing hour, instead of asking for one like the creation flow did.
    await _resolve_time_and_respond(
        message, state, user, l10n, result, reminder_dao, scheduler_service, display_text,
    )


async def _draft_matches(callback: CallbackQuery, state: FSMContext, l10n: dict[str, Any], draft_id: str) -> bool:
    """True when the pressed button belongs to the current FSM draft. Otherwise
    nothing is changed: the user gets the "expired" alert and the old
    message loses its keyboard (Telegram errors ignored)."""
    if draft_id and (await state.get_data()).get("draft_id") == draft_id:
        return True
    await callback.answer(l10n["context_expired"], show_alert=True)
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except (TelegramAPIError, AttributeError):
        pass
    return False


async def _delete_or_clear_markup(message: Any) -> None:
    if message is None:
        return
    try:
        await message.delete()
    except TelegramBadRequest:
        try:
            await message.edit_reply_markup(reply_markup=None)
        except (TelegramBadRequest, AttributeError):
            pass


async def _clear_markup_safe(message: Any) -> None:
    if message is None or not hasattr(message, "edit_reply_markup"):
        return
    try:
        await message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass


@router.callback_query(ReminderWizard.choosing_time, F.data.regexp(r"^t[dftm]:"))
async def callback_time_selected(
    callback: CallbackQuery, state: FSMContext, user: User, l10n: dict[str, Any],
    reminder_dao: ReminderDAO, scheduler_service: SchedulerService,
) -> None:
    """Resolve the chosen time option and persist the reminder.

    callback_data: ``td:<draft>:<minutes>``, ``tf:<draft>:<epoch>``,
    ``tt:<draft>``, ``tm:<draft>`` — the draft token must match the FSM's."""
    parts = callback.data.split(":")
    kind = parts[0]
    if len(parts) < 2 or not await _draft_matches(callback, state, l10n, parts[1]):
        return
    try:
        tz = resolve_timezone(user.timezone)
    except Exception:
        tz = pytz.UTC
    now = datetime.now(tz)
    execution_time = None

    if kind in ("td", "tf"):
        try:
            if kind == "td":
                execution_time = now + timedelta(minutes=int(parts[2]))
            else:
                execution_time = datetime.fromtimestamp(int(parts[2]), tz)
        except (ValueError, IndexError, OverflowError, OSError):
            # B-17: callback_data is client-controlled — a malformed value
            # gets the specific "invalid action" alert, not a generic error.
            return await callback.answer(l10n["invalid_action"], show_alert=True)
    elif kind == "tt":
        # 1.3: DST-safe — see local_time_tomorrow's docstring for why this
        # replaced a plain now.replace(hour=9, ...) + timedelta(days=1).
        execution_time = local_time_tomorrow(user.timezone, 9)
    elif kind == "tm":
        # Used to state.clear() here, discarding the task text and (for an
        # edit/snooze) edit_reminder_id, and prompting the user to "try
        # again" with no working way to actually enter a time —
        # state_choosing_time_text_input didn't exist yet. Now that it does,
        # stay in choosing_time: the state data survives, and the next thing
        # the user types is picked up as a time expression by that handler.
        await callback.answer()
        await callback.message.edit_text(l10n["try_again_manual"], reply_markup=None)
        return

    if execution_time:
        await state.update_data(execution_time=execution_time.isoformat())
        await callback.answer()
        await _delete_or_clear_markup(callback.message)
        await _save_and_show_edit(callback.message, state, l10n, user, reminder_dao, scheduler_service)
    else:
        await callback.answer(l10n.get("parse_error", "❌ Unknown option"), show_alert=True)
        await state.clear()


@router.callback_query(ReminderWizard.choosing_time, F.data.startswith("time_"))
@router.callback_query(ReminderWizard.confirming_parse, F.data.startswith("parse_confirm_"))
async def callback_legacy_wizard_button(callback: CallbackQuery, l10n: dict[str, Any]) -> None:
    """Buttons from before draft binding carry no draft token: they cannot be
    tied to the current draft, so they change nothing."""
    await callback.answer(l10n["context_expired"], show_alert=True)
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except (TelegramAPIError, AttributeError):
        pass


def _parse_confirm_parts(data: str) -> tuple[str, str]:
    parts = data.split(":")
    return (parts[1] if len(parts) > 1 else ""), (parts[2] if len(parts) > 2 else "")


@router.callback_query(ReminderWizard.confirming_parse, F.data.regexp(r"^pc:[^:]*:y$"))
async def callback_parse_confirm_yes(
    callback: CallbackQuery,
    state: FSMContext,
    user: User,
    l10n: dict[str, Any],
    reminder_dao: ReminderDAO,
    scheduler_service: SchedulerService,
) -> None:
    if not await _draft_matches(callback, state, l10n, _parse_confirm_parts(callback.data)[0]):
        return
    await callback.answer()
    await _delete_or_clear_markup(callback.message)
    await _save_and_show_edit(callback.message, state, l10n, user, reminder_dao, scheduler_service)


@router.callback_query(ReminderWizard.confirming_parse, F.data.regexp(r"^pc:[^:]*:t$"))
async def callback_parse_confirm_pick_time(
    callback: CallbackQuery,
    state: FSMContext,
    user: User,
    l10n: dict[str, Any],
) -> None:
    if not await _draft_matches(callback, state, l10n, _parse_confirm_parts(callback.data)[0]):
        return
    data = await state.get_data()
    text = data.get("text", l10n.get("task_untitled", "Untitled task"))
    await state.set_state(ReminderWizard.choosing_time)
    await callback.message.edit_text(
        l10n["ask_time"].format(text=escape_markdown(text)),
        reply_markup=get_time_selection_keyboard(
            user.timezone, l10n, user.show_utc_offset, draft_id=data["draft_id"],
        ),
    )
    await callback.answer()


@router.callback_query(ReminderWizard.confirming_parse, F.data.regexp(r"^pc:[^:]*:x$"))
async def callback_parse_confirm_cancel(callback: CallbackQuery, state: FSMContext, l10n: dict[str, Any]) -> None:
    if not await _draft_matches(callback, state, l10n, _parse_confirm_parts(callback.data)[0]):
        return
    await state.clear()
    await callback.message.edit_text(l10n.get("cmd_cancel", "Reminder creation cancelled."), reply_markup=None)
    await callback.answer()


@router.message(ReminderWizard.confirming_parse, F.text)
async def state_confirming_parse_new_text(
    message: Message, state: FSMContext, user: User, l10n: dict[str, Any],
    reminder_dao: ReminderDAO, scheduler_service: SchedulerService,
) -> None:
    """User typed new text instead of tapping a confirm button — treat it as a fresh task."""
    await state.clear()
    await handle_task_text(message, state, user, l10n, reminder_dao, scheduler_service)


# ---------------------------------------------------------------------------
# Edit keyboard callbacks
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("edit_edit_"))
async def callback_edit_edit(
    callback: CallbackQuery, reminder_dao: ReminderDAO, state: FSMContext, l10n: dict[str, Any], user: User
) -> None:
    _reset_auto_delete(callback.message)
    reminder_id = _parse_id_suffix(callback.data, "edit_edit_")
    if reminder_id is None:
        return await callback.answer(l10n["invalid_action"], show_alert=True)
    reminder = await reminder_dao.get_owned(reminder_id, user.id)
    if not reminder:
        return await callback.answer(l10n["item_not_found"], show_alert=True)
    await state.set_state(ReminderWizard.choosing_time)
    # 4.3: carry the existing tags/priority forward — this flow only
    # changes the time, so _save_and_show_edit must not wipe them.
    await state.update_data(
        edit_reminder_id=reminder.id,
        text=reminder.reminder_text,
        tags=reminder.tags,
        priority=reminder.priority,
    )
    await state.update_data(is_snooze_mode=False, series_confirmed=False, scope_candidate=None)
    draft_id = await start_draft(state)
    if getattr(reminder, "is_recurring", False):
        await _show_scope(callback.message, state, reminder, l10n)
        await callback.answer()
        return
    await callback.message.edit_text(
        l10n["ask_time"].format(text=escape_markdown(reminder.reminder_text)),
        reply_markup=get_time_selection_keyboard(user.timezone, l10n, draft_id=draft_id),
    )
    await callback.answer()



async def _show_scope(message, state, reminder, l10n):
    await state.set_state(ReminderWizard.choosing_scope)
    builder = InlineKeyboardBuilder()
    nonce=secrets.token_hex(4)
    await state.update_data(scope_nonce=nonce)
    builder.button(text=l10n["scope_one"], callback_data=f"edit_scope:{nonce}:one")
    builder.button(text=l10n["scope_all"], callback_data=f"edit_scope:{nonce}:all")
    builder.button(text=l10n["btn_cancel"], callback_data="cancel_wizard")
    await message.answer(l10n["scope_prompt"].format(text=reminder.reminder_text), reply_markup=builder.adjust(1).as_markup(), parse_mode=None)


@router.callback_query(ReminderWizard.choosing_scope, F.data.startswith("edit_scope:"))
async def callback_edit_scope(callback: CallbackQuery, state: FSMContext, user: User, reminder_dao: ReminderDAO, scheduler_service: SchedulerService, l10n: dict[str, Any]) -> None:
    data = await state.get_data()
    parts=callback.data.split(":")
    if len(parts)!=3 or parts[1]!=data.get("scope_nonce") or parts[2] not in {"one","all"}:
        return await callback.answer(l10n["invalid_action"],show_alert=True)
    await state.update_data(scope_nonce=None)
    reminder = await reminder_dao.get_owned(data.get("edit_reminder_id"), user.id)
    if not reminder:
        await _clear_markup_safe(callback.message)
        return await callback.answer(l10n["item_not_found"], show_alert=True)
    await _clear_markup_safe(callback.message)
    await state.update_data(is_snooze_mode=parts[2] == "one", series_confirmed=False)
    candidate = data.get("scope_candidate")
    await state.set_state(ReminderWizard.choosing_time)
    if candidate and candidate.get("time"):
        result = SimpleNamespace(parsed_datetime=datetime.fromisoformat(candidate["time"]), date_only=candidate["date_only"], confidence=candidate["confidence"])
        await _resolve_time_and_respond(callback.message, state, user, l10n, result, reminder_dao, scheduler_service, reminder.reminder_text)
    else:
        await callback.message.answer(l10n["ask_time"].format(text=escape_markdown(reminder.reminder_text)), reply_markup=get_time_selection_keyboard(user.timezone, l10n, draft_id=await ensure_draft(state)))
    await callback.answer()


@router.callback_query(ReminderWizard.confirming_schedule, F.data.startswith("series_confirm:"))
async def callback_series_confirm(callback: CallbackQuery, state: FSMContext, user: User, reminder_dao: ReminderDAO, scheduler_service: SchedulerService, l10n: dict[str, Any]) -> None:
    data=await state.get_data()
    if callback.data != f"series_confirm:{data.get('series_nonce')}":
        return await callback.answer(l10n["invalid_action"],show_alert=True)
    task=await reminder_dao.get_owned(data.get("edit_reminder_id"),user.id)
    if not task or task.rrule_string!=data.get("series_rule") or user.timezone!=data.get("series_zone"):
        return await callback.answer(l10n["invalid_action"],show_alert=True)
    await state.update_data(series_confirmed=True,series_nonce=None)
    await _clear_markup_safe(callback.message)
    await _save_and_show_edit(callback.message, state, l10n, user, reminder_dao, scheduler_service)
    await callback.answer()
