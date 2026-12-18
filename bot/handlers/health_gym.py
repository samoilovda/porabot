"""Diary screens built from the owner's own lists: the training program, the
meal-plan buttons, and the editor of both (see services/health_products.py).

While a workout is on, the mode is HealthDiary.training: bare numbers are the
sets of the exercise on screen, any other phrase is an ordinary record.
"""

import asyncio
import re
from datetime import timedelta
from typing import Any, Optional

from aiogram import F, Router
from aiogram.filters import Filter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from bot.database.dao.health import HealthDAO
from bot.database.models import (
    HealthEntry,
    HealthEntryProduct,
    HealthProgramPart,
    HealthWorkout,
    HealthWorkoutItem,
    User,
)
from bot.handlers.health_common import HealthOwnerFilter, Screen, reply, resume_mode, set_mode, show
from bot.keyboards import health as kb
from bot.services.health_access import gym_screen_url
from bot.services.health_diary import HealthDiaryService
from bot.services.health_gym import GymService, is_open
from bot.services.health_products import (
    ProgramError,
    parse_part,
    parse_products,
    part_text,
    products_of,
    products_text,
)
from bot.states.health import HealthDiary, is_health_state

router = Router(name="health_gym")
router.message.filter(HealthOwnerFilter())
router.callback_query.filter(HealthOwnerFilter())

# Taps on the food buttons come faster than the keyboard is redrawn.
_food_lock = asyncio.Lock()
SAME_MEAL_TAP = timedelta(minutes=1)
MEAL_OPEN = timedelta(hours=1)
MAX_PARTS = 8


# ---------------------------------------------------------------------------
# Screens
# ---------------------------------------------------------------------------

async def _item_screen(
    gym: GymService, workout: HealthWorkout, item: HealthWorkoutItem, l10n: dict[str, Any]
) -> Screen:
    repeat = item.entry is None and any(e.sets for e in await gym.previous(item))
    return await gym.item_text(workout, item, l10n), kb.gym_item_keyboard(item, l10n, can_repeat=repeat)


async def current_screen(gym: GymService, workout: HealthWorkout, l10n: dict[str, Any]) -> Screen:
    item = gym.current(workout)
    if item is None:
        return gym.overview_text(workout, l10n), kb.gym_list_keyboard(workout, l10n)
    return await _item_screen(gym, workout, item, l10n)


async def _menu_screen(gym: GymService, l10n: dict[str, Any]) -> Screen:
    text = await gym.menu_text(l10n)
    parts = await gym.program()
    return text, kb.gym_menu_keyboard(
        parts, await gym.active(), l10n, can_add=len(parts) < MAX_PARTS, gym_url=gym_screen_url(gym.user.id)
    )


async def _food_screen(service: HealthDiaryService, entry: Optional[HealthEntry], l10n: dict[str, Any]) -> Screen:
    products = await products_of(service.dao, service.user.id)
    head = service.describe(entry, l10n) if entry else l10n["health_btn_food"]
    return f"{head}\n\n{l10n['health_food_hint' if products else 'health_food_empty']}", kb.food_keyboard(products, entry, l10n)


# ---------------------------------------------------------------------------
# Typed text
# ---------------------------------------------------------------------------

async def typed_in_training(message: Message, service: HealthDiaryService, l10n: dict[str, Any]) -> bool:
    """Bare numbers during a workout. False: not numbers, record as usual."""
    gym = GymService(service)
    if not re.fullmatch(r"(?:помощь|гравитрон|[\d\s.,;xх×/+\-−–кгkg]|по)+", message.text.strip().lower()):
        return False
    if not any(c.isdigit() for c in message.text):
        return False
    workout = await gym.active()
    if workout is None:
        return False
    before = workout.current
    item = await gym.type_sets(workout, message.text)
    text, markup = await current_screen(gym, workout, l10n)
    if item is None:
        problem = "health_gym_choose" if gym.current(workout) is None else "health_gym_bad_sets"
        text = f"{l10n[problem]}\n\n{text}"
    elif workout.current != before:
        text = f"{gym.icon(item)} {gym.item_label(item, l10n)}\n\n{text}"
    await service.dao.session.commit()
    await reply(message, (text, markup))
    return True


async def undo_in_training(
    message: Message, service: HealthDiaryService, latest: Optional[HealthEntry], l10n: dict[str, Any]
) -> bool:
    """"отмена" takes back the last typed set, not the whole exercise."""
    gym = GymService(service)
    workout = await gym.active()
    item = next((i for i in workout.items if latest and i.entry_id == latest.id), None) if workout else None
    if workout is None or item is None:
        return False
    await gym.drop_last_set(workout, item)
    screen = await _item_screen(gym, workout, item, l10n)
    await service.dao.session.commit()
    await reply(message, screen)
    return True


