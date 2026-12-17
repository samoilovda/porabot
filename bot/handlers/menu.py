"""Main menu button handlers — registered on their own router, early in the
router chain (right after commands, before settings/habits/reminders).

Why a dedicated router: several other routers have FSM-state-scoped message
handlers with no text filter (e.g. waiting_for_brief_time in settings.py,
waiting_for_name in habits.py). Those routers used to also own one of the
menu buttons, so whichever router ran first for a given update could swallow
a menu button tap meant for a LATER router — e.g. a user mid-way through
setting a brief time who taps "My Tasks" would have that text swallowed by
the brief-time validator instead of reaching reminders.py. Registering all
four menu buttons on one router placed before every FSM-state router fixes
that regardless of what state the user happens to be in.

Each handler also answers to a slash command (/newtask, /tasks, /habits,
/settings) — the reply keyboard occasionally fails to (re)render (Telegram
client quirk, or a chat where it was dismissed), leaving a user with no way
to reach these besides typing the button text from memory. The commands
are listed in /help and Telegram's own "/" command menu, so they work
regardless of whether the footer is visible.
"""

from typing import Any

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from bot.database.dao.reminder import ReminderDAO
from bot.database.models import User
from bot.handlers.settings import _render_settings_text
from bot.keyboards.inline import get_settings_keyboard
from bot.lexicon import MENU_BUTTON_TEXTS_BY_KEY
from bot.states.health import is_health_state
from bot.states.reminder import ReminderWizard

router = Router(name="menu")


@router.message(F.text.in_(MENU_BUTTON_TEXTS_BY_KEY["btn_new_task"]))
@router.message(Command("newtask"))
async def btn_new_task(message: Message, state: FSMContext, l10n: dict[str, Any]) -> None:
    await _leave_flow(message,state,l10n)
    await state.set_state(ReminderWizard.entering_text)
    await message.answer(l10n["enter_task"], parse_mode="Markdown")


@router.message(F.text.in_(MENU_BUTTON_TEXTS_BY_KEY["btn_my_tasks"]))
@router.message(Command("tasks"))
async def btn_my_tasks(
    message: Message, state: FSMContext, reminder_dao: ReminderDAO, user: User, l10n: dict[str, Any]
) -> None:
    await _leave_flow(message,state,l10n)
    from bot.handlers.experience import open_list
    await open_list(message,reminder_dao,user,l10n)


@router.message(F.text.in_(MENU_BUTTON_TEXTS_BY_KEY["btn_settings"]))
@router.message(Command("settings"))
async def btn_settings(message: Message, state: FSMContext, user: User, l10n: dict[str, Any]) -> None:
    await _leave_flow(message,state,l10n)  # Reset FSM if user navigates here mid-wizard
    text = _render_settings_text(user, l10n)
    await message.answer(text, reply_markup=get_settings_keyboard(l10n, user.show_utc_offset), parse_mode="Markdown")


@router.message(F.text.in_(MENU_BUTTON_TEXTS_BY_KEY["btn_habits"]))
@router.message(Command("habits"))
async def btn_habits(
    message: Message,
    state: FSMContext,
    l10n: dict[str, Any],
    reminder_dao: ReminderDAO,
    user: User,
) -> None:
    """Show the habits dashboard."""
    await _leave_flow(message,state,l10n)
    from bot.handlers.experience import open_list
    await open_list(message,reminder_dao,user,l10n,kind="habits")


async def _leave_flow(message, state, l10n):
    current = await state.get_state()
    # Leaving the health diary is ordinary navigation, not an abandoned step.
    if current and not is_health_state(current):
        await message.answer(l10n["action_closed"])
    await state.clear()
