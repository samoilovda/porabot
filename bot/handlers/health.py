"""The owner's private health diary: food, water, sleep, gym, activity.

Access: both observers of this router carry HealthOwnerFilter, so for anyone
but ADMIN_ID these handlers do not exist — their updates fall through to the
rest of the bot exactly as before the diary was added.

How the diary and one-phrase reminders stay apart:
  - Typed phrases reach the diary only in the explicit HealthDiary.active
    state (the "🩺" menu button or /health), or as `/health <phrase>`.
  - The state is dropped after 30 quiet minutes (HealthModeMiddleware), by
    any main-menu button, /cancel, /start or "Close".
  - In diary mode a quick reply to a fired reminder ("+", "+30"), a reply to
    a task card and a forwarded message keep their usual meaning.
  - A phrase that reads like a plan is kept but never guessed into a type;
    "⏰ It is a reminder" hands it over to the normal reminder flow.
Inline buttons work in any state and never switch the mode on by themselves.
"""

import logging
import re
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from typing import Any, Optional

from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command, CommandObject, Filter, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Chat, InlineKeyboardMarkup, Message

from bot.database.dao.errors import ReminderValidationError, user_message
from bot.database.dao.habit_event import HabitEventDAO
from bot.database.dao.health import HealthDAO
from bot.database.dao.reminder import ReminderDAO
from bot.database.models import HealthEntry, User
from bot.handlers.habits import HabitState
from bot.handlers.health_common import HealthOwnerFilter, Screen, reply, resume_mode, set_mode, show
from bot.handlers.health_gym import finish_list_edit, typed_in_training, undo_in_training
from bot.handlers.reminders_quick_reply import handle_quick_reply, parse_quick_reply
from bot.handlers.reminders_wizard import (
    _reminder_id_from_card,
    handle_forwarded_task,
    handle_reply_to_card,
    handle_task_text,
)
from bot.keyboards import health as kb
from bot.lexicon import MENU_BUTTON_TEXTS_BY_KEY
from bot.services import speech
from bot.services.health_access import gym_screen_url
from bot.services.health_diary import ICONS, HealthDiaryService, Saved, format_day
from bot.services.health_gym import GymService
from bot.services.health_morning import MorningExercise
from bot.services.health_parser import KINDS, is_undo, parse_clock_input
from bot.services.health_weekly import WeeklySummary
from bot.services.scheduler import SchedulerService
from bot.states.health import HealthDiary, is_health_state
from bot.utils.telegram import safe_edit_text

logger = logging.getLogger(__name__)

router = Router(name="health")
router.message.filter(HealthOwnerFilter())
router.callback_query.filter(HealthOwnerFilter())

_EDITING = (HealthDiary.editing_time.state, HealthDiary.editing_text.state)


# ---------------------------------------------------------------------------
# Screens
# ---------------------------------------------------------------------------

async def _home_screen(service: HealthDiaryService, state: FSMContext, l10n: dict[str, Any]) -> Screen:
    writing = is_health_state(await state.get_state())
    hint = l10n["health_mode_on"] if writing else l10n["health_mode_off"]
    return f"{await service.today_brief(l10n)}\n\n{hint}", kb.home_keyboard(
        l10n, writing=writing, morning_done=await MorningExercise(service).done_today(),
        gym_url=gym_screen_url(service.user.id),
    )


async def _saved_screen(service: HealthDiaryService, saved: Saved, l10n: dict[str, Any], *, task=False) -> Screen:
    entry = saved.entry
    text = service.describe(entry, l10n)
    if entry.kind == "unsorted":
        question = l10n["health_ask_kind_task" if task else "health_ask_kind"]
        return f"{text}\n\n{question}", kb.kind_keyboard(entry, l10n, task_first=task)
    if saved.status in ("already_open", "already_up"):
        text += f"\n\n{l10n['health_' + saved.status]}"
    elif saved.status == "corrected":
        text = f"{l10n['health_corrected']}\n{text}"
    if context := await service.exercise_context(entry, l10n):
        text += f"\n{context}"
    return text, kb.saved_keyboard(entry, l10n, status=saved.status)


