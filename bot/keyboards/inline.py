"""Inline keyboards for Porabot."""

from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.config import config
from bot.services.health_access import mini_app_url, web_open_to
from bot.utils.time_ext import format_time, local_time_on_date, local_time_today_or_tomorrow
from bot.utils.timezone import resolve_timezone

TIME_SLOT_HOURS = (9, 14, 19, 23)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def base_date_has_slots(user_timezone: str, base_date: date) -> bool:
    """True when at least one time-of-day slot on *base_date* is still in the
    future (same >1 minute margin the save step enforces). False for a day in
    the past or a today whose slots have all passed."""
    cutoff = _now_utc() + timedelta(minutes=1)
    return any(local_time_on_date(user_timezone, base_date, h) > cutoff for h in TIME_SLOT_HOURS)


def _format_utc_offset(tz_name: str) -> str:
    """Return current UTC offset label like UTC+03:00 for a timezone."""
    try:
        tz = resolve_timezone(tz_name)
        now_local = datetime.now(tz)
        raw = now_local.strftime("%z")  # +HHMM
        if raw and len(raw) == 5:
            return f"UTC{raw[:3]}:{raw[3:]}"
    except Exception:
        pass
    return "UTC+00:00"


# =============================================================================
# TIME SELECTION KEYBOARDS
# =============================================================================

def get_time_selection_keyboard(
    user_timezone: str,
    l10n: dict[str, Any],
    show_utc_offset: bool = False,
    base_date: Optional[date] = None,
    *,
    draft_id: str,
) -> InlineKeyboardMarkup:
    """
    Keyboard for choosing reminder time.

    Every button except cancel carries ``draft_id`` (the FSM draft the
    keyboard was shown for), so a button left in an older message cannot
    apply its time to a different, newer draft. Formats (all < 64 bytes):
    ``td:<draft>:<minutes>``, ``tf:<draft>:<epoch>``, ``tt:<draft>``,
    ``tm:<draft>``.

    If a fixed time-of-day has passed today, it rolls over to tomorrow.

    Args:
        user_timezone: User's timezone string (e.g., 'Europe/Moscow')
        l10n: Localization dictionary
        show_utc_offset: Whether to append UTC offset in parentheses
        base_date: when the day is already known (the parser recognized
            "понедельник"/"tomorrow" but no clock time — see
            reminders_shared._resolve_time_and_respond), the time-of-day
            slots land on THIS date instead of today/tomorrow, and the
            now-relative delta/"tomorrow" buttons (which would silently
            ignore the recognized day) are dropped — only "pick an hour
            for that day" or manual entry make sense here.

    Returns:
        InlineKeyboardMarkup with time selection buttons

    Example:
        >>> markup = get_time_selection_keyboard("Europe/Moscow", ru)
        # Shows +15m, +30m, +1ч, etc. plus time-of-day slots
    """
    builder = InlineKeyboardBuilder()

    if base_date is None:
        # Row 1: Delta buttons (add X minutes/hours to now)
        builder.row(
            InlineKeyboardButton(text=l10n["time_delta_15m"], callback_data=f"td:{draft_id}:15"),
            InlineKeyboardButton(text=l10n["time_delta_30m"], callback_data=f"td:{draft_id}:30"),
            InlineKeyboardButton(text=l10n["time_delta_1h"], callback_data=f"td:{draft_id}:60"),
            InlineKeyboardButton(text=l10n["time_delta_2h"], callback_data=f"td:{draft_id}:120"),
            InlineKeyboardButton(text=l10n["time_delta_3h"], callback_data=f"td:{draft_id}:180"),
        )

    # Row 2-3: Time-of-day slots (morning, day, evening, night)
    times = list(zip(
        (l10n["time_morning"], l10n["time_day"], l10n["time_evening"], l10n["time_night"]),
        TIME_SLOT_HOURS, strict=False,
    ))

    buttons: list[InlineKeyboardButton] = []
    for label, hour in times:
        if base_date is not None:
            target_time = local_time_on_date(user_timezone, base_date, hour)
            if target_time <= _now_utc() + timedelta(minutes=1):
                continue  # a slot already in the past can't be saved
        else:
            # 1.3: DST-safe — see local_time_today_or_tomorrow's docstring
            # for why this replaced a plain now.replace(hour=...) +
            # timedelta(days=1).
            target_time = local_time_today_or_tomorrow(user_timezone, hour)

        callback_val = int(target_time.timestamp())
        time_str = format_time(target_time, user_timezone, show_utc_offset, "%H:%M")
        buttons.append(
            InlineKeyboardButton(
                text=f"{label} {format_time(target_time, user_timezone, fmt='%d.%m')} ({time_str})",
                callback_data=f"tf:{draft_id}:{callback_val}",
            )
        )

    # Split into two rows for better layout
    if buttons[:2]:
        builder.row(*buttons[:2])
    if buttons[2:]:
        builder.row(*buttons[2:])

    # Row 4: Other options (tomorrow, manual entry) — "tomorrow" only
    # makes sense relative to today, so it's dropped once a specific day
    # is already known.
    if base_date is None:
        builder.row(
            InlineKeyboardButton(text=l10n["time_tomorrow"], callback_data=f"tt:{draft_id}"),
            InlineKeyboardButton(text=l10n["time_manual"], callback_data=f"tm:{draft_id}"),
        )
    else:
        builder.row(InlineKeyboardButton(text=l10n["time_manual"], callback_data=f"tm:{draft_id}"))

    # Row 5: Cancel option (escape route for wizard)
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_cancel", "❌ Отмена"),
            callback_data="cancel_wizard"
        )
    )

    return builder.as_markup()