async def finish_list_edit(
    message: Message, state: FSMContext, service: HealthDiaryService, l10n: dict[str, Any]
) -> None:
    """The whole edited list came back as one message; all of it or nothing."""
    which = (await state.get_data()).get("health_list")
    gym = GymService(service)
    if which == "food":
        products = parse_products(message.text, service.user.id)
        if products is None:
            await message.answer(l10n["health_list_bad_products"], parse_mode=None)
            return
        await service.dao.replace_products(service.user.id, products)
    else:
        parts = await gym.program()
        part = next((p for p in parts if p.id == which), None)
        exercises = parse_part(message.text)
        if isinstance(exercises, ProgramError):
            await message.answer(l10n["health_list_bad_line"].format(line=exercises.line[:200]), parse_mode=None)
            return
        if part is not None:
            part.exercises = exercises
        elif which == "new" and len(parts) < MAX_PARTS:
            service.dao.session.add(HealthProgramPart(
                user_id=service.user.id, position=len(parts), note="", exercises=exercises,
                title=l10n["health_gym_new_part"].format(number=len(parts) + 1),
            ))
        await service.dao.session.flush()
    screen = await (_food_screen(service, None, l10n) if which == "food" else _menu_screen(gym, l10n))
    await service.dao.session.commit()
    await resume_mode(state, service)
    await reply(message, (f"{l10n['health_list_saved']}\n\n{screen[0]}", screen[1]))


# ---------------------------------------------------------------------------
# Training: hd:gym, hd:g:<action>[:<part or item id>]
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "hd:gym")
async def cb_gym(callback: CallbackQuery, user: User, health_dao: HealthDAO, l10n: dict[str, Any]):
    screen = await _menu_screen(GymService(HealthDiaryService(health_dao, user)), l10n)
    await health_dao.session.commit()  # the program may have just been seeded
    await show(callback, screen)


@router.callback_query(F.data.regexp(r"^hd:g:start:\d+$"))
async def cb_start(callback: CallbackQuery, state: FSMContext, user: User, health_dao: HealthDAO, l10n: dict[str, Any]):
    gym = GymService(HealthDiaryService(health_dao, user))
    part_id = int(callback.data.rsplit(":", 1)[1])
    part = next((p for p in await gym.program() if p.id == part_id), None)
    if part is None:
        return await callback.answer(l10n["context_expired"], show_alert=True)
    active = await gym.active()
    # A second tap on the same part must not throw the started workout away.
    workout = active if active is not None and active.title == part.title else await gym.start(part)
    screen = await current_screen(gym, workout, l10n)
    await health_dao.session.commit()
    await set_mode(state, HealthDiary.training)
    await show(callback, screen)


class WorkoutAction(Filter):
    """hd:g:<action>[:<item id>] → the workout going on and, when an id is
    given, its exercise. Both None if the button belongs to an older one."""

    async def __call__(self, callback: CallbackQuery, user: User, health_dao: HealthDAO) -> bool | dict[str, Any]:
        match = re.fullmatch(r"hd:g:(go|list|fin|item|same|next|later|skip|drop)(?::(\d+))?", callback.data or "")
        if not match:
            return False
        gym = GymService(HealthDiaryService(health_dao, user))
        workout = await gym.active()
        item = None
        if workout is not None and match.group(2):
            item = next((i for i in workout.items if i.id == int(match.group(2))), None)
        if item is None and match.group(1) not in ("go", "list", "fin"):
            workout = None
        return {"gym": gym, "workout": workout, "item": item, "action": match.group(1)}