async def _record(service: HealthDiaryService, text: str, l10n: dict[str, Any]) -> Screen:
    """Store a typed phrase and build the single reply to it."""
    parsed = await service.parser.parse(text, service.now_local)
    if len(parsed) == 1 and not parsed[0].sets and not parsed[0].duration_sec:
        if parsed[0].kind in ("workout", "unsorted") and (found := await service.exercise_lookup(text, l10n)):
            return found, kb.home_only_keyboard(l10n)
    saved = [await service.save(item) for item in parsed]
    gym = GymService(service)
    if workout := await gym.active():
        await gym.adopt(workout, [s.entry for s in saved])
    if len(saved) == 1:
        screen = await _saved_screen(service, saved[0], l10n, task=parsed[0].looks_like_task)
    else:
        lines = []
        for item in saved:
            lines.append(service.describe(item.entry, l10n) if len(saved) <= 10 else
                         f"{ICONS[item.entry.kind]} {service.entry_line(item.entry, l10n)}")
            if len(saved) <= 10 and (context := await service.exercise_context(item.entry, l10n)):
                lines[-1] += f"\n{context}"
        text = "\n\n".join(lines)
        if len(text) > 3500:
            text = text[:3500] + "…"
        if any(s.entry.kind == "unsorted" for s in saved):
            text += f"\n\n{l10n['health_several_unsorted']}"
        screen = text, kb.several_keyboard([(s.entry, _label(service, s.entry, l10n)) for s in saved], l10n)
    if workout:
        back = [kb.gym_back_row(l10n)]
        screen = screen[0], InlineKeyboardMarkup(inline_keyboard=back + screen[1].inline_keyboard)
    # Durable before the reply says "saved".
    await service.dao.session.commit()
    return screen


def _label(service: HealthDiaryService, entry: HealthEntry, l10n: dict[str, Any]) -> str:
    return f"{ICONS[entry.kind]} {service.entry_line(entry, l10n, limit=40)}"


async def _records_screen(service: HealthDiaryService, day: date, page: int, l10n: dict[str, Any]) -> Screen:
    entries = await service.dao.for_dates(service.user.id, day.isoformat(), day.isoformat())
    labelled = [
        (e, f"{service.to_local(e.occurred_at):%H:%M} {_label(service, e, l10n)}") for e in reversed(entries)
    ]
    text = l10n["health_records_title"].format(date=format_day(day, l10n)) if entries else l10n["health_empty"]
    return text, kb.records_keyboard(labelled, day, page, l10n)


# ---------------------------------------------------------------------------
# Opening
# ---------------------------------------------------------------------------

@router.message(F.text.in_(MENU_BUTTON_TEXTS_BY_KEY["btn_health"]))
async def open_diary(
    message: Message, state: FSMContext, user: User, health_dao: HealthDAO, l10n: dict[str, Any]
) -> None:
    service = HealthDiaryService(health_dao, user)
    await resume_mode(state, service)
    await reply(message, await _home_screen(service, state, l10n))


@router.message(Command("health"))
async def cmd_health(
    message: Message, command: CommandObject, state: FSMContext, user: User, health_dao: HealthDAO,
    l10n: dict[str, Any],
) -> None:
    """`/health` opens the diary; `/health жим 60 3х8` records one phrase
    without entering the mode (or disturbing another flow)."""
    if command.args:
        await reply(message, await _record(HealthDiaryService(health_dao, user), command.args, l10n))
        return
    await open_diary(message, state, user, health_dao, l10n)


# ---------------------------------------------------------------------------
# Typed phrases
# ---------------------------------------------------------------------------