def get_timezone_keyboard(l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """
    Keyboard for selecting timezone.

    Returns:
        InlineKeyboardMarkup with timezone options

    Example:
        >>> markup = get_timezone_keyboard()
        # Shows the presets for the user's language (l10n['tz_presets']).
    """
    builder = InlineKeyboardBuilder()
    zones = [
        ("America/New_York", l10n.get("tz_label_america_new_york", "US Eastern (EST/EDT)")),
        ("America/Chicago", l10n.get("tz_label_america_chicago", "US Central (CST/CDT)")),
        ("America/Denver", l10n.get("tz_label_america_denver", "US Mountain (MST/MDT)")),
        ("America/Los_Angeles", l10n.get("tz_label_america_los_angeles", "US Pacific (PST/PDT)")),
        ("Europe/London", l10n.get("tz_label_europe_london", "London (GMT/BST)")),
        ("Europe/Berlin", l10n.get("tz_label_europe_berlin", "Berlin (CET/CEST)")),
        ("Europe/Kyiv", l10n.get("tz_label_europe_kyiv", "Kyiv")),
        ("Europe/Moscow", l10n.get("tz_label_europe_moscow", "Moscow")),
        ("Asia/Dubai", l10n.get("tz_label_asia_dubai", "Dubai")),
        ("Asia/Almaty", l10n.get("tz_label_asia_almaty", "Almaty")),
        ("Asia/Tokyo", l10n.get("tz_label_asia_tokyo", "Tokyo")),
        ("Asia/Singapore", l10n.get("tz_label_asia_singapore", "Singapore")),
        ("UTC", l10n.get("tz_label_utc", "UTC")),
    ]
    # Manual entry first, then popular presets.
    builder.row(
        InlineKeyboardButton(
            text=l10n["tz_fixed"],
            callback_data="set_tz_manual"
        )
    )
    builder.row(InlineKeyboardButton(text=l10n["tz_region"], callback_data="timezone_region"))
    # U-04 (2026-11-04 audit): presets follow the user's language — the
    # fixed list above started with four US zones and had no Minsk,
    # Yekaterinburg, Novosibirsk, Tashkent, Madrid, Mexico City, São Paulo…
    # for an audience that is mostly ru/es/pt. Two per row keeps it short.
    if l10n.get("tz_presets"):
        zones = [tuple(item) for item in l10n["tz_presets"]]
    preset_buttons = [
        InlineKeyboardButton(text=f"{label} ({_format_utc_offset(tz)})", callback_data=f"set_tz_{tz}")
        for tz, label in zones
    ]
    for i in range(0, len(preset_buttons), 2):
        builder.row(*preset_buttons[i:i + 2])
    return builder.as_markup()


# =============================================================================
# EDIT KEYBOARD (for existing tasks)
# =============================================================================

def get_edit_keyboard(
    reminder_id: int,
    l10n: dict[str, Any],
    is_recurring: bool = False,
    is_nagging: bool = False,
    nagging_max_repeats: int = 3,
    rrule_text: str = "Нет",
    remind_before_label: Optional[str] = None,
) -> InlineKeyboardMarkup:
    """
    Keyboard for editing an existing task.

    Args:
        reminder_id: Primary key of the reminder
        l10n: Localization dictionary
        is_recurring: Whether this is a recurring task
        is_nagging: Whether nagging is enabled
        nagging_max_repeats: Max number of nagging follow-up messages
        rrule_text: Recurrence rule text (e.g., "FREQ=DAILY")

    Returns:
        InlineKeyboardMarkup with edit options

    Example:
        >>> markup = get_edit_keyboard(123, ru, is_recurring=True)
        # Shows repeat toggle, nagging status, delete button
    """
    builder = InlineKeyboardBuilder()

    builder.row(InlineKeyboardButton(text=l10n.get("rename_button","Name"),callback_data=f"rename_task_{reminder_id}"))

    # Toggle recurrence. Shown for every task, not just already-recurring
    # ones — every new task is created with is_recurring=False, so gating
    # this button on is_recurring made it impossible to ever turn recurrence
    # on for a plain task through the UI. rrule_text already defaults to
    # "None" (via _rrule_text) when the task isn't recurring.
    builder.row(
        InlineKeyboardButton(
            text=f"{l10n['btn_repeat_prefix']} {rrule_text}",
            callback_data=f"edit_repeat_menu_{reminder_id}"
        )
    )

    # Toggle nagging with icon
    nagging_status = l10n["status_on"] if is_nagging else l10n["status_off"]
    nagging_icon = "🔥" if is_nagging else "❄️"
    builder.row(
        InlineKeyboardButton(
            text=l10n["btn_nagging_prefix"].format(icon=nagging_icon) + f" {nagging_status}",
            callback_data=f"edit_toggle_nagging_{reminder_id}",
        )
    )

    # Per-task/habit nagging repeats limit.
    builder.row(
        InlineKeyboardButton(
            text=l10n["btn_nagging_repeats_prefix"].format(count=max(0, int(nagging_max_repeats))),
            callback_data=f"edit_set_nag_limit_{reminder_id}",
        )
    )

    # Advance pre-reminder offset.
    pre_status = remind_before_label or l10n["status_off"]
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_pre_reminder_prefix", "⏳ Remind before: {value}").format(value=pre_status),
            callback_data=f"edit_pre_menu_{reminder_id}",
        )
    )

    # Change the scheduled time in place, without recreating the reminder.
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_edit_time", "🕒 Change time"),
            callback_data=f"edit_edit_{reminder_id}",
        )
    )

    # Snooze & Focus session.
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_snooze", "⏰ Snooze"),
            callback_data=f"snooze_show_{reminder_id}",
        ),
        InlineKeyboardButton(
            text=l10n.get("btn_focus_25m", "🎯 Focus 25m"),
            callback_data=f"focus_start_{reminder_id}_25",
        ),
    )

    # Delete button
    builder.row(
        InlineKeyboardButton(text=l10n["btn_delete"], callback_data=f"edit_delete_{reminder_id}")
    )

    # Cancel option (escape route)
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("close_settings", l10n.get("btn_close", "Close")),
            callback_data=f"task_view_{reminder_id}"
        )
    )

    return builder.as_markup()


def get_saved_task_keyboard(reminder_id: int, l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """Compact keyboard shown right after a reminder is saved (step 4,
    2026-09-26 audit remediation) — deliberately NOT get_edit_keyboard's
    full options menu (repeat/nagging/snooze/…), and deliberately without
    its "cancel_wizard" button: there is no wizard in progress any more at
    this point, so that button used to delete the just-shown confirmation
    and claim "Reminder creation cancelled" for an already-persisted task.

    "Изменить" reuses the same task_settings_ callback the task list's ⚙️
    button opens; "Удалить" reuses del_task_'s existing soft-delete/undo
    flow; "Закрыть" reuses done_close, which only hides this keyboard.
    """
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_edit", "✏️ Изменить"), callback_data=f"task_settings_{reminder_id}"),
        InlineKeyboardButton(text=l10n["btn_delete"], callback_data=f"del_task_{reminder_id}"),
    )
    builder.row(InlineKeyboardButton(text=l10n["btn_close"], callback_data="done_close"))
    return builder.as_markup()


