"""Regressions found in the review before 1.0.0, all around "repeat after
completion", attachments and advance notices."""

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText

from bot.handlers import reminders_completion, reminders_listing, reminders_repeat
from bot.services.parser import InputParser
from tests.services.test_completion_cycle import L10N, _add, _callback, _done, _job_time, _now, env  # noqa: F401


async def _fire_then_switch(env, due, **fields):  # noqa: F811
    """A calendar reminder fires (and moves on), then the user switches its mode."""
    r = await _add(env, due, repeat_after_completion=False, last_fired_at=None, **fields)
    await env.svc._execute_reminder(r.id)
    await env.session.refresh(r)
    markup = env.bot.send_message.await_args.kwargs["reply_markup"]
    done = next(b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data.startswith("done_task"))
    await reminders_repeat.callback_rrb_toggle_mode(_callback(f"rrb_mode_{r.id}"), env.dao, env.user, L10N, env.svc)
    assert r.repeat_after_completion
    return r, done


@pytest.mark.parametrize("rule, days", [("FREQ=DAILY;INTERVAL=14", 14), ("FREQ=DAILY;INTERVAL=14;COUNT=3", 14)])
async def test_done_after_switching_mode_does_not_skip_an_occurrence(env, rule, days) -> None:  # noqa: F811
    due = _now() - timedelta(minutes=10)
    r, done = await _fire_then_switch(env, due, rrule_string=rule)
    await reminders_completion.callback_task_done(_callback(done), env.dao, env.events, env.svc, env.user, L10N)
    assert r.execution_time - due == timedelta(days=days)
    assert _job_time(env, r.id) == r.execution_time
    if "COUNT" in rule:
        assert r.rrule_string.endswith("COUNT=2")


async def test_habit_done_after_switching_mode_comes_back_tomorrow(env) -> None:  # noqa: F811
    due = _now() - timedelta(minutes=10)
    r, done = await _fire_then_switch(env, due, rrule_string="FREQ=DAILY", is_habit=True)
    await reminders_completion.callback_task_done(_callback(done), env.dao, env.events, env.svc, env.user, L10N)
    assert r.execution_time - due == timedelta(days=1) and r.habit_streak_current == 1


async def test_summary_button_does_not_close_the_next_occurrence(env) -> None:  # noqa: F811
    r = await _add(env, _now() - timedelta(hours=2))
    await _done(env, r)
    moved_to = r.execution_time
    status, _ = await reminders_completion._mark_wrapup_task_done(
        r.id, reminder_dao=env.dao, habit_event_dao=env.events, scheduler_service=env.svc, user_id=1, user_tz="UTC")
    assert (status, r.execution_time) == ("already_done", moved_to)


async def test_summary_not_done_does_not_move_an_answered_habit(env) -> None:  # noqa: F811
    due = _now() - timedelta(hours=2)
    r = await _add(env, due, is_habit=True, habit_active_due_at=due)
    await _done(env, r)
    moved_to = r.execution_time
    await reminders_completion.callback_wrapup_not_done(
        _callback(f"wrap_not_done_{r.id}"), env.dao, env.events, env.user, L10N, env.svc)
    assert r.execution_time == moved_to and r.habit_streak_current == 1


async def test_not_done_on_an_attachment_offers_undo(env) -> None:  # noqa: F811
    r = await _add(env, _now(), is_recurring=False, rrule_string=None, repeat_after_completion=False,
                   media_file_id="x", media_type="photo")

    def media(data):
        cb = _callback(data)
        cb.message.text, cb.message.caption, cb.message.edit_caption = None, "Reminder", AsyncMock()
        cb.message.edit_text = AsyncMock(side_effect=TelegramBadRequest(
            method=EditMessageText(text="x"), message="Bad Request: there is no text in the message to edit"))
        return cb

    cb = media(f"del_task_{r.id}")
    await reminders_listing.callback_delete_task(cb, env.dao, env.svc, env.user, L10N)
    button = cb.message.edit_caption.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.callback_data == f"undo_del_{r.id}"
    cb = media(button.callback_data)
    await reminders_listing.callback_undo_delete(cb, env.dao, env.svc, env.user, L10N)
    assert r.pending_delete_at is None and cb.message.edit_caption.await_count == 1


async def test_advance_notice_waits_for_the_end_of_quiet_hours(env) -> None:  # noqa: F811
    now = _now()
    env.user.quiet_hours_enabled = True
    env.user.quiet_hours_start = env.user.quiet_hours_weekend_start = (now - timedelta(hours=1)).strftime("%H:%M")
    env.user.quiet_hours_end = env.user.quiet_hours_weekend_end = (now + timedelta(minutes=30)).strftime("%H:%M")
    await env.session.commit()
    r = await _add(env, now + timedelta(minutes=60), is_recurring=False, rrule_string=None,
                   repeat_after_completion=False, last_fired_at=None, remind_before_minutes=60)
    await env.svc._execute_pre_reminder(r.id)
    assert env.bot.send_message.await_count == 0
    assert _job_time(env, f"pre_{r.id}") == now + timedelta(minutes=30)


@pytest.mark.parametrize("language, text", [
    ("ru", "через 3 дня после завершения ремонта позвонить мастеру"),
    ("en", "Call Bob 3 days after finishing the course"),
])
def test_after_completing_something_else_is_a_date(language, text) -> None:
    r = InputParser()._parse_sync(text, "UTC", language)
    assert r.rrule_string is None and not r.repeat_after_completion and r.parsed_datetime is not None


@pytest.mark.parametrize("language, text, clean", [
    ("ru", "через 30 дней после выполнения полить фикус", "полить фикус"),
    ("ru", "сменить фильтр через 30 дней после выполнения", "сменить фильтр"),
    ("en", "every 14 days after completion water the ficus", "water the ficus"),
])
def test_after_completion_still_repeats(language, text, clean) -> None:
    r = InputParser()._parse_sync(text, "UTC", language)
    assert r.repeat_after_completion and r.clean_text == clean


@pytest.mark.parametrize("text, rule", [
    ("todo dia às 9 correr", "FREQ=DAILY"), ("todos os dias às 7 remédio", "FREQ=DAILY"),
    ("dias úteis às 8 trabalhar", "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"), ("toda semana às 9 ligar", "FREQ=WEEKLY"),
])
def test_portuguese_repeats(text, rule) -> None:
    assert InputParser()._parse_sync(text, "UTC", "pt").rrule_string == rule