@router.message(StateFilter(HealthDiary), F.forward_origin)
async def forwarded_in_diary(
    message: Message, state: FSMContext, user: User, l10n: dict[str, Any],
    reminder_dao: ReminderDAO, scheduler_service: SchedulerService,
) -> None:
    await handle_forwarded_task(message, state, user, l10n, reminder_dao, scheduler_service)


@router.message(StateFilter(HealthDiary), F.text, ~F.text.startswith("/"))
async def phrase_in_diary(
    message: Message, state: FSMContext, user: User, health_dao: HealthDAO, reminder_dao: ReminderDAO,
    habit_event_dao: HabitEventDAO, scheduler_service: SchedulerService, l10n: dict[str, Any],
) -> None:
    current = await state.get_state()
    # During a workout a bare "30" is repetitions; "+30" is still a snooze.
    sets_first = (
        current == HealthDiary.training.state and message.reply_to_message is None and message.text.strip()[:1].isdigit()
    )
    if not sets_first and (quick := parse_quick_reply(message.text)):
        try:
            await handle_quick_reply(
                message, quick, state, user, l10n, reminder_dao, habit_event_dao, scheduler_service
            )
            return
        except SkipHandler:
            pass  # no recent reminder to apply it to
    if _reminder_id_from_card(message.reply_to_message) is not None:
        await handle_reply_to_card(message, state, user, l10n, reminder_dao, scheduler_service)
        return

    service = HealthDiaryService(health_dao, user)
    if current == HealthDiary.editing_list.state:
        await finish_list_edit(message, state, service, l10n)
        return
    if current in _EDITING:
        await _finish_edit(message, state, service, current, l10n)
        return
    if is_undo(message.text):
        latest = await health_dao.latest(user.id)
        if current == HealthDiary.training.state and await undo_in_training(message, service, latest, l10n):
            return
        text = await _undo(service, latest, l10n)
        await reply(message, (text, kb.home_only_keyboard(l10n)))
        return
    if current == HealthDiary.training.state and await typed_in_training(message, service, l10n):
        return
    await reply(message, await _record(service, message.text, l10n))


async def _finish_edit(
    message: Message, state: FSMContext, service: HealthDiaryService, current: Optional[str], l10n: dict[str, Any]
) -> None:
    data = await state.get_data()
    entry = await service.dao.get_owned(data.get("health_entry_id", 0), service.user.id)
    if entry is None:
        await resume_mode(state, service)
        await message.answer(l10n["item_not_found"], parse_mode=None)
        return
    if current == HealthDiary.editing_time.state:
        clock = parse_clock_input(message.text)
        if clock is None:
            await message.answer(l10n["health_bad_time"], parse_mode=None)
            return
        if not await service.set_time(entry, data.get("health_field", "s"), clock):
            await message.answer(l10n["health_impossible_time"], parse_mode=None)
            return
    elif not await service.set_text(entry, message.text):
        await message.answer(l10n["health_one_record"], parse_mode=None)
        return
    text = service.describe(entry, l10n)
    # The FSM row lives in the same SQLite file but is written through another
    # session: release this transaction's write lock first.
    await service.dao.session.commit()
    await resume_mode(state, service)
    await reply(message, (text, kb.entry_keyboard(entry, l10n)))


# ---------------------------------------------------------------------------
# Voice notes: recognised on this server, then read like a typed phrase
# ---------------------------------------------------------------------------

_SENTENCE_END_RE = re.compile(r"(?<=[^\d\s])[.!?…]+(?:\s+|$)")
_VOICE_LANGS = ("ru", "en", "es", "pt")


def transcript_lines(text: str) -> str:
    """Whisper writes sentences; the diary reads one record per line."""
    return "\n".join(line.strip() for line in _SENTENCE_END_RE.split(text) if line.strip())