# =============================================================================
# REPEAT BUILDER KEYBOARDS (3.1: full RRULE construction UI)
# =============================================================================

RRULE_WEEKDAY_CODES = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]


def get_repeat_builder_keyboard(
    reminder_id: int,
    l10n: dict[str, Any],
    end_label: str,
    *,
    repeat_after_completion: bool = False,
) -> InlineKeyboardMarkup:
    """Main menu of the repeat (RRULE) builder — replaces the old 4-option
    cycling button with real construction options over the existing
    next_occurrence_utc/rrulestr engine."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_repeat_none", "🚫 No repeat"), callback_data=f"rrb_none_{reminder_id}")
    )
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_repeat_daily", "📆 Every day"), callback_data=f"rrb_daily_{reminder_id}")
    )
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_repeat_weekdays_opt", "💼 Weekdays"), callback_data=f"rrb_weekdays_{reminder_id}"),
        InlineKeyboardButton(text=l10n.get("btn_repeat_weekend_opt", "🏖 Weekend"), callback_data=f"rrb_weekend_{reminder_id}"),
    )
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_repeat_weekly", "🗓 Weekly (same day)"), callback_data=f"rrb_weekly_{reminder_id}"),
    )
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_repeat_interval", "🔢 Every N days"), callback_data=f"rrb_interval_{reminder_id}"),
        InlineKeyboardButton(text=l10n.get("btn_repeat_custom_days", "☑️ Pick weekdays"), callback_data=f"rrb_customdays_{reminder_id}"),
    )
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_repeat_monthly", "📅 Monthly on day"), callback_data=f"rrb_monthly_{reminder_id}"),
        InlineKeyboardButton(text=l10n.get("btn_repeat_last_weekday", "🏁 Last workday"), callback_data=f"rrb_lastwd_{reminder_id}"),
    )
    mode_label = (
        l10n.get("repeat_mode_after_done", "after completion")
        if repeat_after_completion
        else l10n.get("repeat_mode_schedule", "on schedule")
    )
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_repeat_mode", "🔄 Mode: {mode}").format(mode=mode_label),
            callback_data=f"rrb_mode_{reminder_id}",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_repeat_end", "⏳ End: {end}").format(end=end_label),
            callback_data=f"rrb_end_{reminder_id}",
        )
    )
    builder.row(InlineKeyboardButton(text=l10n.get("btn_repeat_back", "🔙 Back"), callback_data=f"rrb_back_{reminder_id}"))
    return builder.as_markup()


def get_pre_reminder_keyboard(
    reminder_id: int,
    l10n: dict[str, Any],
    current_minutes: Optional[int] = None,
) -> InlineKeyboardMarkup:
    """Picker for advance pre-reminder offset (minutes before execution_time)."""
    builder = InlineKeyboardBuilder()
    active = int(current_minutes or 0)
    presets = [
        (0, l10n["status_off"]),
        (5, l10n.get("pre_opt_5m", "5 min")),
        (15, l10n.get("pre_opt_15m", "15 min")),
        (30, l10n.get("pre_opt_30m", "30 min")),
        (60, l10n.get("pre_opt_1h", "1 hour")),
        (1440, l10n.get("pre_opt_1d", "1 day")),
    ]
    row: list[InlineKeyboardButton] = []
    for minutes, label in presets:
        prefix = "✅ " if active == minutes else ""
        row.append(
            InlineKeyboardButton(
                text=f"{prefix}{label}",
                callback_data=f"pre_set_{reminder_id}_{minutes}",
            )
        )
        if len(row) == 3:
            builder.row(*row)
            row = []
    if row:
        builder.row(*row)
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_repeat_back", "🔙 Back"), callback_data=f"rrb_back_{reminder_id}")
    )
    return builder.as_markup()


def _done_callback(reminder_id: int, cycle_due_ts: Optional[int]) -> str:
    """Done names the occurrence it is about: on an advance notice that is one
    still ahead, which a bare id cannot tell from the one that fired last."""
    return f"done_task_{reminder_id}" if cycle_due_ts is None else f"done_task_{reminder_id}_{int(cycle_due_ts)}"


def get_pre_reminder_notice_keyboard(
    reminder_id: int, l10n: dict[str, Any], *, cycle_due_ts: Optional[int] = None
) -> InlineKeyboardMarkup:
    """Compact keyboard on an advance pre-reminder ping."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text=l10n["btn_done"], callback_data=_done_callback(reminder_id, cycle_due_ts)),
        InlineKeyboardButton(
            text=l10n.get("btn_focus_25m", "🎯 Focus 25m"),
            callback_data=f"focus_start_{reminder_id}_25",
        ),
    )
    builder.row(InlineKeyboardButton(text=l10n["btn_close"], callback_data="done_close"))
    return builder.as_markup()


def get_focus_running_keyboard(
    reminder_id: int, l10n: dict[str, Any], *, cycle_due_ts: Optional[int] = None
) -> InlineKeyboardMarkup:
    """Keyboard shown while a focus timer is running."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text=l10n["btn_done"], callback_data=_done_callback(reminder_id, cycle_due_ts)),
        InlineKeyboardButton(
            text=l10n.get("btn_focus_stop", "⏹ Stop timer"),
            callback_data=f"focus_cancel_{reminder_id}",
        ),
    )
    return builder.as_markup()


def get_focus_finished_keyboard(
    reminder_id: int, l10n: dict[str, Any], *, cycle_due_ts: Optional[int] = None
) -> InlineKeyboardMarkup:
    """Keyboard shown when a focus session finishes."""
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text=l10n["btn_done"], callback_data=_done_callback(reminder_id, cycle_due_ts)))
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_focus_more_25m", "🎯 +25 min"),
            callback_data=f"focus_start_{reminder_id}_25",
        ),
        InlineKeyboardButton(
            text=l10n.get("btn_focus_more_15m", "☕ +15 min"),
            callback_data=f"focus_start_{reminder_id}_15",
        ),
    )
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_snooze", "⏰ Snooze"),
            callback_data=f"snooze_show_{reminder_id}",
        )
    )
    return builder.as_markup()


def get_repeat_weekday_keyboard(
    reminder_id: int,
    l10n: dict[str, Any],
    selected: set[str],
) -> InlineKeyboardMarkup:
    """Checkbox picker for arbitrary weekday combinations (BYDAY=...)."""
    builder = InlineKeyboardBuilder()
    names = l10n.get("weekday_names") or ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    row: list[InlineKeyboardButton] = []
    for i, code in enumerate(RRULE_WEEKDAY_CODES):
        mark = "✅" if code in selected else "⬜"
        label = names[i] if i < len(names) else code
        row.append(InlineKeyboardButton(text=f"{mark} {label}", callback_data=f"rrb_wd_{reminder_id}_{code}"))
        if len(row) == 4:
            builder.row(*row)
            row = []
    if row:
        builder.row(*row)
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_repeat_done_days", "✅ Done"), callback_data=f"rrb_wddone_{reminder_id}")
    )
    builder.row(InlineKeyboardButton(text=l10n.get("btn_repeat_back", "🔙 Back"), callback_data=f"rrb_open_{reminder_id}"))
    return builder.as_markup()


def get_repeat_end_keyboard(reminder_id: int, l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """End-condition submenu: unlimited / COUNT= / UNTIL=."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_repeat_end_none", "♾ Unlimited"), callback_data=f"rrb_endnone_{reminder_id}")
    )
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_repeat_end_count", "🔢 After N times"), callback_data=f"rrb_endcount_{reminder_id}"),
        InlineKeyboardButton(text=l10n.get("btn_repeat_end_until", "📅 Until date"), callback_data=f"rrb_enduntil_{reminder_id}"),
    )
    builder.row(InlineKeyboardButton(text=l10n.get("btn_repeat_back", "🔙 Back"), callback_data=f"rrb_open_{reminder_id}"))
    return builder.as_markup()


