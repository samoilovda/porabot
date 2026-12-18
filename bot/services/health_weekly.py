"""The owner's weekly health summary: a short "how did the week go" built
from what the diary already stores, sent on a schedule and on request.

Unlike the week screen (HealthDiaryService.week_text), which lists
everything, this keeps to a handful of lines: morning exercise, gym days and
how the working weights moved, sleep, water and food if they are recorded,
days with nothing recorded, and one plain closing line.
"""

import logging
from datetime import date, datetime, timedelta
from typing import Any, Optional, Sequence

import pytz
from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from sqlalchemy import or_, update

from bot.config import config
from bot.database.dao.health import HealthDAO
from bot.database.models import HealthEntry, User
from bot.lexicon import get_l10n, plural
from bot.services.health_diary import HealthDiaryService, format_day, format_duration
from bot.services.health_morning import MorningExercise
from bot.utils.pagination import limit_items, preview_line
from bot.utils.timezone import resolve_timezone

logger = logging.getLogger(__name__)

DAYS = 7
_PROGRESS_LINES = 12


def _top(entries: Sequence[HealthEntry]) -> Optional[tuple[str, float]]:
    """The best working set of one day: ("kg", heaviest weight) or, for an
    exercise done without weights, ("reps", most repetitions). An assisted
    machine has negative weights, so "heaviest" is also "least help"."""
    groups = [s for e in entries for s in e.sets]
    weights = [s.weight_kg for s in groups if s.weight_kg is not None]
    if weights:
        return "kg", max(weights)
    reps = [s.reps for s in groups if s.reps]
    return ("reps", max(reps)) if reps else None


def _value(top: tuple[str, float], l10n: dict[str, Any]) -> str:
    kind, value = top
    if kind == "reps":
        return f"×{value:g}"
    text = f"{abs(value):g} {l10n['health_unit_kg']}"
    return l10n["health_assist"].format(weight=text) if value < 0 else text