# An audio FILE outside the diary is an ordinary attachment to a reminder.
@router.message(StateFilter(HealthDiary.active, HealthDiary.training), F.audio, ~F.forward_origin)
@router.message(StateFilter(None, HealthDiary.active, HealthDiary.training), F.voice, ~F.forward_origin)
async def voice_in_diary(message: Message, user: User, health_dao: HealthDAO, l10n: dict[str, Any]) -> None:
    """A voice note from the owner, in diary mode or outside any flow. The
    bot has no other use for voice, so it needs no mode; it does not switch
    the mode on either."""
    media = message.voice or message.audio
    if not speech.is_configured():
        await message.answer(l10n["health_voice_off"], parse_mode=None)
        return
    if (media.duration or 0) > speech.MAX_VOICE_SEC:
        await message.answer(l10n["health_voice_too_long"], parse_mode=None)
        return
    progress = await message.answer(l10n["health_voice_listening"], parse_mode=None)
    try:
        buffer = BytesIO()
        await message.bot.download(media, destination=buffer)
        name = getattr(media, "file_name", None) or "voice.ogg"
        language = user.language if user.language in _VOICE_LANGS else None
        heard = await speech.transcribe(buffer.getvalue(), name, language)
    except Exception as exc:  # network, Telegram download or the service itself
        logger.warning("voice note not recognised: %s", type(exc).__name__)
        await safe_edit_text(progress, l10n["health_voice_failed"], parse_mode=None)
        return
    phrase = transcript_lines(heard)
    if not phrase:
        await safe_edit_text(progress, l10n["health_voice_empty"], parse_mode=None)
        return
    text, markup = await _record(HealthDiaryService(health_dao, user), phrase, l10n)
    heard_line = l10n["health_voice_heard"].format(text=heard)
    await safe_edit_text(progress, f"{heard_line}\n\n{text}", reply_markup=markup, parse_mode=None)


@router.message(StateFilter(HealthDiary), ~F.text, ~F.pinned_message)
async def non_text_in_diary(message: Message, l10n: dict[str, Any]) -> None:
    await message.answer(l10n["health_text_only"], parse_mode=None)


async def _undo(service: HealthDiaryService, entry: Optional[HealthEntry], l10n: dict[str, Any]) -> str:
    if entry is None:
        return l10n["health_nothing_to_undo"]
    line = f"{ICONS[entry.kind]} {service.entry_line(entry, l10n)}"
    result = await service.undo(entry)
    if result == "reopened":
        line = f"{ICONS[entry.kind]} {service.entry_line(entry, l10n)}"
    await service.dao.session.commit()
    return l10n["health_reopened" if result == "reopened" else "health_undone"].format(record=line)


# ---------------------------------------------------------------------------
# Buttons without a record
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "hd:home")
async def cb_home(callback: CallbackQuery, state: FSMContext, user: User, health_dao: HealthDAO, l10n: dict[str, Any]):
    service = HealthDiaryService(health_dao, user)
    if await state.get_state() in (*_EDITING, HealthDiary.editing_list.state):
        await resume_mode(state, service)  # walked away from the prompt
    await show(callback, await _home_screen(service, state, l10n))


@router.callback_query(F.data == "hd:write")
async def cb_write(callback: CallbackQuery, state: FSMContext, user: User, health_dao: HealthDAO, l10n: dict[str, Any]):
    service = HealthDiaryService(health_dao, user)
    await resume_mode(state, service)
    await show(callback, await _home_screen(service, state, l10n))


@router.callback_query(F.data == "hd:close")
async def cb_close(callback: CallbackQuery, state: FSMContext, l10n: dict[str, Any]):
    if is_health_state(await state.get_state()):
        await state.clear()
    await safe_edit_text(callback.message, l10n["health_closed"], reply_markup=None, parse_mode=None)
    await callback.answer()