def get_undo_delete_keyboard(reminder_id: int, l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """Keyboard shown after deletion with a time-limited Undo button."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_delete_undo", "↩ Undo delete"),
            callback_data=f"undo_del_{reminder_id}",
        )
    )
    return builder.as_markup()


# =============================================================================
# TASK DONE KEYBOARD (for reminder notifications)
# =============================================================================

def get_task_done_keyboard(
    reminder_id: int,
    l10n: dict[str, Any],
    show_time_of_day_options: bool = True,
    cycle_due_ts: Optional[int] = None,
    show_not_today: bool = False,
    show_not_done: bool = False,
    is_recurring: bool = False,
    snooze_origin: bool = False,
    show_focus: bool = False,
) -> InlineKeyboardMarkup:
    """
    Keyboard for marking a task as done or snoozing.

    This is shown when a reminder fires and the user needs to acknowledge it.

    Args:
        reminder_id: Primary key of the reminder
        l10n: Localization dictionary
        show_time_of_day_options: Whether to include emoji time-of-day buttons

    Returns:
        InlineKeyboardMarkup with snooze options

    Example:
        >>> markup = get_task_done_keyboard(456, ru)
        # Shows Done! button plus snooze intervals and time slots
    """
    builder = InlineKeyboardBuilder()

    # Row 1: Primary action (mark as done)
    done_callback = f"done_task_{reminder_id}"
    if cycle_due_ts is not None:
        done_callback = f"{done_callback}_{int(cycle_due_ts)}"
        if snooze_origin:
            done_callback += "_snz"
    builder.row(
        InlineKeyboardButton(
            text=l10n["btn_done"],
            callback_data=done_callback,
        )
    )

    # Row 2: "Not today" (habits) or "Not done" (plain tasks) — directly
    # under Done, before snooze options. Mutually exclusive: habits/fluid
    # habits get "Not today" (skips today, streak resets), plain tasks get
    # "Not done" instead — a task that lost relevance while nagging you
    # shouldn't have to sit through Done vs. keep-snoozing forever.
    # A one-off task is soft-deleted with Undo (same as del_task_ from the
    # task list). A-08: a recurring plain task used to route to
    # done_skip_next_ (reusing the post-Done follow-up keyboard's "Skip
    # next") — but by the time this fresh notification's button is
    # tapped, the scheduler has ALREADY advanced execution_time to the
    # correct next occurrence, so done_skip_next_'s "skip the upcoming
    # one" silently dropped that already-correct next occurrence instead
    # of dismissing the cycle that just fired. not_relevant_ (see
    # reminders_completion.callback_not_relevant) only closes the current
    # nag chain and leaves the already-correct schedule untouched.
    if show_not_today:
        not_today_callback = f"not_today_{reminder_id}"
        if cycle_due_ts is not None:
            not_today_callback = f"{not_today_callback}_{int(cycle_due_ts)}"
        builder.row(
            InlineKeyboardButton(
                text=l10n["btn_not_today"],
                callback_data=not_today_callback,
            )
        )
    elif show_not_done:
        not_done_callback = f"not_relevant_{reminder_id}" if is_recurring else f"del_task_{reminder_id}"
        if is_recurring and cycle_due_ts is not None:
            not_done_callback = f"{not_done_callback}_{int(cycle_due_ts)}"
        builder.row(
            InlineKeyboardButton(
                text=l10n["btn_not_done"],
                callback_data=not_done_callback,
            )
        )

    snooze = f"snooze_act_{reminder_id}"
    cycle = f"_{cycle_due_ts}" if is_recurring and cycle_due_ts is not None else ""
    # Row 3: Short intervals (15m, 30m, 1h, 2h)
    builder.row(
        InlineKeyboardButton(text=l10n["snooze_15m"], callback_data=f"{snooze}_15m{cycle}"),
        InlineKeyboardButton(text=l10n["snooze_30m"], callback_data=f"{snooze}_30m{cycle}"),
        InlineKeyboardButton(text=l10n["snooze_1h"], callback_data=f"{snooze}_1h{cycle}"),
        InlineKeyboardButton(text=l10n["snooze_2h"], callback_data=f"{snooze}_2h{cycle}"),
    )

    # Row 3: Time of day (emoji-only style) - optional
    if show_time_of_day_options:
        builder.row(
            InlineKeyboardButton(text="🌅", callback_data=f"{snooze}_morning{cycle}"),
            InlineKeyboardButton(text="🏙️", callback_data=f"{snooze}_day{cycle}"),
            InlineKeyboardButton(text="🌇", callback_data=f"{snooze}_evening{cycle}"),
            InlineKeyboardButton(text="🌃", callback_data=f"{snooze}_night{cycle}"),
        )

    # Row 4: Long intervals and custom
    builder.row(
        InlineKeyboardButton(text=l10n["snooze_1d"], callback_data=f"{snooze}_1d{cycle}"),
        InlineKeyboardButton(text=l10n["snooze_custom"], callback_data=f"{snooze}_custom{cycle}"),
    )

    if show_focus:
        builder.row(
            InlineKeyboardButton(
                text=l10n.get("btn_focus_25m", "🎯 Focus 25m"),
                callback_data=f"focus_start_{reminder_id}_25",
            )
        )

    return builder.as_markup()


def get_snooze_keyboard(
    reminder_id: int,
    l10n: dict[str, Any],
) -> InlineKeyboardMarkup:
    """
    Compact snooze-only keyboard (2-column layout with text labels instead of
    emojis), swapped in for the task-settings edit keyboard via "⏰ Snooze".

    Args:
        reminder_id: Primary key of the reminder
        l10n: Localization dictionary

    Returns:
        InlineKeyboardMarkup with snooze options in compact layout
    """
    builder = InlineKeyboardBuilder()

    builder.row(
        InlineKeyboardButton(text=l10n["snooze_15m"], callback_data=f"snooze_act_{reminder_id}_15m"),
        InlineKeyboardButton(text=l10n["snooze_30m"], callback_data=f"snooze_act_{reminder_id}_30m"),
    )
    builder.row(
        InlineKeyboardButton(text=l10n["snooze_1h"], callback_data=f"snooze_act_{reminder_id}_1h"),
        InlineKeyboardButton(text=l10n["snooze_2h"], callback_data=f"snooze_act_{reminder_id}_2h"),
    )
    builder.row(
        InlineKeyboardButton(text=l10n["snooze_morning"], callback_data=f"snooze_act_{reminder_id}_morning"),
        InlineKeyboardButton(text=l10n["snooze_day"], callback_data=f"snooze_act_{reminder_id}_day"),
    )
    builder.row(
        InlineKeyboardButton(text=l10n["snooze_evening"], callback_data=f"snooze_act_{reminder_id}_evening"),
        InlineKeyboardButton(text=l10n["snooze_night"], callback_data=f"snooze_act_{reminder_id}_night"),
    )
    builder.row(
        InlineKeyboardButton(text=l10n["snooze_1d"], callback_data=f"snooze_act_{reminder_id}_1d"),
        InlineKeyboardButton(text=l10n["snooze_custom"], callback_data=f"snooze_act_{reminder_id}_custom"),
    )

    return builder.as_markup()


def get_done_followup_keyboard(
    reminder_id: int,
    l10n: dict[str, Any],
    *,
    is_recurring: bool = False,
    cycle_due_ts: Optional[int] = None,
    historical: bool = False,
) -> InlineKeyboardMarkup:
    """Keyboard shown after marking a task as done.

    cycle_due_ts (3.4): the habit cycle Done credited, embedded in Undo's
    callback_data the same way get_task_done_keyboard already embeds it for
    Done/Not-today — without it, Undo fell back to reminder.habit_active_due_at,
    which can have moved on to the NEXT cycle by the time Undo is tapped
    (e.g. Done was tapped on an old/snoozed notification), reverting the
    wrong cycle's streak and event.
    """
    builder = InlineKeyboardBuilder()
    undo_callback = f"done_undo_{reminder_id}"
    if cycle_due_ts is not None:
        undo_callback = f"{undo_callback}_{int(cycle_due_ts)}"
    undo = InlineKeyboardButton(text=l10n.get("btn_done_undo", "↩ Undo"), callback_data=undo_callback)
    if historical:
        builder.row(undo)
    else:
        builder.row(
            InlineKeyboardButton(text=l10n.get("btn_done_add_note", "📝 Add note"), callback_data=f"done_note_{reminder_id}"),
            undo,
        )
    if is_recurring and not historical:
        builder.row(
            InlineKeyboardButton(
                text=l10n.get("btn_done_skip_next", "⏭ Skip next"),
                callback_data=f"done_skip_next_{reminder_id}",
            )
        )
    builder.row(InlineKeyboardButton(text=l10n["btn_close"], callback_data="done_close"))
    return builder.as_markup()


def get_parse_confirmation_keyboard(l10n: dict[str, Any], *, draft_id: str) -> InlineKeyboardMarkup:
    """Keyboard for low-confidence parser confirmations.

    Buttons are bound to ``draft_id``: ``pc:<draft>:y|t|x`` (yes / pick time / cancel)."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_parse_confirm_yes", "✅ Yes"), callback_data=f"pc:{draft_id}:y"),
        InlineKeyboardButton(text=l10n.get("btn_parse_confirm_time", "🕒 Pick time"), callback_data=f"pc:{draft_id}:t"),
    )
    builder.row(InlineKeyboardButton(text=l10n.get("btn_parse_confirm_cancel", "❌ Cancel"), callback_data=f"pc:{draft_id}:x"))
    return builder.as_markup()


