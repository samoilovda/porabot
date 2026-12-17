"""Handlers package — collects all routers for registration."""

from aiogram import Router

from bot.handlers.admin import router as admin_router
from bot.handlers.commands import router as commands_router
from bot.handlers.donate import router as donate_router
from bot.handlers.experience import router as experience_router
from bot.handlers.habits import router as habits_router
from bot.handlers.health import router as health_router
from bot.handlers.health_gym import router as health_gym_router
from bot.handlers.menu import router as menu_router
from bot.handlers.reminders import router as reminders_router
from bot.handlers.settings import router as settings_router

# Order matters: more specific routers first, catch-all last.
# menu_router must come before any router with stateful FSM handlers that
# lack a text filter (settings/habits/reminders all have some), otherwise a
# menu button tap while mid-wizard in another flow gets swallowed by that
# flow's state handler instead of reaching the menu button handler.
# donate_router has no catch-all handlers (Command("donate"), specific
# callback_data prefixes, F.successful_payment) so its position relative
# to the others doesn't matter beyond staying ahead of reminders_router.
all_routers: list[Router] = [
    admin_router,
    commands_router,
    donate_router,
    menu_router,
    health_router,  # owner only; after menu_router so menu buttons leave diary mode
    health_gym_router,
    experience_router,
    settings_router,
    habits_router,
    reminders_router,  # contains the catch-all text handler — must be last
]
