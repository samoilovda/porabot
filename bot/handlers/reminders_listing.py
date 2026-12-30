"""Task list rendering/pagination, /find and its filters (today/week/
overdue/recurring/tags), the missed-recovery digest's bulk actions, the
per-reminder nag-limit prompt, and the recently-completed-tasks screen
(4.1 — split out of the original bot/handlers/reminders.py; see
bot/handlers/reminders.py's module docstring for the full module family
and why).
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import pytz
from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

import bot.handlers.reminders_shared as reminders_shared
from bot.database.dao.habit_event import HabitEventDAO
from bot.database.dao.reminder import ReminderDAO
from bot.database.models import User
from bot.database.models import is_habit_like as _is_habit_like
from bot.handlers.reminders_shared import (
    _COMPLETED_HISTORY_DAYS,
    _COMPLETED_HISTORY_LIMIT,
    _NAG_LIMIT_MAX,
    _NAG_LIMIT_MIN,
    _edit_message_text_or_caption,
    _format_remind_before_label,
    _message_task_key,
    _parse_id_suffix,
    _remove_keyboard_after_delay,
    _reschedule_current_execution,
    _reset_auto_delete,
    _rrule_text,
    active_auto_delete_tasks,
)
from bot.keyboards.inline import (
    get_completed_tasks_keyboard,
    get_edit_keyboard,
    get_filter_menu_keyboard,
    get_undo_delete_keyboard,
)
from bot.services.completion_cycle import apply_cycle_jobs, close_cycle, is_completion_based
from bot.services.missed_recovery import RECOVERY_DIGEST_LIMIT
from bot.services.scheduler import SchedulerService, drop_focus_timer, sync_pre_reminder
from bot.states.reminder import ReminderWizard
from bot.utils.markdown import escape_markdown, escape_markdown_v2
from bot.utils.pagination import limit_items, preview_line
from bot.utils.telegram import safe_edit_text
from bot.utils.time_ext import format_time, next_occurrence_utc, to_utc_aware

router = Router(name="reminders_listing")
logger = logging.getLogger(__name__)


@router.callback_query(F.data.startswith("task_view_"))
async def callback_task_view(callback: CallbackQuery, reminder_dao: ReminderDAO, user: User, l10n: dict[str, Any], state: FSMContext) -> None:
    reminder_id = _parse_id_suffix(callback.data, "task_view_")
    reminder = await reminder_dao.get_owned(reminder_id, user.id) if reminder_id is not None else None
    if not reminder:
        return await callback.answer(l10n["item_not_found"], show_alert=True)
    data = await state.get_data()
    if data.get("nav_token"):
        from bot.handlers.experience import return_to_list
        await state.clear()
        await return_to_list(callback.message,data,reminder_dao,user,l10n)
        await callback.answer()
        return
    await state.clear()
    from bot.keyboards.inline import get_saved_task_keyboard
    await callback.message.edit_text(l10n["preview"].format(text=escape_markdown_v2(reminder.reminder_text), time=escape_markdown_v2(format_time(reminder.execution_time, user.timezone, fmt="%d.%m.%Y %H:%M"))), reply_markup=get_saved_task_keyboard(reminder.id, l10n), parse_mode="MarkdownV2")
    await callback.answer()


@router.callback_query(F.data.startswith("task_settings_"))
async def callback_task_settings(
    callback: CallbackQuery, reminder_dao: ReminderDAO, user: User, l10n: dict[str, Any]
) -> None:
    reminder_id = _parse_id_suffix(callback.data, "task_settings_")
    if reminder_id is None:
        return await callback.answer(l10n["invalid_action"], show_alert=True)
    reminder = await reminder_dao.get_owned(reminder_id, user.id)
    if not reminder:
        return await callback.answer(l10n["item_not_found"], show_alert=True)

    await callback.message.answer(
        l10n["task_settings_title"].format(text=escape_markdown(reminder.reminder_text)),
        reply_markup=get_edit_keyboard(
            reminder.id,
            l10n,
            reminder.is_recurring,
            reminder.is_nagging,
            reminder.nagging_max_repeats,
            _rrule_text(reminder, l10n),
            remind_before_label=_format_remind_before_label(getattr(reminder, "remind_before_minutes", None), l10n),
        ),
    )
    await callback.answer()

@router.callback_query(F.data.startswith("del_task_"))
async def callback_delete_task(
    callback: CallbackQuery, reminder_dao: ReminderDAO,
    scheduler_service: SchedulerService, user: User, l10n: dict[str, Any]
) -> None:
    task_id = _parse_id_suffix(callback.data, "del_task_")
    if task_id is None:
        return await callback.answer(l10n["invalid_action"], show_alert=True)
    reminder = await reminder_dao.get_owned(task_id, user.id)
    if not reminder:
        return await callback.answer(l10n["item_not_found"], show_alert=True)
    # A-14: commit pending_delete_at BEFORE tearing down the scheduler job
    # — see reminders_shared._soft_delete_reminder's docstring for why the
    # old (job-removal-first) order could leave a reminder with no job at
    # all if the commit then failed. The DB row (and any habit_events, for
    # fixed habits reachable from "My Tasks") is only hard-removed once
    # the undo window elapses (see delete_cleanup.py), so an Undo tap can
    # still restore it either way.
    if not await reminders_shared._soft_delete_reminder(reminder, reminder_dao, scheduler_service):
        return await callback.answer(l10n.get("schedule_error", "❌ Failed to schedule. Please try again."), show_alert=True)
    await callback.answer(l10n["task_deleted"])
    await _edit_message_text_or_caption(
        callback.message, l10n["task_deleted"], reply_markup=get_undo_delete_keyboard(task_id, l10n)
    )
    task = asyncio.create_task(_remove_keyboard_after_delay(callback.message, reminders_shared._UNDO_DELETE_WINDOW))
    active_auto_delete_tasks[_message_task_key(callback.message)] = task


@router.callback_query(F.data.startswith("undo_del_"))
async def callback_undo_delete(
    callback: CallbackQuery, reminder_dao: ReminderDAO,
    scheduler_service: SchedulerService, user: User, l10n: dict[str, Any]
) -> None:
    reminder_id = _parse_id_suffix(callback.data, "undo_del_")
    if reminder_id is None:
        return await callback.answer(l10n["invalid_action"], show_alert=True)

    reminder = await reminder_dao.get_owned(reminder_id, user.id, include_pending_delete=True)
    if not reminder:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
        return await callback.answer(l10n["item_not_found"], show_alert=True)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if reminder.pending_delete_at is None or reminder.pending_delete_at <= now:
        # Never deleted, already restored, or the cleanup sweep in
        # delete_cleanup.py is at/past this deadline — too late to undo.
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
        return await callback.answer(l10n["undo_too_late"], show_alert=True)

    _reset_auto_delete(callback.message)
    reminder.pending_delete_at = None
    await reminder_dao.session.flush()

    try:
        _reschedule_current_execution(reminder, user, scheduler_service)
    except Exception:
        await reminder_dao.session.rollback()
        await callback.answer(l10n.get("schedule_error", "❌ Failed to schedule. Please try again."), show_alert=True)
        return

    # 2.2: commit BEFORE replying — see _save_and_show_edit's comment for
    # why an implicit commit failing after the job was already (re)created
    # above would otherwise mislead the user.
    try:
        await reminder_dao.session.commit()
    except Exception as e:
        logger.error("Failed to commit undo-delete for reminder %s: %s", reminder.id, e, exc_info=True)
        await reminder_dao.session.rollback()
        # pending_delete_at is back to its original (still-set) value after
        # rollback — the reminder is still logically soft-deleted, so the
        # job _reschedule_current_execution just created above must not
        # survive (every reminder with pending_delete_at set must have no
        # active job — see reminders_shared.py's module docstring).
        scheduler_service.remove_reminder_job(reminder.id)
        await callback.answer(l10n.get("schedule_error", "❌ Failed to schedule. Please try again."), show_alert=True)
        return

    date_str = format_time(reminder.execution_time, user.timezone, user.show_utc_offset, "%d.%m.%Y %H:%M")
    safe_preview = l10n["preview"].format(
        text=escape_markdown_v2(reminder.reminder_text),
        time=escape_markdown_v2(date_str),
    )
    await _edit_message_text_or_caption(
        callback.message,
        safe_preview,
        reply_markup=get_edit_keyboard(
            reminder.id,
            l10n,
            reminder.is_recurring,
            reminder.is_nagging,
            reminder.nagging_max_repeats,
            _rrule_text(reminder, l10n),
            remind_before_label=_format_remind_before_label(getattr(reminder, "remind_before_minutes", None), l10n),
        ),
        parse_mode="MarkdownV2",
    )
    await callback.answer(l10n["task_restored"])


@router.callback_query(F.data == "close_tasks")
async def callback_close_tasks(callback: CallbackQuery) -> None:
    await callback.answer()
    try:
        await callback.message.delete()
    except TelegramBadRequest:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass


@router.callback_query(F.data == "noop")
async def callback_noop(callback: CallbackQuery) -> None:
    """The page-indicator button in get_tasks_list_keyboard — not clickable
    in any meaningful sense, just needs SOME callback_data."""
    await callback.answer()


# ---------------------------------------------------------------------------
# Search and filters — 3.4
# ---------------------------------------------------------------------------


@router.message(Command("find"))
async def cmd_find(
    message: Message, state: FSMContext, reminder_dao: ReminderDAO, user: User, l10n: dict[str, Any]
) -> None:
    await state.clear()
    query = message.text.split(maxsplit=1)[1].strip() if message.text and " " in message.text else ""
    if not query:
        await message.answer(l10n.get("find_usage", "Usage: /find <text>"))
        return

    from bot.handlers.experience import open_list
    if len(query)>300:
        await message.answer(l10n["search_prompt"])
        return
    await open_list(message,reminder_dao,user,l10n,kind="find",query=query)


@router.callback_query(F.data == "tasks_filter_menu")
async def callback_tasks_filter_menu(callback: CallbackQuery, l10n: dict[str, Any]) -> None:
    """Step 8 (2026-09-26 audit remediation): the permanent "🔍 Filter"
    button on the task list (get_tasks_list_keyboard) opens this menu,
    which is where the actual quick filters live now — see
    get_filter_menu_keyboard's docstring for why they moved here."""
    await safe_edit_text(
        callback.message,
        l10n.get("filter_menu_title", "🔍 Filter tasks by:"),
        reply_markup=get_filter_menu_keyboard(l10n),
    )
    await callback.answer()


