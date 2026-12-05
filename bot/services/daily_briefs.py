"""
Daily Briefs Service — Sends Morning/Evening Summary Messages.

Runs as an hourly APScheduler cron job. For each user with active tasks,
checks if it is 09:00 (morning) or 23:00 (evening) in their local timezone
and sends the appropriate summary.
"""

import logging
from datetime import datetime, timedelta, timezone

import pytz
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import Message
from sqlalchemy import and_, or_, select, update

from bot.database.dao.habit_event import HabitEventDAO, cycle_key_for_fluid
from bot.database.dao.reminder import ReminderDAO
from bot.database.models import Reminder, User
from bot.keyboards.inline import (
    get_evening_wrapup_keyboard,
    get_fluid_completion_keyboard,
    get_fluid_pick_time_keyboard,
)
from bot.services.habit_pause import is_paused
from bot.services.notification_policy import notification_policy
from bot.utils.markdown import escape_markdown, strip_markdown_escapes
from bot.utils.time_ext import format_time, is_quiet_hours
from bot.utils.timezone import resolve_timezone

logger = logging.getLogger(__name__)

# A one-off reminder flips to status='completed' the moment it's marked done
# (recurring ones stay 'pending' via completed_for_execution_time instead —
# see Reminder.mark_done). Without also picking up recently-completed rows
# here, a user whose only tasks today were one-offs they finished drops out
# of the candidate list entirely and never gets an evening brief showing
# what they accomplished. Bounded to a short recent window rather than "ever
# completed" — an unbounded every-past-user scan on every tick doesn't scale.
_RECENT_COMPLETION_WINDOW = timedelta(days=2)

# Telegram caps messages at 4096 chars and inline keyboards at well under 100
# buttons; get_evening_wrapup_keyboard adds 3 buttons per pending task. An
# unbounded brief on a large task list used to exceed both, and _send_safe's
# TelegramBadRequest retry (plain text, same length) fails identically — the
# brief was silently dropped for the rest of the day (1.4). Cap what's
# rendered/buttoned to the first N (by the DAOs' existing execution_time
# ordering) plus a "…and N more" line, mirroring _TASKS_PAGE_SIZE's role for
# the "My Tasks" list.
_BRIEF_ITEMS_LIMIT = 20

# Limit task previews before escaping Markdown, then measure the combined
# message because sections and Markdown escapes share the same budget.
_LINE_PREVIEW_CHARS = 100
_BRIEF_MESSAGE_LIMIT = 4096


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _limit_items(items: list, limit: int = _BRIEF_ITEMS_LIMIT) -> tuple[list, int]:
    """Return (shown, hidden_count) — first *limit* items and how many were cut."""
    if len(items) <= limit:
        return list(items), 0
    return list(items[:limit]), len(items) - limit