def get_missed_recovery_keyboard(l10n: dict[str, Any], token: Optional[str] = None) -> InlineKeyboardMarkup:
    """Keyboard for missed-task recovery digest. *token* names the snapshot of
    the tasks listed in the digest, so the bulk buttons act on exactly those."""
    suffix = f":{token}" if token else ""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_recovery_done_all", "✅ Done all"), callback_data=f"recovery_done_all{suffix}"),
        InlineKeyboardButton(text=l10n.get("btn_recovery_snooze_all", "⏰ +1h all"), callback_data=f"recovery_snooze_all{suffix}"),
    )
    builder.row(InlineKeyboardButton(text=l10n["btn_close"], callback_data="close_tasks"))
    return builder.as_markup()


def get_evening_wrapup_keyboard(tasks: list[Any], l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """Keyboard for evening task check-in rows."""
    builder = InlineKeyboardBuilder()
    for task in tasks:
        task_id = task.id if hasattr(task, "id") else task.get("id")
        text = task.reminder_text if hasattr(task, "reminder_text") else str(task.get("reminder_text", "Task"))
        preview = (text[:24] + "…") if len(text) > 24 else text
        builder.row(
            InlineKeyboardButton(
                text=preview,
                callback_data=f"wrap_task_{task_id}",
            ),
            InlineKeyboardButton(
                text=l10n.get("btn_done_short", "Done"),
                callback_data=f"wrap_done_{task_id}",
            ),
            InlineKeyboardButton(
                text=l10n.get("btn_not_done_short", "Not done"),
                callback_data=f"wrap_not_done_{task_id}",
            ),
        )
    return builder.as_markup()


# =============================================================================
# TASK LIST KEYBOARDS
# =============================================================================


def get_filter_menu_keyboard(l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """Step 8 (2026-09-26 audit remediation): the quick-filter entry
    points, moved off the task list itself (where they used to disappear
    once the list grew past one page — see get_tasks_list_keyboard's
    now-permanent single "Filter" button) and into their own screen."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_filter_today", "📅 Today"), callback_data="tasks_filter_today"),
        InlineKeyboardButton(text=l10n.get("btn_filter_week", "🗓 This week"), callback_data="tasks_filter_week"),
    )
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_filter_overdue", "⏰ Overdue"), callback_data="tasks_filter_overdue"),
        InlineKeyboardButton(text=l10n.get("btn_filter_recurring", "🔁 Recurring"), callback_data="tasks_filter_recurring"),
    )
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_filter_tags", "🏷 Tags"), callback_data="tasks_tags_menu"),
    )
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_filter_back", "🔙 All tasks"), callback_data="tasks_page_0"),
    )
    return builder.as_markup()


# fix(1.3): Telegram rejects an ENTIRE keyboard if any one button's
# callback_data exceeds 64 bytes — a single over-long tag would silently
# break the whole tags menu, not just its own button. bot/utils/tags.py
# caps new tags at 24 chars going forward, but tags written before that
# cap existed can still be longer, so this stays defensive independently.
_MAX_CALLBACK_DATA_BYTES = 64


def get_completed_tasks_keyboard(l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """
    Simple close keyboard for the completed tasks view.

    Args:
        l10n: Localization dictionary

    Returns:
        InlineKeyboardMarkup with Close button

    Example:
        >>> markup = get_completed_tasks_keyboard(ru)
        # Shows single Close button
    """
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text=l10n["btn_close"], callback_data="close_tasks"),
    )
    return builder.as_markup()


def get_fluid_pick_time_keyboard(reminder_id: int, l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """Keyboard for selecting today's reminder time for fluid habit."""
    builder = InlineKeyboardBuilder()
    for label in ("09:00", "12:00", "15:00", "18:00", "21:00"):
        callback_time = label.replace(":", "")
        builder.row(
            InlineKeyboardButton(
                text=label,
                callback_data=f"fluid_pick_{reminder_id}_{callback_time}",
            )
        )
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("fluid_time_custom", "⌨️ Custom time"),
            callback_data=f"fluid_pick_custom_{reminder_id}",
        )
    )
    return builder.as_markup()


