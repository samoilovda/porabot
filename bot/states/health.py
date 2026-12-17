"""FSM states of the owner's health diary."""

from aiogram.fsm.state import State, StatesGroup


class HealthDiary(StatesGroup):
    # Diary mode: typed phrases are diary records, not reminders.
    active = State()
    editing_time = State()
    editing_text = State()
    editing_list = State()
    # A workout is on: bare numbers are sets of the current exercise.
    training = State()


def is_health_state(raw_state: str | None) -> bool:
    return bool(raw_state) and raw_state.startswith("HealthDiary:")