def _preview_line(text: str, limit: int = _LINE_PREVIEW_CHARS) -> str:
    """Truncate *text* to *limit* chars with an ellipsis, if needed."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _build_morning_text(shown_tasks, hidden_count: int, user, l10n: dict, *, today: str | None = None) -> str:
    """*shown_tasks* must already be truncated by the caller via _limit_items
    — callers that also render a keyboard from the same list (none currently
    do for the morning brief) need it truncated identically."""
    lines = [l10n.get("brief_morning", "🌅 **Доброе утро! План на сегодня:**\n")]
    for t in shown_tasks:
        when = t.execution_time
        label = escape_markdown(_preview_line(t.reminder_text))
        snoozed_until = getattr(t, "snoozed_until", None)
        if snoozed_until is not None:
            series_today = format_time(when, user.timezone, fmt="%Y-%m-%d") == today
            cycle_open = t.completed_for_execution_time is None or t.completed_for_execution_time < when
            if series_today and cycle_open:
                snooze_today = format_time(snoozed_until, user.timezone, fmt="%Y-%m-%d") == today
                fmt = "%H:%M" if snooze_today else "%d.%m %H:%M"
                snooze_time = format_time(snoozed_until, user.timezone, user.show_utc_offset, fmt)
                label += " · " + escape_markdown(l10n["snoozed_until_short"].format(time=snooze_time))
            else:
                when = snoozed_until
        time_str = format_time(when, user.timezone, user.show_utc_offset, "%H:%M")
        lines.append(f"▫️ `{time_str}`: {label}")
    if hidden_count:
        lines.append(l10n.get("brief_items_more", "…and {count} more").format(count=hidden_count))
    return "\n".join(lines)


def _build_morning_brief(tasks, fluid_habits, user, l10n: dict, *, today: str | None = None) -> str:
    # Try the original layout first, then use previews and reduce both
    # sections together until they fit in one message.
    for item_limit in (None, *range(_BRIEF_ITEMS_LIMIT, 0, -1)):
        sections = []
        if tasks:
            shown_tasks, hidden_tasks = _limit_items(tasks, item_limit or _BRIEF_ITEMS_LIMIT)
            sections.append(_build_morning_text(shown_tasks, hidden_tasks, user, l10n, today=today))
        if fluid_habits:
            shown_fluid, hidden_fluid = (fluid_habits, 0) if item_limit is None else _limit_items(fluid_habits, item_limit)
            lines = [l10n.get("fluid_morning_title", "🌊 **Fluid habits for today:**")]
            for h in shown_fluid:
                title = h.reminder_text if item_limit is None else _preview_line(h.reminder_text)
                lines.append(f"▫️ {escape_markdown(title)}")
            if hidden_fluid:
                lines.append(l10n.get("brief_items_more", "…and {count} more").format(count=hidden_fluid))
            sections.append("\n".join(lines))
        text = "\n\n".join(sections)
        if len(text) <= _BRIEF_MESSAGE_LIMIT:
            break
    return text


def _build_evening_text(
    shown_completed,
    hidden_completed: int,
    shown_overdue,
    hidden_overdue: int,
    shown_upcoming,
    hidden_upcoming: int,
    total_completed: int,
    total_overdue: int,
    user,
    l10n: dict,
    *,
    preview_chars: int = _LINE_PREVIEW_CHARS,
) -> str:
    """*shown_completed*/*shown_overdue*/*shown_upcoming* must already be
    truncated by the caller via _limit_items — get_evening_wrapup_keyboard
    is built from the same *shown_overdue* list so the message and its
    buttons stay in sync.

    *shown_overdue* is pending tasks whose execution_time has already
    passed — genuinely missed. *shown_upcoming* is pending tasks still
    ahead of "now" today (2.3): rendering these as ❌ "missed" and offering
    a wrap-up Done/Not-done choice for them was wrong — they hadn't fired
    yet, there was nothing to report on.
    """
    lines = [
        l10n.get("brief_evening_title", "🌙 **Итоги дня:**"),
        l10n.get("brief_evening_done", "✅ Выполнено: {count}").format(count=total_completed),
        l10n.get("brief_evening_pending", "⏳ Осталось/Пропущено: {count}\n").format(count=total_overdue),
    ]
    for t in shown_completed:
        time_str = format_time(t.execution_time, user.timezone, user.show_utc_offset, "%H:%M")
        lines.append(f"✅ ~{escape_markdown(_preview_line(t.reminder_text, preview_chars))}~ ({time_str})")
    if hidden_completed:
        lines.append(l10n.get("brief_items_more", "…and {count} more").format(count=hidden_completed))
    for t in shown_overdue:
        time_str = format_time(t.execution_time, user.timezone, user.show_utc_offset, "%H:%M")
        lines.append(f"❌ {escape_markdown(_preview_line(t.reminder_text, preview_chars))} ({time_str})")
    if hidden_overdue:
        lines.append(l10n.get("brief_items_more", "…and {count} more").format(count=hidden_overdue))
    if shown_upcoming:
        lines.append("")
        lines.append(l10n.get("brief_evening_upcoming_title", "⏰ **Still today:**"))
        for t in shown_upcoming:
            time_str = format_time(t.execution_time, user.timezone, user.show_utc_offset, "%H:%M")
            lines.append(f"▫️ {escape_markdown(_preview_line(t.reminder_text, preview_chars))} ({time_str})")
        if hidden_upcoming:
            lines.append(l10n.get("brief_items_more", "…and {count} more").format(count=hidden_upcoming))
    return "\n".join(lines)


async def _claim_brief_slot(session, *, user, column, today_str: str) -> bool:
    """Atomically mark today's brief slot as sent, returning False if lost.

    A plain read-then-write (check the date, send, then persist the flag)
    has a TOCTOU window: if this job ever runs concurrently — an overlapping
    deploy, a stray second process, anything not ruled out by APScheduler's
    own single-process max_instances=1 — two ticks can both read "not sent
    yet" before either commits, and both send the identical brief. A single
    conditional UPDATE makes the claim atomic: SQLite serializes writers, so
    only one caller's UPDATE can match the WHERE clause and actually change
    a row; a loser sees rowcount 0 and must not send.
    """
    result = await session.execute(
        update(User)
        .where(User.id == user.id, or_(column.is_(None), column != today_str))
        .values(**{column.key: today_str})
    )
    await session.commit()
    claimed = result.rowcount == 1
    if claimed:
        setattr(user, column.key, today_str)
    return claimed


async def _release_brief_claim(session, *, user, column, today_str: str) -> None:
    """Undo a claim from _claim_brief_slot after a retryable send failure.

    Claiming the slot and delivering the message are different
    things. Without this, a claim that outlives a failed send (timeout,
    network error) makes the brief silently vanish for the rest of the
    day/week instead of retrying on the next tick — the atomic claim
    prevented a duplicate but got conflated with "delivered". Only release
    if the claim is still ours (column == today_str); if something else
    already changed it, leave it alone.
    """
    await session.execute(
        update(User)
        .where(User.id == user.id, column == today_str)
        .values(**{column.key: None})
    )
    await session.commit()
    setattr(user, column.key, None)


async def _send_safe(bot: Bot, user_id: int, text: str, reply_markup=None, disable_notification: bool = False):
    """Send a message, suppressing bot-blocked and bad-request errors.

    Falls back to plain text if Markdown entities fail to parse, so a stray
    unescaped character never causes the whole brief to be silently dropped.

    disable_notification: step 5 (2026-09-26 audit remediation) — True when
    notification_policy() says this brief falls inside the user's quiet
    hours; the brief still sends at its scheduled time, just silently,
    instead of being deferred like a regular reminder would be.

    Returns the sent Message (truthy) on success — callers that need the
    message_id, e.g. to pin it, can use it directly. Returns True if the
    outcome is final but there's no message to reference — the user has
    blocked the bot. Returns False only for a retryable failure
    (network/timeout/etc.), so callers know NOT to treat this as delivered.
    """
    try:
        return await bot.send_message(
            chat_id=user_id, text=text, parse_mode="Markdown", reply_markup=reply_markup,
            disable_notification=disable_notification,
        )
    except TelegramForbiddenError:
        logger.warning("User %s has blocked the bot — skipping brief.", user_id)
        return True
    except TelegramBadRequest as e:
        logger.error("Bad request sending brief to %s: %s — retrying without Markdown.", user_id, e)
        try:
            return await bot.send_message(
                chat_id=user_id,
                text=strip_markdown_escapes(text),
                parse_mode=None,
                reply_markup=reply_markup,
                disable_notification=disable_notification,
            )
        except Exception as retry_e:
            logger.error("Retry without Markdown also failed for %s: %s", user_id, retry_e, exc_info=True)
            return True
    except Exception as e:
        logger.error("Failed to send brief to %s: %s", user_id, e, exc_info=True)
        return False


async def _pin_brief_message(bot: Bot, session, user, message_id: int) -> None:
    """Pin the just-sent morning brief so it stays visible atop the chat all day.

    Best-effort: a pin failure (e.g. Telegram hiccup) shouldn't stop the
    fluid-habit extras that follow it, so errors are logged and swallowed.
    disable_notification=True because this is a pin of our own just-delivered
    message, not new information — a second notification would be noise.
    """
    try:
        await bot.pin_chat_message(chat_id=user.id, message_id=message_id, disable_notification=True)
    except Exception as e:
        logger.warning("Failed to pin morning brief message %s for user %s: %s", message_id, user.id, e)
        return
    user.pinned_brief_message_id = message_id
    await session.execute(
        update(User).where(User.id == user.id).values(pinned_brief_message_id=message_id)
    )
    await session.commit()


async def _unpin_brief_message(bot: Bot, session, user) -> None:
    """Unpin the morning brief once the evening summary has gone out.

    Clears the stored id regardless of whether the Telegram call succeeds —
    if it's already unpinned or the message is gone, there's nothing left to
    track, and leaving the stale id around would only make every future
    unpin attempt fail the same way forever.
    """
    message_id = user.pinned_brief_message_id
    try:
        await bot.unpin_chat_message(chat_id=user.id, message_id=message_id)
    except Exception as e:
        logger.warning("Failed to unpin brief message %s for user %s: %s", message_id, user.id, e)
    user.pinned_brief_message_id = None
    await session.execute(
        update(User).where(User.id == user.id).values(pinned_brief_message_id=None)
    )
    await session.commit()


# ---------------------------------------------------------------------------
# Main job function (canonical — registered by setup_daily_briefs)
# ---------------------------------------------------------------------------

async def get_users_needing_brief_check(session) -> list[int]:
    """User ids with briefs enabled that are worth checking this tick.

    Only users who have briefs enabled AND either an active pending
    reminder or something completed recently — looking at 'pending' alone
    would drop a user who finished every task today (their only reminders
    being one-offs, which flip to status='completed' on mark_done —
    recurring ones stay 'pending') out entirely, losing tonight's "here's
    what you got done" evening brief. Bounded to
    _RECENT_COMPLETION_WINDOW, not "ever completed" — that would scan
    every past user on every tick.
    """
    recent_completed_cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - _RECENT_COMPLETION_WINDOW
    result = await session.execute(
        select(User.id)
        .distinct()
        .join(Reminder)
        .where(
            User.briefs_enabled.is_(True),
            # 2.7: a user who blocked the bot will only ever get
            # TelegramForbiddenError — no reason to run this whole query
            # and the per-user brief-building work that follows for them.
            User.bot_blocked_at.is_(None),
            or_(
                and_(Reminder.status == "pending", Reminder.pending_delete_at.is_(None)),
                and_(
                    Reminder.completed_at.is_not(None),
                    Reminder.completed_at >= recent_completed_cutoff,
                ),
            ),
        )
    )
    return list(result.scalars().all())


async def process_daily_briefs() -> None:
    """Process morning/evening briefs for all users with active tasks."""
    from bot.context import get_context
    try:
        ctx = get_context()
    except RuntimeError:
        logger.error("Failed to process daily briefs: AppContext not set")
        return

    bot = ctx.bot
    session_pool_factory = ctx.session_pool
    # 1.5: debug, not info — this job runs every minute (see
    # setup_daily_briefs' cron registration below), so an info-level line
    # here means one log line per minute for the life of the process, on
    # top of whatever every other per-minute cron job in this package logs
    # the same way. With Docker's default (unbounded) json-file log
    # driver, that alone amounts to gigabytes over months on a small VPS.
    logger.debug("Starting daily briefs check...")

    try:
        async with session_pool_factory() as session:
            user_ids = await get_users_needing_brief_check(session)

        # 2.3: one batch query for every candidate's full User row instead
        # of a per-candidate session-open-and-get_by_id (below, previously)
        # — same fix as missed_recovery.py/habit_sweeper.py/
        # habit_reports.py. Safe to use a detached row throughout this
        # function's body: every user-state write here goes through an
        # explicit `update(User)...` statement keyed by user.id (see the
        # comment above the one place that used to rely on dirty-tracking
        # instead), never on `user` being attached to the session that
        # eventually commits.
        candidates: list[User] = []
        if user_ids:
            async with session_pool_factory() as session:
                result = await session.execute(select(User).where(User.id.in_(user_ids)))
                candidates = result.scalars().all()

        for user in candidates:
            async with session_pool_factory() as session:
                # Each user is isolated in its own try/except (mirroring
                # habit_reports.py) — a single try/except at the function level
                # would let an error anywhere in one user's processing (e.g. a
                # transient SQLite "database is locked" during commit — likely
                # here since several per-minute cron jobs share one sqlite
                # file) abort the rest of the batch, leaving that user's
                # last_morning/evening_brief_date uncommitted even though the
                # brief had already been sent — causing the identical brief to
                # resend on the next tick.
                try:
                    try:
                        tz = resolve_timezone(user.timezone)
                    except Exception:
                        logger.warning("Invalid timezone '%s' for user %s, using UTC", user.timezone, user.id)
                        tz = pytz.UTC

                    local_time_str = datetime.now(tz).strftime("%H:%M")
                    # The morning/evening brief itself is exempt from quiet hours —
                    # it fires exactly at the time the user configured, so suppressing
                    # or deferring it (e.g. default evening_brief_time == default
                    # quiet_hours_start) would silently make the brief unreachable.
                    # Step 5 (2026-09-26 audit remediation): delivered silently
                    # instead — see notification_policy's module docstring.
                    # Quiet hours still fully suppress the ancillary fluid-habit
                    # prompts below (is_quiet), which aren't summaries.
                    is_quiet = is_quiet_hours(user, datetime.now(tz))
                    brief_disable_notification = notification_policy(user, "brief", datetime.now(tz)) == "silent"
                    reminder_dao = ReminderDAO(session)
                    habit_event_dao = HabitEventDAO(session)

                    from bot.lexicon import get_l10n
                    l10n = get_l10n(user.language)
                    fluid_habits = [
                        h for h in await reminder_dao.get_active_fluid_habits(user.id) if not is_paused(h)
                    ]  # step 13: paused habits get no fluid prompts/listing
                    today_str = datetime.now(tz).date().isoformat()

                    morning_brief_time = getattr(user, 'morning_brief_time', "09:00")
                    evening_brief_time = getattr(user, 'evening_brief_time', "23:00")
                    # If the user configured evening_brief_time at or before
                    # morning_brief_time, there's no valid morning..evening window
                    # to bound — fall back to an open-ended morning check instead
                    # of one that can never be true, which would otherwise
                    # silently and permanently suppress the morning brief.
                    has_valid_window = evening_brief_time > morning_brief_time
                    morning_due = (
                        local_time_str >= morning_brief_time
                        and (not has_valid_window or local_time_str < evening_brief_time)
                        and getattr(user, 'last_morning_brief_date', None) != today_str
                    )
                    evening_due = (
                        local_time_str >= evening_brief_time
                        and getattr(user, 'last_evening_brief_date', None) != today_str
                    )

                    if (
                        has_valid_window
                        and local_time_str >= evening_brief_time
                        and getattr(user, 'last_morning_brief_date', None) != today_str
                    ):
                        # The morning window (morning_brief_time..evening_brief_time)
                        # has already fully passed today — e.g. the bot was down, or
                        # briefs got enabled after evening_brief_time. Sending a
                        # "good morning" brief this late would be confusing; mark
                        # it as handled instead of sending a stale one.
                        #
                        # 2.3: explicit UPDATE alongside the attribute set — every
                        # other user-state write in this function already does
                        # both (see _claim_brief_slot/_pin_brief_message/etc.), so
                        # persistence never depends on `user` being the specific
                        # ORM-tracked instance this session happened to load; this
                        # was the one exception, relying on dirty-tracking plus the
                        # eventual commit() below. Making it explicit is what lets
                        # `user` safely be a batch-prefetched (and here, detached)
                        # row instead of a fresh per-candidate get_by_id fetch.
                        user.last_morning_brief_date = today_str
                        await session.execute(
                            update(User).where(User.id == user.id).values(last_morning_brief_date=today_str)
                        )

                    if morning_due:
                        # Atomically claim today's morning slot before sending —
                        # see _claim_brief_slot. A lost claim means another
                        # (possibly concurrent) run already handled this user
                        # today, so skip the brief and its extras entirely.
                        claimed = await _claim_brief_slot(
                            session, user=user, column=User.last_morning_brief_date, today_str=today_str
                        )
                        if claimed:
                            tasks = await reminder_dao.get_today_pending_tasks(user.id, user.timezone, include_snoozed=True)
                            # Merged into a single message (was two separate sends)
                            # so there's exactly one brief to pin for the day.
                            fluid_brief_only = [h for h in fluid_habits if (h.fluid_mode or "brief_only") == "brief_only"]
                            text = _build_morning_brief(tasks, fluid_brief_only, user, l10n, today=today_str)

                            delivered = True
                            sent_message = None
                            if text:
                                result = await _send_safe(
                                    bot, user.id, text,
                                    disable_notification=brief_disable_notification,
                                )
                                delivered = bool(result)
                                if isinstance(result, Message):
                                    sent_message = result
                                if delivered:
                                    logger.info("Morning brief sent to user %s", user.id)

                            if not delivered:
                                # Retryable failure — release the claim so a
                                # later tick today retries instead of the
                                # brief silently vanishing until tomorrow.
                                # Skip the best-effort fluid extras below;
                                # they'll run on the retry that follows.
                                await _release_brief_claim(
                                    session, user=user, column=User.last_morning_brief_date, today_str=today_str
                                )
                            else:
                                if sent_message is not None:
                                    await _pin_brief_message(bot, session, user, sent_message.message_id)
                                try:
                                    for h in fluid_habits:
                                        if is_quiet:
                                            continue
                                        if (h.fluid_mode or "brief_only") != "ask_time":
                                            continue
                                        if h.fluid_planned_date == today_str:
                                            continue
                                        await _send_safe(
                                            bot,
                                            user.id,
                                            l10n.get("fluid_pick_time_prompt", "🌊 **Plan your fluid habit:**\nPick today’s reminder time for: **{habit}**").format(habit=escape_markdown(h.reminder_text)),
                                            reply_markup=get_fluid_pick_time_keyboard(h.id, l10n),
                                        )
                                        logger.info("Fluid pick-time prompt sent to user %s for habit %s", user.id, h.id)
                                except Exception as e:
                                    logger.error("Error sending fluid-habit morning extras for user %s: %s", user.id, e, exc_info=True)

                    elif evening_due:
                        # Also reset in habit_sweeper.sweep_habit_cycles every minute —
                        # briefs_enabled=False or a suppressed brief must not leave a
                        # stale streak stuck until the user reopens the app.
                        # Kept here too so the reset isn't delayed until evening_due
                        # for users who do get briefs.
                        for h in fluid_habits:
                            await reminder_dao.reset_stale_fluid_streak_if_needed(h.id, user.timezone)

                        # Same atomic claim as the morning branch above.
                        claimed = await _claim_brief_slot(
                            session, user=user, column=User.last_evening_brief_date, today_str=today_str
                        )
                        if claimed:
                            completed = await reminder_dao.get_today_completed_tasks(user.id, user.timezone)
                            pending = await reminder_dao.get_today_pending_tasks(user.id, user.timezone)
                            # 2.3: get_today_pending_tasks returns every pending
                            # task for the local day, including ones whose time
                            # hasn't arrived yet (e.g. a 23:30 task checked by a
                            # 23:00 evening brief). Rendering those as ❌ "missed"
                            # and offering a wrap-up Done/Not-done choice for a
                            # task that hasn't fired is wrong on both counts —
                            # split by whether execution_time has actually passed.
                            now_utc_naive = datetime.now(timezone.utc).replace(tzinfo=None)
                            overdue = [t for t in pending if t.execution_time <= now_utc_naive]
                            upcoming = [t for t in pending if t.execution_time > now_utc_naive]
                            delivered = True
                            if completed or pending:
                                shown_completed, hidden_completed = _limit_items(completed)
                                shown_overdue, hidden_overdue = _limit_items(overdue)
                                shown_upcoming, hidden_upcoming = _limit_items(upcoming)
                                # Shorten previews only on overflow so every shown
                                # overdue task keeps its wrap-up buttons.
                                preview_chars = _LINE_PREVIEW_CHARS
                                while preview_chars > 0:
                                    text = _build_evening_text(
                                        shown_completed,
                                        hidden_completed,
                                        shown_overdue,
                                        hidden_overdue,
                                        shown_upcoming,
                                        hidden_upcoming,
                                        len(completed),
                                        len(overdue),
                                        user,
                                        l10n,
                                        preview_chars=preview_chars,
                                    )
                                    if len(text) <= _BRIEF_MESSAGE_LIMIT:
                                        break
                                    preview_chars //= 2
                                delivered = await _send_safe(
                                    bot,
                                    user.id,
                                    text,
                                    reply_markup=get_evening_wrapup_keyboard(shown_overdue, l10n) if shown_overdue else None,
                                    disable_notification=brief_disable_notification,
                                )
                                if delivered:
                                    logger.info("Evening brief sent to user %s", user.id)
                                    if getattr(user, 'pinned_brief_message_id', None) is not None:
                                        await _unpin_brief_message(bot, session, user)
                            elif getattr(user, 'pinned_brief_message_id', None) is not None:
                                # 7: no completed/pending tasks means no evening
                                # message is sent at all — but the morning brief's
                                # pin still needs clearing, or it stays pinned
                                # forever and blocks the next morning's pin.
                                await _unpin_brief_message(bot, session, user)

                            if not delivered:
                                # Retryable failure — see the morning branch above.
                                await _release_brief_claim(
                                    session, user=user, column=User.last_evening_brief_date, today_str=today_str
                                )
                            else:
                                try:
                                    # "Cycle resolved today" is defined by the presence of a habit
                                    # event, not by fluid_last_completed_date — otherwise a user who
                                    # tapped "Not today" this morning would be asked again tonight.
                                    pending_fluid = [
                                        h
                                        for h in fluid_habits
                                        if not await habit_event_dao.has_event_for_cycle(h.id, cycle_key_for_fluid(today_str))
                                    ]
                                    if pending_fluid and not is_quiet:
                                        shown_fluid, hidden_fluid = _limit_items(pending_fluid)
                                        fluid_check_text = l10n.get(
                                            "fluid_evening_check", "🌙 **Before evening wrap-up:**\nMark completed fluid habits:"
                                        )
                                        if hidden_fluid:
                                            fluid_check_text += "\n" + l10n.get(
                                                "brief_items_more", "…and {count} more"
                                            ).format(count=hidden_fluid)
                                        await _send_safe(
                                            bot,
                                            user.id,
                                            fluid_check_text,
                                            reply_markup=get_fluid_completion_keyboard(shown_fluid, l10n),
                                        )
                                except Exception as e:
                                    logger.error("Error sending fluid-completion prompt for user %s: %s", user.id, e, exc_info=True)

                    await session.commit()
                except Exception as e:
                    await session.rollback()
                    logger.error("Error processing daily brief for user %s: %s", user.id, e, exc_info=True)

    except Exception as e:
        logger.error("Error in daily briefs job: %s", e, exc_info=True)


# ---------------------------------------------------------------------------
# Scheduler registration
# ---------------------------------------------------------------------------

def setup_daily_briefs(scheduler) -> None:
    """Register the minutely cron job for daily briefs. Call once at startup."""
    logger.info("Registering minutely daily briefs cron job")
    scheduler.add_job(
        process_daily_briefs,
        "cron",
        minute="*",
        id="daily_briefs_minutely",
        replace_existing=True,
        # 1.4: memory jobstore, not the default SQLAlchemyJobStore — this
        # job is re-registered with replace_existing=True on every single
        # startup anyway, so there is no benefit to persisting it, and the
        # persistent store is reserved for reminder jobs (see bot/__main__.py).
        jobstore="memory",
    )