def get_fluid_completion_keyboard(tasks: list[Any], l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """Keyboard asking completion for fluid habits in evening."""
    builder = InlineKeyboardBuilder()
    for task in tasks:
        task_id = task.id if hasattr(task, "id") else task.get("id")
        text = task.reminder_text if hasattr(task, "reminder_text") else str(task.get("reminder_text", "Habit"))
        preview = (text[:24] + "…") if len(text) > 24 else text
        builder.row(
            InlineKeyboardButton(
                text=l10n.get("fluid_done_btn_prefix", "✅ Done: ") + preview,
                callback_data=f"fluid_done_{task_id}",
            )
        )
    return builder.as_markup()


# =============================================================================
# SETTINGS KEYBOARD
# =============================================================================

def get_settings_keyboard(
    l10n: dict[str, Any],
    show_utc_offset: bool = False,
) -> InlineKeyboardMarkup:
    """
    Top-level keyboard for the Settings screen (step 9, 2026-09-26 audit
    remediation): three groups instead of a flat list of ~10 buttons —
    "Уведомления" (get_notifications_group_keyboard), "Язык и время"
    (get_locale_time_group_keyboard, UTC-offset toggle included), "Данные
    и интеграции" (get_data_group_keyboard, export/calendar feed/Mini App/
    clear-all). show_utc_offset is accepted for backward-compatible call
    sites but no longer used here directly — it only matters once inside
    the locale/time group.

    Args:
        l10n: Localization dictionary
        show_utc_offset: unused here, kept for call-site compatibility

    Returns:
        InlineKeyboardMarkup with the three settings-group buttons
    """
    builder = InlineKeyboardBuilder()

    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_settings_group_notifications", "🔔 Notifications"),
            callback_data="settings_group_notifications",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_settings_group_locale_time", "🌍 Language & time"),
            callback_data="settings_group_locale_time",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_settings_group_data", "🗂 Data & integrations"),
            callback_data="settings_group_data",
        )
    )

    # 5.1: voluntary Telegram Stars tip jar — not gating anything, and not
    # really a "setting", so it stays at the top level rather than moving
    # into one of the three groups above.
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_donate", "☕ Support Porabot"),
            callback_data="donate_open",
        )
    )

    return builder.as_markup()


def get_notifications_group_keyboard(l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """"Уведомления" settings group (step 9) — briefs/quiet hours/habit
    reports/missed-task digest, every one of them still opened through
    its own pre-existing, unchanged callback_data."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_briefs_setup", "📋 Briefs setup"),
            callback_data="settings_briefs_setup"
        )
    )
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_quiet_hours_setup", "😴 Quiet hours"),
            callback_data="settings_quiet_setup",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_habit_reports_setup", "📊 Habit reports"),
            callback_data="settings_habit_reports_setup",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_missed_recovery_setup", "📎 Missed tasks"),
            callback_data="settings_missed_recovery_setup",
        )
    )
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_back_settings", "🔙 Back"), callback_data="settings_back")
    )
    return builder.as_markup()


def get_locale_time_group_keyboard(l10n: dict[str, Any], show_utc_offset: bool = False) -> InlineKeyboardMarkup:
    """"Язык и время" settings group (step 9) — timezone, language, and
    (moved in from the old flat top-level list per the audit remediation
    plan) the UTC-offset display toggle."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=l10n["btn_change_tz"],
            callback_data="settings_change_tz"
        ),
        InlineKeyboardButton(
            text=l10n["btn_change_lang"],
            callback_data="settings_change_lang"
        ),
    )
    utc_btn_text = l10n["btn_toggle_utc_on"] if show_utc_offset else l10n["btn_toggle_utc_off"]
    builder.row(
        InlineKeyboardButton(
            text=utc_btn_text,
            callback_data="settings_toggle_utc"
        )
    )
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_back_settings", "🔙 Back"), callback_data="settings_back")
    )
    return builder.as_markup()