@router.callback_query(WorkoutAction())
async def cb_workout(
    callback: CallbackQuery, state: FSMContext, gym: GymService, workout: Optional[HealthWorkout],
    item: Optional[HealthWorkoutItem], action: str, l10n: dict[str, Any],
):
    if workout is None:
        return await callback.answer(l10n["context_expired"], show_alert=True)
    session = gym.dao.session
    raw_state = await state.get_state()
    ours = raw_state is None or is_health_state(raw_state)
    if action == "fin":
        await gym.finish(workout)
        text = gym.overview_text(workout, l10n, finished=True)
        await session.commit()
        if is_health_state(raw_state):
            await set_mode(state)
        return await show(callback, (text, kb.home_only_keyboard(l10n)))
    if action == "list":
        return await show(callback, (gym.overview_text(workout, l10n), kb.gym_list_keyboard(workout, l10n)))

    toast = None
    if item is not None:
        workout.current = item.position
        if action == "same":
            if not await gym.same_as_last(workout, item):
                toast = l10n["health_gym_already"]
        elif action == "drop":
            await gym.drop_last_set(workout, item)
        elif action == "item":
            item.skipped = False
        else:
            if action == "skip" and is_open(item):
                item.skipped = True
            gym.advance(workout)
            if workout.current == item.position:
                toast = l10n["health_gym_last_one"]
    prefix = ""
    if item is not None and action == "same" and toast is None:
        prefix = f"{gym.icon(item)} {gym.item_label(item, l10n)}\n\n"
    text, markup = await current_screen(gym, workout, l10n)
    await session.commit()
    if ours:  # never pull the owner out of another flow
        await set_mode(state, HealthDiary.training)
    await show(callback, (prefix + text, markup), toast)


# ---------------------------------------------------------------------------
# Meal-plan buttons: hd:food, hd:f:<entry id or 0>:<product id>
# ---------------------------------------------------------------------------

@router.callback_query(F.data == "hd:food")
async def cb_food(callback: CallbackQuery, user: User, health_dao: HealthDAO, l10n: dict[str, Any]):
    screen = await _food_screen(HealthDiaryService(health_dao, user), None, l10n)
    await health_dao.session.commit()
    await show(callback, screen)


@router.callback_query(F.data.regexp(r"^hd:f:\d+:\d+$"))
async def cb_product(callback: CallbackQuery, user: User, health_dao: HealthDAO, l10n: dict[str, Any]):
    """The first tap makes a record with the current time, the next ones add
    to it; tapping a marked product takes it off."""
    entry_id, product_id = (int(x) for x in callback.data.split(":")[2:])
    service = HealthDiaryService(health_dao, user)
    async with _food_lock:
        product = next((p for p in await products_of(health_dao, user.id) if p.id == product_id), None)
        if product is None:
            return await callback.answer(l10n["context_expired"], show_alert=True)
        if entry_id:
            entry = await health_dao.get_owned(entry_id, user.id)
            window = MEAL_OPEN
        else:
            entry, window = await health_dao.latest(user.id), SAME_MEAL_TAP
        # Only a record made by these buttons: a typed one keeps its own text.
        if entry is not None and (
            entry.kind != "food" or entry.raw_text or service.now - entry.created_at > window
        ):
            entry = None
        marked = next((p for p in entry.products if p.title == product.title), None) if entry else None
        if entry is None:
            entry = service._blank("food", service.now, "")
        if marked is None:
            entry.products.append(HealthEntryProduct(title=product.title, is_protein=product.is_protein))
        elif entry_id:
            entry.products.remove(marked)
        if entry.products:
            entry.title = ", ".join(p.title for p in entry.products)
            entry.acted_at = service.now
            await health_dao.add(entry)
        else:
            await health_dao.remove(entry)
            entry = None
        screen = await _food_screen(service, entry, l10n)
        await health_dao.session.commit()
    await show(callback, screen)


# ---------------------------------------------------------------------------
# Editing the lists: hd:ed:food, hd:ed:new, hd:ed:<part id>
# ---------------------------------------------------------------------------

@router.callback_query(F.data.regexp(r"^hd:ed:(food|new|\d+)$"))
async def cb_edit_list(
    callback: CallbackQuery, state: FSMContext, user: User, health_dao: HealthDAO, l10n: dict[str, Any]
):
    which: Any = callback.data.rsplit(":", 1)[1]
    service = HealthDiaryService(health_dao, user)
    if which == "food":
        text = products_text(await products_of(health_dao, user.id), l10n)
        hint = l10n["health_list_hint_products"]
    elif which == "new":
        number = len(await GymService(service).program()) + 1
        title = l10n["health_gym_new_part"].format(number=number)
        text, hint = "", l10n["health_list_hint_program"].format(title=title)
    else:
        which = int(which)
        part = next((p for p in await GymService(service).program() if p.id == which), None)
        if part is None:
            return await callback.answer(l10n["context_expired"], show_alert=True)
        text, hint = part_text(part, l10n), l10n["health_list_hint_program"].format(title=part.title)
    await health_dao.session.commit()
    await set_mode(state, HealthDiary.editing_list, health_list=which)
    await show(callback, (f"{hint}\n\n{text}".strip(), kb.home_only_keyboard(l10n)))