@router.callback_query(F.data == "recovery_done_all")
async def preview_recovery_done_all(callback: CallbackQuery, reminder_dao: ReminderDAO, user: User, l10n: dict[str, Any]) -> None:
    # Old digest buttons carry no snapshot: preview the CURRENT overdue
    # list instead of acting blindly (digests with a token go through
    # recovery_review.recovery_snapshot_button).
    from bot.handlers.experience import begin_batch
    await begin_batch(callback,reminder_dao,user,l10n)


@router.callback_query(F.data == "recovery_snooze_all")
async def preview_recovery_snooze_all(callback: CallbackQuery, reminder_dao: ReminderDAO, user: User, l10n: dict[str, Any]) -> None:
    from bot.handlers.experience import begin_batch
    await begin_batch(callback, reminder_dao, user, l10n, action="snooze")


async def callback_recovery_done_all(
    callback: CallbackQuery,
    reminder_dao: ReminderDAO,
    habit_event_dao: HabitEventDAO,
    scheduler_service: SchedulerService,
    user: User,
    l10n: dict[str, Any],
    *, overdue_snapshot=None, batch_context=None,
) -> None:
    overdue = overdue_snapshot if overdue_snapshot is not None else await reminder_dao.get_overdue_pending_tasks(user.id, min_minutes_overdue=30, limit=RECOVERY_DIGEST_LIMIT)
    if not overdue:
        await callback.answer(l10n.get("no_tasks", "No tasks"), show_alert=True)
        return

    # 3.5: every DB mutation for the whole batch happens first, with the
    # scheduler action each task will need PLANNED but not yet applied —
    # only after a successful commit does the loop below actually touch
    # the scheduler. A mid-loop schedule_reminder() failure (for a task
    # anywhere but the last one) used to roll back the DB but leave the
    # scheduler already mutated for every task before it — rollback only
    # undoes the session, not scheduler side effects already applied
    # outside it — leaving those tasks' jobs out of sync with their (now
    # reverted) DB rows. Computing the plan first and applying it only
    # once the DB state is durable removes that whole class of failure:
    # there's nothing to roll back on the scheduler side because nothing
    # was touched there yet.
    now_utc = datetime.now(timezone.utc)
    # ("schedule", task_id, run_at_utc, task) | ("cycle", task_id, task) | ("remove", task_id)
    scheduler_plan: list[tuple] = []
    for task in overdue:
        if _is_habit_like(task):
            due_at = task.habit_active_due_at or task.execution_time
            if due_at is not None:
                streak_result = await reminder_dao.apply_habit_streak_completion(
                    task.id,
                    due_at_utc_naive=due_at,
                    completed_at_utc_naive=now_utc.replace(tzinfo=None),
                )
                # Without this, weekly/monthly habit reports (built from
                # habit_events, not the streak counters) never see a habit
                # completed via this bulk "Done all" recovery action.
                if not streak_result.get("already_counted"):
                    await habit_event_dao.record(
                        reminder=task,
                        user_tz=user.timezone,
                        outcome="done",
                        source="recovery",
                        due_at_utc_naive=due_at,
                    )
        if is_completion_based(task):
            await close_cycle(
                reminder_dao, task, user.timezone, done=True, now_utc_naive=now_utc.replace(tzinfo=None)
            )
            scheduler_plan.append(("cycle", task.id, task))
            continue
        await reminder_dao.mark_done(task.id)
        if task.is_recurring and task.rrule_string:
            try:
                next_run_utc_naive = next_occurrence_utc(
                    task.rrule_string,
                    getattr(task, "rrule_dtstart", None) or task.execution_time,  # A-02
                    user.timezone,
                    now_utc.replace(tzinfo=None),
                )
            except Exception:
                next_run_utc_naive = None

            if next_run_utc_naive:
                task.execution_time = next_run_utc_naive
                task.completed_for_execution_time = None
                task.pre_reminded_for_time = None
                scheduler_plan.append(("schedule", task.id, to_utc_aware(next_run_utc_naive), task))
            else:
                scheduler_plan.append(("remove", task.id))
        else:
            scheduler_plan.append(("remove", task.id))

    # 2.2: commit BEFORE touching the scheduler or replying "done" — see
    # _save_and_show_edit's comment. Nothing in the scheduler has been
    # mutated yet at this point, so a commit failure needs no restore at
    # all — just roll back and report the error.
    try:
        await reminder_dao.session.commit()
    except Exception as e:
        logger.error("Failed to commit recovery 'done all' for user %s: %s", user.id, e, exc_info=True)
        await reminder_dao.session.rollback()
        return await callback.answer(
            l10n.get("schedule_error", "❌ Failed to schedule reminder. Please try again."), show_alert=True
        )

    for action in scheduler_plan:
        task_id = action[1]
        if action[0] == "cycle":
            apply_cycle_jobs(scheduler_service, action[2])
            continue
        if action[0] == "schedule":
            _, _, run_at_utc, task = action
            try:
                scheduler_service.schedule_reminder(task_id, run_at_utc, is_nagging=task.is_nagging)
                sync_pre_reminder(scheduler_service, task)
            except Exception as e:
                # DB state is already durable regardless — a scheduling
                # failure here just means THIS ONE task's next occurrence
                # doesn't get a job; reconcile_jobs_with_db catches it up
                # on the next restart.
                logger.error("Failed to schedule reminder %s after recovery 'done all': %s", task_id, e, exc_info=True)
        else:
            scheduler_service.remove_reminder_job(task_id)
        scheduler_service.remove_nagging_job(task_id)

    for task in overdue:
        drop_focus_timer(scheduler_service, task)

    summary=l10n.get("recovery_done_all_done", "Marked {count} overdue tasks as done.").format(count=len(overdue))
    if batch_context is not None:
        import json
        selected=sum(i["selected"] for i in json.loads(batch_context.payload_json)["items"])
        if selected>len(overdue):
            summary+="\n"+l10n["batch_skipped"].format(count=selected-len(overdue))
    await callback.message.edit_text(summary,reply_markup=None)
    await callback.answer()