def get_data_group_keyboard(l10n: dict[str, Any], user_id: Optional[int] = None) -> InlineKeyboardMarkup:
    """"Данные и интеграции" settings group (step 9) — export, the
    read-only calendar feed, the Mini App entry point, and (moved in from
    the old flat top-level list) "Clear all"."""
    builder = InlineKeyboardBuilder()

    # 3.3: export before delete — psychologically easier to clear an
    # account when you can grab your data first.
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_export_data", "📤 Export data"),
            callback_data="settings_export_data",
        )
    )

    # 4.4: read-only .ics calendar feed link. A-17: shown only once the
    # web server that actually serves it is both enabled and reachable
    # from a real address — otherwise this button generates a feed token
    # and shows the user a URL under http://localhost:{WEB_SERVER_PORT}
    # that is not reachable from anywhere outside this host, same "don't
    # ship a button that can never work" reasoning as MINI_APP_URL below.
    # MINI_APP_OWNER_ONLY (default): only the owner gets the web side.
    if config.WEB_SERVER_ENABLED and config.PUBLIC_BASE_URL and web_open_to(user_id):
        builder.row(
            InlineKeyboardButton(
                text=l10n.get("btn_ics_feed", "📅 Calendar feed"),
                callback_data="settings_ics_feed",
            )
        )

    # 4.6: Mini App entry point — only shown once a real MINI_APP_URL is
    # configured (see bot/config.py). web_app buttons require an https://
    # URL Telegram's client can actually load; there is no meaningful
    # fallback for an unset one, so the button is simply absent instead of
    # shipping a button that can never work.
    if url := mini_app_url(user_id):
        builder.row(
            InlineKeyboardButton(
                text=l10n.get("btn_open_mini_app", "📊 Open progress view"),
                web_app=WebAppInfo(url=url),
            )
        )

    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_clear_all", "🗑 Clear all"),
            callback_data="settings_clear_all",
        )
    )

    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_back_settings", "🔙 Back"), callback_data="settings_back")
    )
    return builder.as_markup()