@router.callback_query(F.data == "hd:water")
async def cb_water(callback: CallbackQuery, state: FSMContext, user: User, health_dao: HealthDAO, l10n: dict[str, Any]):
    service = HealthDiaryService(health_dao, user)
    await service.add_water()
    await health_dao.session.commit()
    await show(callback, await _home_screen(service, state, l10n), l10n["health_btn_water"])


@router.callback_query(F.data.in_({"hd:morning:done", "hd:morning:undo"}))
async def cb_morning(
    callback: CallbackQuery, state: FSMContext, user: User, health_dao: HealthDAO, l10n: dict[str, Any]
):
    service = HealthDiaryService(health_dao, user)
    morning = MorningExercise(service)
    undo = callback.data.endswith("undo")
    try:
        changed = await morning.mark(l10n, undo=undo)
    except ReminderValidationError as error:
        return await callback.answer(user_message(error, l10n), show_alert=True)
    if not changed and not undo and not await morning.done_today():
        return await callback.answer(l10n["health_morning_paused"], show_alert=True)
    await show(callback, await _home_screen(service, state, l10n))


async def morning_from_link(
    message: Message, state: FSMContext, user: User, health_dao: HealthDAO, l10n: dict[str, Any]
) -> None:
    """`/start morning`: the "Mark in Porabot" link at the end of the morning
    timer on fit.samoilov.icu. Same as the diary's "done" button."""
    service = HealthDiaryService(health_dao, user)
    morning = MorningExercise(service)
    try:
        changed = await morning.mark(l10n)
    except ReminderValidationError as error:
        await message.answer(user_message(error, l10n))
        return
    if not changed and not await morning.done_today():
        await message.answer(l10n["health_morning_paused"])
        return
    await reply(message, await _home_screen(service, state, l10n))


@router.callback_query(F.data.in_({"hd:bed", "hd:bednow", "hd:up"}))
async def cb_sleep(callback: CallbackQuery, user: User, health_dao: HealthDAO, l10n: dict[str, Any]):
    service = HealthDiaryService(health_dao, user)
    if callback.data == "hd:up":
        saved = await service.got_up()
    else:
        saved = await service.went_to_bed(confirmed=callback.data == "hd:bednow")
    screen = await _saved_screen(service, saved, l10n)
    await health_dao.session.commit()
    await show(callback, screen)


@router.callback_query(F.data == "hd:undolast")
async def cb_undo_last(
    callback: CallbackQuery, state: FSMContext, user: User, health_dao: HealthDAO, l10n: dict[str, Any]
):
    service = HealthDiaryService(health_dao, user)
    text = await _undo(service, await health_dao.latest(user.id), l10n)
    home, markup = await _home_screen(service, state, l10n)
    await show(callback, (f"{text}\n\n{home}", markup))


@router.callback_query(F.data == "hd:ex")
async def cb_exercises(callback: CallbackQuery, user: User, health_dao: HealthDAO, l10n: dict[str, Any]):
    text = await HealthDiaryService(health_dao, user).exercises_text(l10n)
    await show(callback, (text, kb.home_only_keyboard(l10n)))


@router.callback_query(F.data == "hd:habits")
async def cb_habits(callback: CallbackQuery, l10n: dict[str, Any]):
    await show(callback, (l10n["health_reminders_text"], kb.habits_keyboard(l10n)))


@router.callback_query(F.data.startswith("hd:habit:"))
async def cb_habit(callback: CallbackQuery, state: FSMContext, l10n: dict[str, Any]):
    """Hand over to the ordinary habit flow — same state, same next step as
    its own preset buttons (habits.cb_habit_preset). No second scheduler."""
    habit = kb.habit_texts(l10n).get(callback.data.removeprefix("hd:habit:"))
    if habit is None:
        return await callback.answer(l10n["invalid_action"], show_alert=True)
    await state.clear()
    await state.update_data(habit_text=habit)
    await state.set_state(HabitState.waiting_for_time)
    await safe_edit_text(
        callback.message, l10n["habit_selected_prompt"].format(habit=habit), reply_markup=None, parse_mode="Markdown"
    )
    await callback.answer()