async def callback_recovery_snooze_all(
    callback: CallbackQuery,
    reminder_dao: ReminderDAO,
    scheduler_service: SchedulerService,
    user: User,
    l10n: dict[str, Any],
    *, overdue_snapshot=None, batch_context=None,
) -> None:
    overdue = overdue_snapshot if overdue_snapshot is not None else await reminder_dao.get_overdue_pending_tasks(user.id, min_minutes_overdue=30, limit=RECOVERY_DIGEST_LIMIT)
    if not overdue:
        await callback.answer(l10n.get("no_tasks", "No tasks"), show_alert=True)
        return

    # 3.5: DB mutations for the whole batch happen first; the scheduler is
    # only touched after a successful commit — same reasoning as
    # callback_recovery_done_all above (a mid-loop scheduling failure used
    # to roll back the DB while leaving earlier tasks' jobs already
    # mutated, out of sync with their now-reverted rows).
    new_time = datetime.now(pytz.UTC).replace(tzinfo=None) + timedelta(hours=1)
    snoozed_cycles = {}
    for task in overdue:
        # A-02/A-03: for ANY recurring task (not just habit-like — see
        # reminders_snooze.py's quick-snooze handler for the same
        # widening), do not overwrite execution_time. The series is
        # anchored on rrule_dtstart now, not execution_time — but
        # overwriting it here would still show the wrong "next due" time
        # everywhere else (task list, briefs) until the next fire recomputes
        # it. Only reschedule the current job.
        if not task.is_recurring:
            task.execution_time = new_time
        else:
            task.snoozed_until = new_time  # B-11
            if _is_habit_like(task):
                cycle_due_ts = int(to_utc_aware(task.execution_time).timestamp())
                await reminder_dao.save_snooze_cycle(task, cycle_due_ts)
                snoozed_cycles[task.id] = cycle_due_ts
        task.completed_for_execution_time = None
        task.last_nag_chat_id = None
        task.last_nag_message_id = None

    try:
        await reminder_dao.session.commit()
    except Exception as e:
        logger.error("Failed to commit recovery 'snooze all' for user %s: %s", user.id, e, exc_info=True)
        await reminder_dao.session.rollback()
        return await callback.answer(
            l10n.get("schedule_error", "❌ Failed to schedule reminder. Please try again."), show_alert=True
        )

    for task in overdue:
        try:
            if task.is_recurring:
                scheduler_service.schedule_snooze(
                    task.id, new_time, is_nagging=task.is_nagging, cycle_due_ts=snoozed_cycles.get(task.id),
                )
            else:
                scheduler_service.schedule_reminder(task.id, new_time, is_nagging=task.is_nagging)
                sync_pre_reminder(scheduler_service, task)
        except Exception as e:
            # DB state is already durable regardless — see
            # callback_recovery_done_all's comment on the same pattern.
            logger.error("Failed to schedule reminder %s after recovery 'snooze all': %s", task.id, e, exc_info=True)
        scheduler_service.remove_nagging_job(task.id)

    summary = l10n.get("recovery_snooze_all_done", "⏰ Snoozed {count} overdue tasks by 1 hour.").format(count=len(overdue))
    if batch_context is not None:
        import json
        selected = sum(i["selected"] for i in json.loads(batch_context.payload_json)["items"])
        if selected > len(overdue):
            summary += "\n" + l10n["batch_skipped"].format(count=selected - len(overdue))
    await callback.message.edit_text(summary, reply_markup=None)
    await callback.answer()