class WeeklySummary:
    def __init__(self, diary: HealthDiaryService) -> None:
        self.diary = diary
        self.dao = diary.dao
        self.user = diary.user

    async def text(self, l10n: dict[str, Any], last: Optional[date] = None) -> Optional[str]:
        """The summary of the 7 days ending on *last* (today by default);
        None when the diary holds nothing for them."""
        last = last or self.diary.today
        first = last - timedelta(days=DAYS - 1)
        entries = await self.dao.for_dates(self.user.id, first.isoformat(), last.isoformat())
        morning_days = await MorningExercise(self.diary).morning_days(first.isoformat(), last.isoformat())
        if not entries and not morning_days:
            return None

        def of(kind: str) -> list[HealthEntry]:
            return [e for e in entries if e.kind == kind]

        def days_of(items: Sequence[HealthEntry]) -> set[str]:
            return {e.local_date for e in items}

        lines = [l10n["health_sum_title"].format(first=first.strftime("%d.%m"), last=last.strftime("%d.%m")), ""]
        lines.append("🤸 " + l10n["health_sum_morning"].format(count=len(morning_days), total=DAYS))

        workouts = of("workout")
        gym_days = days_of(workouts)
        lines.append("🏋️ " + l10n["health_sum_gym"].format(
            count=plural(l10n, "health_plural_sessions", len(gym_days))
        ))
        progress, grew = await self._progress(workouts, first, l10n)
        lines += progress

        coverage = {"morning": len(morning_days), "gym": len(gym_days)}
        nights = [e for e in of("sleep") if e.duration_sec and not e.is_nap]
        if nights:
            count = len(days_of(nights))
            coverage["sleep"] = count
            lines.append("😴 " + l10n["health_week_sleep"].format(
                average=format_duration(sum(e.duration_sec for e in nights) // count, l10n),
                nights=plural(l10n, "health_plural_nights", count),
            ))
        if water := of("water"):
            water_days = days_of(water)
            coverage["water"] = len(water_days)
            average = sum(e.amount or 0 for e in water) / len(water_days)
            lines.append("💧 " + l10n["health_sum_water"].format(
                average=f"{average:.1f}", count=len(water_days), total=DAYS
            ))
        if food := of("food"):
            coverage["food"] = len(days_of(food))
            lines.append("🍽 " + l10n["health_sum_food"].format(
                records=plural(l10n, "health_plural_records", len(food)), count=coverage["food"], total=DAYS
            ))
        if weight := [e for e in of("weight") if e.weight_kg is not None]:
            start, end = weight[0].weight_kg, weight[-1].weight_kg
            value = f"{end:g}" if start == end else f"{start:g} → {end:g}"
            lines.append("⚖️ " + l10n["health_sum_weight"].format(value=value))

        recorded = days_of(entries) | morning_days
        empty = [first + timedelta(days=i) for i in range(DAYS)]
        empty = [d for d in empty if d.isoformat() not in recorded]
        if empty:
            lines.append("▫️ " + l10n["health_sum_gaps"].format(days=", ".join(format_day(d, l10n) for d in empty)))

        lines += ["", "→ " + self._bottom_line(coverage, grew, l10n)]
        return "\n".join(lines)

    async def _progress(
        self, workouts: Sequence[HealthEntry], first: date, l10n: dict[str, Any]
    ) -> tuple[list[str], int]:
        """"   Жим: 55 → 60 кг" per exercise of the week: its best set on the
        last day before the week, then on its last day in the week."""
        by_key: dict[str, list[HealthEntry]] = {}
        for e in workouts:
            if e.title_key:
                by_key.setdefault(e.title_key, []).append(e)
        rows, grew = [], 0
        for key, items in by_key.items():
            last_day = items[-1].local_date
            now = _top([e for e in items if e.local_date == last_day])
            if now is None:
                continue
            before = _top(await self.dao.last_exercise_day(self.user.id, key, before_date=first.isoformat()))
            name = preview_line(items[-1].title or key, 40)
            if before is None or before[0] != now[0]:
                rows.append((2, f"   {name}: {_value(now, l10n)} ({l10n['health_sum_new']})"))
            elif before[1] == now[1]:
                rows.append((1, f"   {name}: {_value(now, l10n)} (=)"))
            else:
                grew += now[1] > before[1]
                rows.append((0, f"   {name}: {_value(before, l10n)} → {_value(now, l10n)}"))
        rows.sort(key=lambda row: row[0])
        shown, hidden = limit_items([text for _, text in rows], _PROGRESS_LINES)
        if hidden:
            shown.append("   " + l10n["health_more"].format(count=hidden))
        return shown, grew

    @staticmethod
    def _bottom_line(coverage: dict[str, int], grew: int, l10n: dict[str, Any]) -> str:
        """One factual closing line: the steadiest and the thinnest part of
        the week, and how many working weights went up. No advice."""
        # On a tie, the area listed first wins (morning, gym, sleep, water, food).
        best = max(coverage.items(), key=lambda item: item[1])
        worst = min(coverage.items(), key=lambda item: item[1])

        def name(area: str) -> str:
            return l10n[f"health_sum_area_{area}"]

        if best[1] == worst[1]:
            line = l10n["health_sum_even"].format(count=best[1], total=DAYS)
        else:
            line = l10n["health_sum_bottom"].format(
                best=name(best[0]), best_count=best[1], worst=name(worst[0]), worst_count=worst[1], total=DAYS
            )
        if grew:
            line += "; " + l10n["health_sum_grew"].format(count=plural(l10n, "health_plural_exercises", grew))
        return line + "."


# ---------------------------------------------------------------------------
# The weekly send
# ---------------------------------------------------------------------------

def _slot() -> Optional[tuple[int, str]]:
    """(weekday Mon=0..Sun=6, "HH:MM") from config; None: switched off."""
    time = config.HEALTH_SUMMARY_TIME.strip()
    if not time or not config.ADMIN_ID:
        return None
    return config.HEALTH_SUMMARY_WEEKDAY % 7, time


def is_due(now_local: datetime, last_sent: Optional[str]) -> bool:
    """Past the slot on its weekday and not yet sent that day. "Past", not
    "equal": a restart over the exact minute must not lose the week."""
    slot = _slot()
    if slot is None:
        return False
    weekday, time = slot
    return (
        now_local.weekday() == weekday and now_local.strftime("%H:%M") >= time
        and last_sent != now_local.date().isoformat()
    )


async def send_weekly_summary(session, bot: Bot, user: User, now_utc: datetime) -> bool:
    """Builds and sends the summary for the week ending today. Returns False
    only for a failure worth retrying next minute."""
    diary = HealthDiaryService(HealthDAO(session), user, now_utc=now_utc)
    text = await WeeklySummary(diary).text(get_l10n(user.language))
    if text is None:
        return True  # an empty week: nothing to say
    try:
        await bot.send_message(chat_id=user.id, text=text, parse_mode=None)
    except TelegramForbiddenError:
        logger.warning("Owner has blocked the bot — skipping the health summary.")
    except Exception as e:
        logger.error("Failed to send the health summary: %s", e, exc_info=True)
        return False
    return True


async def process_health_summary(now_utc: Optional[datetime] = None) -> None:
    from bot.context import get_context
    if _slot() is None:
        return
    try:
        ctx = get_context()
    except RuntimeError:
        logger.error("Health summary: AppContext not set")
        return
    now_utc = now_utc or datetime.now(pytz.UTC)
    try:
        async with ctx.session_pool() as session:
            user = await session.get(User, config.ADMIN_ID)
            if user is None or user.bot_blocked_at is not None:
                return
            try:
                tz = resolve_timezone(user.timezone)
            except Exception:
                tz = pytz.UTC
            now_local = now_utc.astimezone(tz)
            if not is_due(now_local, user.last_health_summary_date):
                return
            today = now_local.date().isoformat()
            claim = await session.execute(
                update(User).where(
                    User.id == user.id,
                    or_(User.last_health_summary_date.is_(None), User.last_health_summary_date != today),
                ).values(last_health_summary_date=today)
            )
            await session.commit()
            if claim.rowcount != 1:
                return
            await session.refresh(user)
            if not await send_weekly_summary(session, ctx.bot, user, now_utc):
                await session.execute(
                    update(User).where(User.id == user.id, User.last_health_summary_date == today)
                    .values(last_health_summary_date=None)
                )
            await session.commit()
    except Exception as e:
        logger.error("Error in the health summary job: %s", e, exc_info=True)


def setup_health_summary(scheduler) -> None:
    """Minutely check, like the habit reports; memory jobstore (re-registered
    on every start, nothing to persist)."""
    scheduler.add_job(
        process_health_summary, "cron", minute="*", id="health_summary", replace_existing=True, jobstore="memory",
    )