def _day_arg(callback: CallbackQuery, today: date) -> Optional[date]:
    """The date in hd:<action>[:YYYY-MM-DD…]; today if absent, None if bad."""
    parts = callback.data.split(":")
    if len(parts) < 3:
        return today
    try:
        day = date.fromisoformat(parts[2])
    except ValueError:
        return None
    return day if date(2000, 1, 1) <= day <= today else None


@router.callback_query(F.data.regexp(r"^hd:(day|week|list|sum)(:|$)"))
async def cb_period(callback: CallbackQuery, user: User, health_dao: HealthDAO, l10n: dict[str, Any]):
    service = HealthDiaryService(health_dao, user)
    parts = callback.data.split(":")
    day = _day_arg(callback, service.today)
    page = parts[3] if len(parts) > 3 else "0"
    if day is None or not page.isdecimal():
        return await callback.answer(l10n["invalid_action"], show_alert=True)
    if parts[1] == "list":
        return await show(callback, await _records_screen(service, day, int(page), l10n))
    if parts[1] == "sum":
        text = await WeeklySummary(service).text(l10n, day) or l10n["health_empty"]
        return await show(callback, (text, kb.summary_keyboard(day, l10n)))
    if parts[1] == "day":
        text = await service.day_text(day, l10n)
    else:
        first = (day - timedelta(days=6)).isoformat()
        mornings = await MorningExercise(service).days(first, day.isoformat())
        text = await service.week_text(day, l10n, mornings=mornings)
    await show(callback, (text, kb.period_keyboard(parts[1], day, service.today, l10n)))


# ---------------------------------------------------------------------------
# Buttons on one record: hd:<action>:<entry id>[:arg[:arg]]
# ---------------------------------------------------------------------------

class EntryAction(Filter):
    """Resolves the record a button names; a foreign or deleted id yields
    entry=None, answered by the handler."""

    def __init__(self, *actions: str) -> None:
        self.actions = actions

    async def __call__(self, callback: CallbackQuery, user: User, health_dao: HealthDAO) -> bool | dict[str, Any]:
        parts = (callback.data or "").split(":")
        if len(parts) < 3 or parts[0] != "hd" or parts[1] not in self.actions:
            return False
        entry = await health_dao.get_owned(int(parts[2]), user.id) if parts[2].isdecimal() else None
        return {"entry": entry, "action": parts[1], "args": parts[3:]}


async def _missing(callback: CallbackQuery, l10n: dict[str, Any]) -> None:
    await callback.answer(l10n["item_not_found"], show_alert=True)


@router.callback_query(EntryAction("e", "ty", "del"))
async def cb_entry(
    callback: CallbackQuery, entry: Optional[HealthEntry], action: str, user: User, health_dao: HealthDAO,
    l10n: dict[str, Any],
):
    if entry is None:
        return await _missing(callback, l10n)
    text = HealthDiaryService(health_dao, user).describe(entry, l10n)
    if action == "ty":
        return await show(callback, (text, kb.kind_keyboard(entry, l10n)))
    if action == "del":
        return await show(
            callback, (f"{text}\n\n{l10n['health_confirm_delete']}", kb.delete_keyboard(entry, l10n))
        )
    await show(callback, (text, kb.entry_keyboard(entry, l10n)))


@router.callback_query(EntryAction("undo", "delok"))
async def cb_remove(
    callback: CallbackQuery, entry: Optional[HealthEntry], action: str, user: User, health_dao: HealthDAO,
    l10n: dict[str, Any],
):
    if entry is None:
        return await _missing(callback, l10n)
    if action == "undo":
        text = await _undo(HealthDiaryService(health_dao, user), entry, l10n)
    else:
        await health_dao.remove(entry)
        await health_dao.session.commit()
        text = l10n["health_deleted"]
    await show(callback, (text, kb.home_only_keyboard(l10n)))