def get_ics_feed_keyboard(l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """4.4: keyboard for the calendar-feed screen — regenerate (revoke the
    old URL) or go back to Settings."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_ics_regenerate", "🔄 Generate new link"),
            callback_data="settings_ics_feed_regenerate",
        )
    )
    builder.row(InlineKeyboardButton(text=l10n.get("btn_back_settings"), callback_data="settings_back"))
    return builder.as_markup()


# 5.1: preset Telegram Stars donation amounts — a tip jar, not a paywall
# (see bot/handlers/donate.py's module docstring). Lives here rather than
# in the handler module so get_donate_keyboard has no reason to import
# handlers (this module is imported BY handlers, never the other way).
DONATION_PRESETS = [25, 50, 100, 200]


def get_donate_keyboard(l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """Amount-picker for the 5.1 Telegram Stars donation flow."""
    builder = InlineKeyboardBuilder()
    buttons = [
        InlineKeyboardButton(text=f"⭐ {amount}", callback_data=f"donate_amount_{amount}")
        for amount in DONATION_PRESETS
    ]
    builder.row(*buttons[:2])
    if len(buttons) > 2:
        builder.row(*buttons[2:])
    builder.row(InlineKeyboardButton(text=l10n.get("btn_back_settings"), callback_data="settings_back"))
    return builder.as_markup()


def get_clear_all_confirm_keyboard(l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """Confirmation keyboard for full account reset."""
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_clear_all_confirm", "✅ Yes, clear all"),
            callback_data="settings_clear_all_confirm",
        ),
        InlineKeyboardButton(
            text=l10n.get("btn_clear_all_cancel", "↩ Cancel"),
            callback_data="settings_back",
        ),
    )
    return builder.as_markup()


# =============================================================================
# LANGUAGE SELECTION KEYBOARD
# =============================================================================

def get_language_selection_keyboard(l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """
    Keyboard for selecting bot language.

    Args:
        l10n: Localization dictionary
    Keyboard for selecting interface language.
    """
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text=l10n["lang_ru"], callback_data="set_lang_ru"),
        InlineKeyboardButton(text=l10n["lang_en"], callback_data="set_lang_en"),
    )
    builder.row(
        InlineKeyboardButton(text=l10n["lang_es"], callback_data="set_lang_es"),
        InlineKeyboardButton(text=l10n["lang_pt"], callback_data="set_lang_pt"),
    )
    return builder.as_markup()

# =============================================================================
# BRIEFS SETUP KEYBOARDS
# =============================================================================

def get_briefs_setup_keyboard(l10n: dict[str, Any], enabled: bool, morning_str: str, evening_str: str) -> InlineKeyboardMarkup:
    """Keyboard for Custom Daily Briefs."""
    builder = InlineKeyboardBuilder()

    toggle_text = l10n.get("btn_briefs_on") if enabled else l10n.get("btn_briefs_off")
    builder.row(InlineKeyboardButton(text=toggle_text, callback_data="briefs_toggle"))

    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_morning_brief").format(time=morning_str), callback_data="briefs_edit_morning"),
        InlineKeyboardButton(text=l10n.get("btn_evening_brief").format(time=evening_str), callback_data="briefs_edit_evening")
    )

    builder.row(InlineKeyboardButton(text=l10n.get("btn_back_settings"), callback_data="settings_back"))
    return builder.as_markup()


def get_habit_reports_setup_keyboard(
    l10n: dict[str, Any],
    enabled: bool,
    weekday: int,
    time_str: str,
) -> InlineKeyboardMarkup:
    """Keyboard for weekly/monthly habit reports setup."""
    builder = InlineKeyboardBuilder()

    toggle_text = l10n.get("btn_habit_reports_on") if enabled else l10n.get("btn_habit_reports_off")
    builder.row(InlineKeyboardButton(text=toggle_text, callback_data="habit_reports_toggle"))

    weekday_names = l10n.get("weekday_names") or ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    day_label = weekday_names[weekday] if 0 <= weekday < len(weekday_names) else str(weekday)
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_habit_report_day", "📅 Day: {day}").format(day=day_label),
            callback_data="habit_report_edit_day",
        ),
        InlineKeyboardButton(
            text=l10n.get("btn_habit_report_time", "🕒 Time: {time}").format(time=time_str),
            callback_data="habit_report_edit_time",
        ),
    )

    builder.row(InlineKeyboardButton(text=l10n.get("btn_back_settings"), callback_data="settings_back"))
    return builder.as_markup()


def get_habit_report_day_keyboard(l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """Keyboard for picking the habit report weekday (0=Mon .. 6=Sun)."""
    builder = InlineKeyboardBuilder()
    weekday_names = l10n.get("weekday_names") or ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    for i, name in enumerate(weekday_names):
        builder.row(InlineKeyboardButton(text=name, callback_data=f"habit_report_day_{i}"))
    return builder.as_markup()


def get_missed_recovery_setup_keyboard(
    l10n: dict[str, Any],
    enabled: bool,
    time_str: str,
) -> InlineKeyboardMarkup:
    """Keyboard for missed-task recovery digest setup."""
    builder = InlineKeyboardBuilder()

    toggle_text = l10n.get("btn_missed_recovery_on") if enabled else l10n.get("btn_missed_recovery_off")
    builder.row(InlineKeyboardButton(text=toggle_text, callback_data="missed_recovery_toggle"))

    builder.row(
        InlineKeyboardButton(
            text=l10n.get("btn_missed_recovery_time", "🕒 Time: {time}").format(time=time_str),
            callback_data="missed_recovery_edit_time",
        )
    )

    builder.row(InlineKeyboardButton(text=l10n.get("btn_back_settings"), callback_data="settings_back"))
    return builder.as_markup()


def get_quiet_hours_setup_keyboard(
    l10n: dict[str, Any],
    *,
    enabled: bool,
    start_time: str,
    end_time: str,
    weekend_enabled: bool = False,
    weekend_start_time: str = "23:00",
    weekend_end_time: str = "10:00",
    habits_exempt: bool = False,
) -> InlineKeyboardMarkup:
    """Keyboard for Quiet Hours setup.

    3.5: adds a separate weekend window (Sat/Sun) and a "habits can wake,
    regular tasks can't" flag on top of the original single all-week window.
    """
    builder = InlineKeyboardBuilder()
    toggle_text = l10n.get("btn_quiet_on") if enabled else l10n.get("btn_quiet_off")
    builder.row(InlineKeyboardButton(text=toggle_text, callback_data="quiet_toggle"))
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_quiet_start").format(time=start_time), callback_data="quiet_edit_start"),
        InlineKeyboardButton(text=l10n.get("btn_quiet_end").format(time=end_time), callback_data="quiet_edit_end"),
    )

    weekend_toggle_text = (
        l10n.get("btn_quiet_weekend_on", "🏖 Weekend window: ON")
        if weekend_enabled
        else l10n.get("btn_quiet_weekend_off", "🏖 Weekend window: OFF")
    )
    builder.row(InlineKeyboardButton(text=weekend_toggle_text, callback_data="quiet_weekend_toggle"))
    if weekend_enabled:
        builder.row(
            InlineKeyboardButton(
                text=l10n.get("btn_quiet_weekend_start", "🌙 Weekend start: {time}").format(time=weekend_start_time),
                callback_data="quiet_edit_weekend_start",
            ),
            InlineKeyboardButton(
                text=l10n.get("btn_quiet_weekend_end", "🌅 Weekend end: {time}").format(time=weekend_end_time),
                callback_data="quiet_edit_weekend_end",
            ),
        )

    habits_exempt_text = (
        l10n.get("btn_quiet_habits_exempt_on", "🔔 Habits can wake me: ON")
        if habits_exempt
        else l10n.get("btn_quiet_habits_exempt_off", "🔕 Habits can wake me: OFF")
    )
    builder.row(InlineKeyboardButton(text=habits_exempt_text, callback_data="quiet_habits_exempt_toggle"))

    # Step 5 (2026-09-26 audit remediation): README used to promise quiet
    # hours "suppress all notifications" — briefs/reports never actually
    # did. A non-interactive note (reuses the existing "noop" callback,
    # same as the task-list page indicator) instead of adding a whole
    # separate text screen just for this one line.
    builder.row(
        InlineKeyboardButton(
            text=l10n.get("quiet_hours_briefs_note", "ℹ️ Summaries still arrive on time, just silently"),
            callback_data="noop",
        )
    )

    builder.row(InlineKeyboardButton(text=l10n.get("btn_back_settings"), callback_data="settings_back"))
    return builder.as_markup()


# =============================================================================
# HABIT TIMEZONE MIGRATION KEYBOARDS
# =============================================================================

def get_tz_migration_choice_keyboard(l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """Shown right after a timezone change when the user has migratable
    habits: migrate all of them, pick individually, or leave every one as
    it is (same UTC instant, drifting local time)."""
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text=l10n.get("btn_tz_migrate_all", "✅ Migrate all"), callback_data="tzmig_all"))
    builder.row(InlineKeyboardButton(text=l10n.get("btn_tz_migrate_pick", "📝 Choose habits"), callback_data="tzmig_pick"))
    builder.row(InlineKeyboardButton(text=l10n.get("btn_tz_migrate_none", "🚫 Leave as is"), callback_data="tzmig_none"))
    return builder.as_markup()


# Telegram limits keyboards to a modest number of rows before they become
# unwieldy/get rejected — matches the same defensive cap used for the tags
# menu (_MAX_TAG_BUTTONS in get_tags_menu_keyboard).
_TZMIG_MAX_HABITS = 40


def get_tz_migration_pick_keyboard(
    items: list[Any],
    selected_ids: set[int],
    l10n: dict[str, Any],
) -> InlineKeyboardMarkup:
    """One toggle row per habit (✅/⬜ + name + its current local time),
    modeled on the weekday-picker checklist (get_repeat_weekday_keyboard)."""
    builder = InlineKeyboardBuilder()
    for item in items[:_TZMIG_MAX_HABITS]:
        mark = "✅" if item.reminder_id in selected_ids else "⬜"
        preview = (item.text[:20] + "…") if len(item.text) > 20 else item.text
        builder.row(
            InlineKeyboardButton(
                text=f"{mark} {preview} · {item.old_local_hhmm}",
                callback_data=f"tzmig_toggle_{item.reminder_id}",
            )
        )
    builder.row(
        InlineKeyboardButton(text=l10n.get("btn_tz_migrate_apply", "✅ Apply"), callback_data="tzmig_apply"),
        InlineKeyboardButton(text=l10n.get("btn_tz_migrate_back", "🔙 Back"), callback_data="tzmig_back"),
    )
    return builder.as_markup()


def callback_button(text: str, data: str) -> InlineKeyboardButton:
    """An explicitly typed inline action shared by the experience screens."""
    return InlineKeyboardButton(text=text,callback_data=data)
