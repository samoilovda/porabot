"""Shared by the diary's routers: access, mode switching, sending screens."""

from datetime import datetime, timezone
from typing import Any, Optional

from aiogram.filters import Filter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from bot.middlewares.health_mode import LAST_USED_KEY
from bot.services.health_access import is_health_owner
from bot.services.health_diary import HealthDiaryService
from bot.services.health_gym import GymService
from bot.states.health import HealthDiary
from bot.utils.telegram import safe_edit_text

Screen = tuple[str, InlineKeyboardMarkup]


class HealthOwnerFilter(Filter):
    async def __call__(self, event: Message | CallbackQuery) -> bool:
        return is_health_owner(getattr(event.from_user, "id", None))


async def set_mode(state: FSMContext, mode=HealthDiary.active, **data: Any) -> None:
    await state.set_state(mode)
    await state.set_data({LAST_USED_KEY: datetime.now(timezone.utc).timestamp(), **data})


async def resume_mode(state: FSMContext, service: HealthDiaryService) -> None:
    """Diary mode, or back to the workout that is still going on.
    Commit first: the FSM row is written through another session."""
    training = await GymService(service).active() is not None
    await set_mode(state, HealthDiary.training if training else HealthDiary.active)


async def reply(message: Message, screen: Screen) -> None:
    await message.answer(screen[0], reply_markup=screen[1], parse_mode=None)


async def show(callback: CallbackQuery, screen: Screen, toast: Optional[str] = None) -> None:
    await safe_edit_text(callback.message, screen[0], reply_markup=screen[1], parse_mode=None)
    await callback.answer(toast)
