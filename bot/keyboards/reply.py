"""Reply keyboards (persistent bottom menu)."""

from typing import Any

from aiogram.types import KeyboardButton, ReplyKeyboardMarkup
from aiogram.utils.keyboard import ReplyKeyboardBuilder

from bot.services.health_access import is_health_owner


def get_main_menu_keyboard(l10n: dict[str, Any], user: Any = None) -> ReplyKeyboardMarkup:
    """The main menu. Only the bot's owner also gets the health-diary button."""
    builder = ReplyKeyboardBuilder()
    builder.row(
        KeyboardButton(text=l10n["btn_new_task"]),
        KeyboardButton(text=l10n["btn_my_tasks"]),
    )
    builder.row(
        KeyboardButton(text=l10n["btn_habits"]),
        KeyboardButton(text=l10n["btn_settings"])
    )
    if is_health_owner(getattr(user, "id", None)):
        builder.row(KeyboardButton(text=l10n["btn_health"]))
    return builder.as_markup(resize_keyboard=True)