@router.callback_query(F.data.startswith("edit_set_nag_limit_"))
async def callback_edit_set_nag_limit(
    callback: CallbackQuery, state: FSMContext, reminder_dao: ReminderDAO, user: User, l10n: dict[str, Any]
) -> None:
    _reset_auto_delete(callback.message)
    reminder_id = _parse_id_suffix(callback.data, "edit_set_nag_limit_")
    if reminder_id is None:
        return await callback.answer(l10n["invalid_action"], show_alert=True)
    reminder = await reminder_dao.get_owned(reminder_id, user.id)
    if not reminder:
        return await callback.answer(l10n["item_not_found"], show_alert=True)

    await state.set_state(ReminderWizard.waiting_for_nag_limit)
    await state.update_data(nag_limit_reminder_id=reminder.id)
    await callback.message.answer(
        l10n["nagging_limit_prompt"].format(
            count=max(0, int(reminder.nagging_max_repeats)),
            min=_NAG_LIMIT_MIN,
            max=_NAG_LIMIT_MAX,
        )
    )
    await callback.answer()


@router.message(ReminderWizard.waiting_for_nag_limit, F.text)
async def state_nag_limit(
    message: Message,
    state: FSMContext,
    reminder_dao: ReminderDAO,
    scheduler_service: SchedulerService,
    user: User,
    l10n: dict[str, Any],
) -> None:
    raw_value = message.text.strip() if message.text else ""
    try:
        nag_limit = int(raw_value)
    except ValueError:
        await message.answer(
            l10n["nagging_limit_invalid"].format(min=_NAG_LIMIT_MIN, max=_NAG_LIMIT_MAX)
        )
        return

    if nag_limit < _NAG_LIMIT_MIN or nag_limit > _NAG_LIMIT_MAX:
        await message.answer(
            l10n["nagging_limit_invalid"].format(min=_NAG_LIMIT_MIN, max=_NAG_LIMIT_MAX)
        )
        return

    state_data = await state.get_data()
    reminder_id = state_data.get("nag_limit_reminder_id")
    if not reminder_id:
        await state.clear()
        await message.answer(l10n.get("parse_error", "Error parsing text. Check the format."))
        return

    reminder = await reminder_dao.get_owned(int(reminder_id), user.id)
    if not reminder:
        await state.clear()
        await message.answer(l10n["item_not_found"])
        return

    reminder.nagging_max_repeats = nag_limit
    reminder.nagging_sent_count = min(max(0, int(reminder.nagging_sent_count)), nag_limit)
    if (
        not reminder.is_nagging
        or nag_limit == 0
        or reminder.nagging_sent_count >= nag_limit
    ):
        reminder.last_nag_chat_id = None
        reminder.last_nag_message_id = None
        scheduler_service.remove_nagging_job(reminder.id)
    else:
        # Raising the limit above a previously-exhausted chain leaves it
        # dead until the next main fire unless we explicitly resume it.
        scheduler_service.resume_nagging_if_stalled(reminder)

    await state.clear()
    await message.answer(
        l10n["nagging_limit_updated"].format(count=nag_limit),
        reply_markup=get_edit_keyboard(
            reminder.id,
            l10n,
            reminder.is_recurring,
            reminder.is_nagging,
            reminder.nagging_max_repeats,
            _rrule_text(reminder, l10n),
            remind_before_label=_format_remind_before_label(getattr(reminder, "remind_before_minutes", None), l10n),
        ),
    )