@router.callback_query(EntryAction("ok"))
async def cb_confirm(
    callback: CallbackQuery, entry: Optional[HealthEntry], user: User, health_dao: HealthDAO, l10n: dict[str, Any]
):
    if entry is None:
        return await _missing(callback, l10n)
    text = HealthDiaryService(health_dao, user).describe(entry, l10n)
    await show(callback, (f"{text}\n\n{l10n['health_confirmed']}", kb.home_only_keyboard(l10n)))


@router.callback_query(EntryAction("por", "sh", "k"))
async def cb_change(
    callback: CallbackQuery, entry: Optional[HealthEntry], action: str, args: list[str], user: User,
    health_dao: HealthDAO, l10n: dict[str, Any],
):
    """One-tap changes: portion size, minutes earlier, record type."""
    if entry is None:
        return await _missing(callback, l10n)
    service = HealthDiaryService(health_dao, user)
    if action == "por" and args in (["s"], ["m"], ["l"]) and entry.kind == "food":
        entry.portion = args[0]
    elif action == "sh" and len(args) == 2 and args[0] in ("s", "e") and args[1] in ("15", "30", "60"):
        if not await service.shift_time(entry, args[0], -int(args[1])):
            return await callback.answer(l10n["health_impossible_time"], show_alert=True)
    elif action == "k" and len(args) == 1 and args[0] in KINDS:
        await service.set_kind(entry, args[0])
    else:
        return await callback.answer(l10n["invalid_action"], show_alert=True)
    screen = await _saved_screen(service, Saved(entry), l10n)
    await health_dao.session.commit()
    await show(callback, screen)


@router.callback_query(EntryAction("tm", "tx"))
async def cb_ask_edit(
    callback: CallbackQuery, state: FSMContext, entry: Optional[HealthEntry], action: str, args: list[str],
    user: User, health_dao: HealthDAO, l10n: dict[str, Any],
):
    if entry is None:
        return await _missing(callback, l10n)
    if action == "tm":
        field = "e" if args == ["e"] and entry.kind == "sleep" else "s"
        await set_mode(state, HealthDiary.editing_time, health_entry_id=entry.id, health_field=field)
    else:
        await set_mode(state, HealthDiary.editing_text, health_entry_id=entry.id)
    text = HealthDiaryService(health_dao, user).describe(entry, l10n)
    prompt = l10n["health_ask_time" if action == "tm" else "health_ask_text"]
    await show(callback, (f"{text}\n\n{prompt}", kb.home_only_keyboard(l10n)))


@router.callback_query(EntryAction("rem"))
async def cb_make_reminder(
    callback: CallbackQuery, state: FSMContext, entry: Optional[HealthEntry], user: User, health_dao: HealthDAO,
    reminder_dao: ReminderDAO, scheduler_service: SchedulerService, l10n: dict[str, Any],
):
    """The phrase was a plan: run it through the ordinary one-phrase flow.
    The diary record goes away only once that flow has taken the phrase."""
    if entry is None or not entry.raw_text:
        return await _missing(callback, l10n)
    await callback.answer()
    await state.clear()
    before = len(await reminder_dao.get_all(user_id=user.id))
    phrase = Message(
        message_id=callback.message.message_id, date=datetime.now(timezone.utc),
        chat=Chat(id=callback.message.chat.id, type="private"), from_user=callback.from_user, text=entry.raw_text,
    ).as_(callback.bot)
    await handle_task_text(phrase, state, user, l10n, reminder_dao, scheduler_service)
    accepted = await state.get_state() is not None or len(await reminder_dao.get_all(user_id=user.id)) > before
    if accepted:
        await health_dao.remove(entry)
        await health_dao.session.commit()
        await safe_edit_text(callback.message, f"⏰ {entry.raw_text}", reply_markup=None, parse_mode=None)
