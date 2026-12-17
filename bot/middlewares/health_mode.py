"""Diary mode switches itself off after a quiet spell.

While the owner is in diary mode every phrase goes to the diary. Forgotten
open, that mode would swallow tomorrow's "обед с Машей в 15:00" instead of
creating a reminder, so after IDLE_TIMEOUT without diary activity the state
is dropped BEFORE filters run and the phrase takes the ordinary path.
"""

import time

from aiogram import BaseMiddleware

from bot.services.health_access import is_health_owner
from bot.states.health import HealthDiary, is_health_state

IDLE_TIMEOUT_SECONDS = 30 * 60
# Between sets of a long workout there is more silence.
TRAINING_TIMEOUT_SECONDS = 2 * 60 * 60
LAST_USED_KEY = "health_used_at"


class HealthModeMiddleware(BaseMiddleware):
    """Register with dp.update.middleware(): aiogram's FSM middleware has
    already put `state`/`raw_state` into data by then, and StateFilter reads
    `raw_state` from that same dict."""

    async def __call__(self, handler, event, data):
        if is_health_state(data.get("raw_state")):
            state = data["state"]
            user = data.get("event_from_user")
            used_at = (await state.get_data()).get(LAST_USED_KEY, 0)
            training = data["raw_state"] == HealthDiary.training.state
            timeout = TRAINING_TIMEOUT_SECONDS if training else IDLE_TIMEOUT_SECONDS
            if not is_health_owner(getattr(user, "id", None)) or time.time() - used_at > timeout:
                await state.clear()
                data["raw_state"] = None
            else:
                await state.update_data({LAST_USED_KEY: time.time()})
        return await handler(event, data)