@router.callback_query(F.data == "show_completed")
async def callback_show_completed(
    callback: CallbackQuery, reminder_dao: ReminderDAO, user: User, l10n: dict[str, Any]
) -> None:
    completed = await reminder_dao.get_recent_completed_tasks(
        user.id,
        user.timezone,
        days=_COMPLETED_HISTORY_DAYS,
    )
    if not completed:
        await callback.answer(l10n["no_completed_tasks"], show_alert=True)
        return

    # 1.5: bound both item COUNT and per-item text length — an unbounded
    # history (recurring tasks completed daily over _COMPLETED_HISTORY_DAYS)
    # could otherwise exceed Telegram's 4096-char message limit and make
    # edit_text raise, dropping the whole screen. Same shape daily_briefs
    # already uses for the morning/evening brief.
    shown_completed, hidden_completed = limit_items(completed, _COMPLETED_HISTORY_LIMIT)
    lines = [l10n["completed_header"]]
    for task in shown_completed:
        completed_dt = task.completed_at or task.execution_time
        # Inside MarkdownV2 inline code (`...`), only `\` and `` ` `` need escaping;
        # escape_markdown_v2 would render literal backslashes (e.g. `05\.12`).
        dt_str = (
            format_time(completed_dt, user.timezone, user.show_utc_offset, "%d.%m %H:%M")
            .replace("\\", "\\\\")
            .replace("`", "\\`")
        )
        note = preview_line(task.last_completion_note) if task.last_completion_note else None
        note_suffix = f" — {escape_markdown_v2(note)}" if note else ""
        lines.append(f"✅ `{dt_str}`: ~{escape_markdown_v2(preview_line(task.reminder_text))}~{note_suffix}")
    if hidden_completed:
        lines.append(l10n.get("brief_items_more", "…and {count} more").format(count=hidden_completed))

    safe_text = "\n".join(lines)
    try:
        await callback.message.edit_text(
            safe_text, reply_markup=get_completed_tasks_keyboard(l10n), parse_mode="MarkdownV2"
        )
    except TelegramBadRequest:
        pass  # Concurrent tap or an edge case the length bound above didn't fully catch — safe to ignore.
    await callback.answer()


