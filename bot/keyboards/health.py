"""Inline keyboards of the owner's health diary. Callback data: hd:<action>[:args]."""

from datetime import date, timedelta
from typing import Any, Optional, Sequence

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from bot.database.models import HealthEntry, HealthProduct, HealthProgramPart, HealthWorkout, HealthWorkoutItem
from bot.services.health_parser import KINDS

PAGE_SIZE = 8


def _b(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _home(l10n: dict[str, Any]) -> list[InlineKeyboardButton]:
    return [_b(l10n["health_btn_home"], "hd:home")]


def gym_screen_button(url: str, l10n: dict[str, Any]) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=l10n["health_btn_gym_screen"], web_app=WebAppInfo(url=url))


def home_keyboard(
    l10n: dict[str, Any], *, writing: bool, morning_done: bool = False, gym_url: str = ""
) -> InlineKeyboardMarkup:
    """*gym_url*: the gym screen of the Mini App, shown next to the gym in the chat."""
    gym, reminders, undo = (
        _b(l10n["health_btn_gym"], "hd:gym"), _b(l10n["health_btn_reminders"], "hd:habits"),
        _b(l10n["health_btn_undo_last"], "hd:undolast"),
    )
    rows = [
        [_b(l10n["health_btn_water"], "hd:water"), _b(l10n["health_btn_food"], "hd:food")],
        [_b(l10n["health_btn_bed"], "hd:bed"), _b(l10n["health_btn_up"], "hd:up")],
        [_b(l10n["health_btn_morning_undo"], "hd:morning:undo") if morning_done
         else _b(l10n["health_btn_morning"], "hd:morning:done")],
        [_b(l10n["health_btn_day"], "hd:day"), _b(l10n["health_btn_week"], "hd:week")],
        *([[gym, gym_screen_button(gym_url, l10n)], [reminders, undo]] if gym_url else [[gym, reminders], [undo]]),
        [_b(l10n["health_btn_close"], "hd:close") if writing else _b(l10n["health_btn_write"], "hd:write")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _shift_rows(entry: HealthEntry, l10n: dict[str, Any]) -> list[list[InlineKeyboardButton]]:
    """One-tap "it was N minutes earlier" for the mark just made."""
    field = "e" if entry.ended_at is not None else "s"
    return [[
        _b(l10n["health_minutes_back"].format(minutes=m), f"hd:sh:{entry.id}:{field}:{m}") for m in (15, 30, 60)
    ]]


def _sleep_time_row(entry: HealthEntry, l10n: dict[str, Any]) -> list[InlineKeyboardButton]:
    return [
        _b(l10n["health_btn_bed_time"], f"hd:tm:{entry.id}:s"), _b(l10n["health_btn_up_time"], f"hd:tm:{entry.id}:e"),
    ]


def saved_keyboard(entry: HealthEntry, l10n: dict[str, Any], *, status: str = "new") -> InlineKeyboardMarkup:
    """Under the reply to a fresh record: the one or two likely next taps."""
    rows: list[list[InlineKeyboardButton]] = []
    if entry.kind == "food":
        rows.append([_b(l10n[f"health_portion_{p}"], f"hd:por:{entry.id}:{p}") for p in "sml"])
    if entry.kind == "sleep":
        if status == "already_open":
            rows.append([_b(l10n["health_btn_bed_now"], "hd:bednow")])
        rows += _shift_rows(entry, l10n)
        rows.append(_sleep_time_row(entry, l10n))
    if entry.kind == "food" and status == "new":
        # Food is often dictated: confirm, fix or drop what was understood.
        rows.append([
            _b(l10n["health_btn_right"], f"hd:ok:{entry.id}"),
            _b(l10n["health_btn_fix"], f"hd:e:{entry.id}"),
            _b(l10n["health_btn_cancel"], f"hd:undo:{entry.id}"),
        ])
        return InlineKeyboardMarkup(inline_keyboard=rows + [_home(l10n)])
    last = [_b(l10n["health_btn_edit"], f"hd:e:{entry.id}")]
    if status in ("new", "closed"):
        last.insert(0, _b(l10n["health_btn_undo"], f"hd:undo:{entry.id}"))
    rows += [last, _home(l10n)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kind_keyboard(entry: HealthEntry, l10n: dict[str, Any], *, task_first: bool = False) -> InlineKeyboardMarkup:
    kinds = [_b(l10n[f"health_kind_{k}"], f"hd:k:{entry.id}:{k}") for k in KINDS]
    rows = [kinds[i:i + 2] for i in range(0, len(kinds), 2)]
    rows.insert(0 if task_first else len(rows), [_b(l10n["health_btn_reminder"], f"hd:rem:{entry.id}")])
    rows += [[_b(l10n["health_btn_delete"], f"hd:del:{entry.id}")], _home(l10n)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def entry_keyboard(entry: HealthEntry, l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if entry.kind == "food":
        rows.append([_b(l10n[f"health_portion_{p}"], f"hd:por:{entry.id}:{p}") for p in "sml"])
    if entry.kind == "sleep":
        rows.append(_sleep_time_row(entry, l10n))
    else:
        rows.append([_b(l10n["health_btn_time"], f"hd:tm:{entry.id}:s")])
    rows[-1].append(_b(l10n["health_btn_text"], f"hd:tx:{entry.id}"))
    if entry.raw_text:  # a button tap has no text to re-read as another type
        rows.append([_b(l10n["health_btn_kind"], f"hd:ty:{entry.id}")])
    rows.append([_b(l10n["health_btn_delete"], f"hd:del:{entry.id}")])
    rows.append([_b(l10n["health_btn_records"], f"hd:list:{entry.local_date}:0")])
    rows.append(_home(l10n))
    return InlineKeyboardMarkup(inline_keyboard=rows)


def delete_keyboard(entry: HealthEntry, l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_b(l10n["health_btn_delete_yes"], f"hd:delok:{entry.id}")], [_b(l10n["btn_cancel"], f"hd:e:{entry.id}")],
    ])


def several_keyboard(labelled: Sequence[tuple[HealthEntry, str]], l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    rows = [
        [_b(label, f"hd:{'ty' if entry.kind == 'unsorted' else 'e'}:{entry.id}")] for entry, label in labelled[:20]
    ]
    return InlineKeyboardMarkup(inline_keyboard=[*rows, _home(l10n)])


def period_keyboard(action: str, day: date, today: date, l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """‹ › through days (action "day") or weeks (action "week")."""
    step = timedelta(days=1 if action == "day" else 7)
    arrows = [_b("‹", f"hd:{action}:{(day - step).isoformat()}")]
    if day < today:
        arrows.append(_b("›", f"hd:{action}:{min(day + step, today).isoformat()}"))
    rows = [arrows]
    if action == "day":
        rows.append([_b(l10n["health_btn_records"], f"hd:list:{day.isoformat()}:0")])
    else:
        rows.append([_b(l10n["health_btn_summary"], f"hd:sum:{day.isoformat()}")])
    return InlineKeyboardMarkup(inline_keyboard=[*rows, _home(l10n)])


def summary_keyboard(day: date, l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_b(l10n["health_btn_week"], f"hd:week:{day.isoformat()}")], _home(l10n),
    ])


def records_keyboard(
    labelled: Sequence[tuple[HealthEntry, str]], day: date, page: int, l10n: dict[str, Any]
) -> InlineKeyboardMarkup:
    pages = max(1, -(-len(labelled) // PAGE_SIZE))
    page = min(max(page, 0), pages - 1)
    rows = [[_b(label, f"hd:e:{entry.id}")] for entry, label in labelled[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]]
    arrows = []
    if page:
        arrows.append(_b("‹", f"hd:list:{day.isoformat()}:{page - 1}"))
    if page < pages - 1:
        arrows.append(_b("›", f"hd:list:{day.isoformat()}:{page + 1}"))
    if arrows:
        rows.append(arrows)
    rows.append([_b(l10n["health_btn_day"], f"hd:day:{day.isoformat()}")])
    return InlineKeyboardMarkup(inline_keyboard=[*rows, _home(l10n)])


def habits_keyboard(l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    texts = habit_texts(l10n)
    rows = [[_b(texts[k], f"hd:habit:{k}") for k in pair] for pair in (("sleep", "water"), ("food", "workout"))]
    return InlineKeyboardMarkup(inline_keyboard=[*rows, _home(l10n)])


def habit_texts(l10n: dict[str, Any]) -> dict[str, str]:
    return {
        "sleep": l10n["health_habit_sleep"], "water": l10n["habit_preset_water"],
        "food": l10n["health_habit_food"], "workout": l10n["habit_preset_workout"],
    }


def home_only_keyboard(l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[_home(l10n)])


# --- training and meal plan ---------------------------------------------------

def gym_back_row(l10n: dict[str, Any]) -> list[InlineKeyboardButton]:
    return [_b(l10n["health_btn_gym_back"], "hd:g:go")]


def gym_menu_keyboard(
    parts: Sequence[HealthProgramPart], workout: Optional[HealthWorkout], l10n: dict[str, Any], *, can_add: bool,
    gym_url: str = "",
) -> InlineKeyboardMarkup:
    rows = [gym_back_row(l10n)] if workout else []
    if gym_url:
        rows.append([gym_screen_button(gym_url, l10n)])
    rows += [[_b(f"▶️ {p.title}", f"hd:g:start:{p.id}"), _b("✏️", f"hd:ed:{p.id}")] for p in parts]
    if can_add:
        rows.append([_b(l10n["health_btn_gym_add"], "hd:ed:new")])
    rows += [[_b(l10n["health_btn_exercises"], "hd:ex")], _home(l10n)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def gym_item_keyboard(item: HealthWorkoutItem, l10n: dict[str, Any], *, can_repeat: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if can_repeat:
        rows.append([_b(l10n["health_btn_gym_same"], f"hd:g:same:{item.id}")])
    if item.entry is None:
        rows.append([
            _b(l10n["health_btn_gym_later"], f"hd:g:later:{item.id}"),
            _b(l10n["health_btn_gym_skip"], f"hd:g:skip:{item.id}"),
        ])
    else:
        rows.append([
            _b(l10n["health_btn_gym_drop"], f"hd:g:drop:{item.id}"),
            _b(l10n["health_btn_gym_next"], f"hd:g:next:{item.id}"),
        ])
    rows.append([_b(l10n["health_btn_gym_list"], "hd:g:list"), *_home(l10n)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def gym_list_keyboard(workout: HealthWorkout, l10n: dict[str, Any]) -> InlineKeyboardMarkup:
    """Any exercise in any order: the machine may be taken."""
    rows = []
    for item in workout.items:
        icon = "✅ " if item.entry is not None else "⏭ " if item.skipped else ""
        rows.append([_b(f"{icon}{item.title}"[:60], f"hd:g:item:{item.id}")])
    rows += [[_b(l10n["health_btn_gym_finish"], "hd:g:fin")], _home(l10n)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def food_keyboard(
    products: Sequence[HealthProduct], entry: Optional[HealthEntry], l10n: dict[str, Any]
) -> InlineKeyboardMarkup:
    marked = {p.title for p in entry.products} if entry else set()
    buttons = [
        _b(("✅ " if p.title in marked else "") + p.title[:40], f"hd:f:{entry.id if entry else 0}:{p.id}")
        for p in products
    ]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    if entry:
        rows.append([_b(l10n["health_btn_edit"], f"hd:e:{entry.id}")])
    rows += [[_b(l10n["health_btn_food_list"], "hd:ed:food")], _home(l10n)]
    return InlineKeyboardMarkup(inline_keyboard=rows)
