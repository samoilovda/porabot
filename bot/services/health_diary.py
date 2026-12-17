"""Health diary: turning parsed phrases and button taps into stored records,
and stored records into the day / week / exercise texts.

Times are stored as naive UTC plus the user's local calendar day, like the
rest of the project. Nothing here talks to Telegram, and nothing leaves the
machine. Callers own the transaction: commit before touching FSM state
(it is written through another SQLite session) and before replying.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional, Sequence

from bot.database.dao.health import HealthDAO
from bot.database.models import HealthEntry, HealthEntryProduct, HealthExerciseSet, User
from bot.lexicon import plural
from bot.services.health_parser import (
    ClockInput,
    HealthParser,
    ParsedEntry,
    RuleHealthParser,
    SetGroup,
    parse_sets,
    title_key,
)
from bot.services.health_products import mentioned_products, products_of
from bot.utils.pagination import limit_items, preview_line
from bot.utils.time_ext import _safe_tz, to_utc_aware, to_utc_naive

# A sleep that has been "open" longer than this is a forgotten "got up".
MAX_SLEEP = timedelta(hours=16)
# Marking the same thing again this soon corrects it instead of adding another.
REPEATED_MARK = timedelta(hours=3)
NAP_MAX = timedelta(hours=4)
# Food records this close together are one meal.
MEAL_GAP = timedelta(minutes=30)
FREQUENCY_DAYS = 30
_DAY_LINES = 60
_EXERCISE_LINES = 25

ICONS = {
    "food": "🍽", "water": "💧", "sleep": "😴", "workout": "🏋️", "activity": "🚶", "weight": "⚖️", "note": "📝", "unsorted": "❔",
}


@dataclass
class Saved:
    entry: HealthEntry
    # new | closed | corrected | already_open | already_up
    status: str = "new"


class HealthDiaryService:
    def __init__(
        self, dao: HealthDAO, user: User, parser: Optional[HealthParser] = None, now_utc: Optional[datetime] = None
    ) -> None:
        self.dao = dao
        self.user = user
        self.parser: HealthParser = parser or RuleHealthParser()
        self.now = to_utc_naive(now_utc or datetime.now(timezone.utc))

    # --- time ------------------------------------------------------------

    def to_local(self, utc_naive: datetime) -> datetime:
        return to_utc_aware(utc_naive).astimezone(_safe_tz(self.user.timezone)).replace(tzinfo=None)

    def to_utc(self, local_naive: datetime) -> datetime:
        return to_utc_naive(_safe_tz(self.user.timezone).localize(local_naive))

    @property
    def now_local(self) -> datetime:
        return self.to_local(self.now)

    @property
    def today(self) -> date:
        return self.now_local.date()

    def _utc_or_now(self, local_naive: Optional[datetime]) -> datetime:
        return self.now if local_naive is None else min(self.to_utc(local_naive), self.now)

    # --- adding ----------------------------------------------------------

    async def add_text(self, text: str) -> list[Saved]:
        return [await self.save(parsed) for parsed in await self.parser.parse(text, self.now_local)]

    async def save(self, parsed: ParsedEntry) -> Saved:
        if parsed.kind == "sleep":
            if parsed.sleep == "span":
                return await self._sleep_span(parsed)
            if parsed.sleep == "start":
                return await self.went_to_bed(parsed.at, raw=parsed.raw)
            return await self.got_up(parsed.at, raw=parsed.raw)
        entry = self._blank(parsed.kind, self._utc_or_now(parsed.at), parsed.raw)
        self._fill(entry, parsed)
        await self._tag_products(entry)
        return Saved(await self.dao.add(entry))

    async def _tag_products(self, entry: HealthEntry) -> None:
        """Which plan products a typed meal mentions ("гречка с курицей")."""
        found = []
        if entry.kind == "food":
            found = mentioned_products(entry.title or "", await products_of(self.dao, self.user.id))
        entry.products = [HealthEntryProduct(title=p.title, is_protein=p.is_protein) for p in found]

    async def add_water(self) -> HealthEntry:
        entry = self._blank("water", self.now, "")
        entry.amount = 1
        return await self.dao.add(entry)

    def _blank(self, kind: str, occurred_at: datetime, raw: str) -> HealthEntry:
        return HealthEntry(
            user_id=self.user.id, kind=kind, raw_text=raw, occurred_at=occurred_at,
            local_date=self.to_local(occurred_at).date().isoformat(),
            acted_at=self.now, created_at=self.now, is_nap=False, sets=[], products=[],
        )

    @staticmethod
    def _fill(entry: HealthEntry, parsed: ParsedEntry) -> None:
        entry.kind = parsed.kind
        entry.title = parsed.title or None
        entry.title_key = title_key(parsed.title) if parsed.title and parsed.kind in ("workout", "activity") else None
        entry.duration_sec = parsed.duration_sec
        entry.amount = parsed.glasses
        entry.weight_kg = parsed.weight_kg
        if parsed.kind != "food":
            entry.portion = None
        entry.sets = [
            HealthExerciseSet(position=i, weight_kg=g.weight, sets=g.sets, reps=g.reps)
            for i, g in enumerate(parsed.sets)
        ]

    # --- sleep -----------------------------------------------------------

    async def went_to_bed(self, at: Optional[datetime] = None, raw: str = "", *, confirmed: bool = False) -> Saved:
        """*at* (local) is None for "right now". If a sleep is already open,
        a bare tap changes nothing until *confirmed*: it may be a slip."""
        start = self._utc_or_now(at)
        if at is not None:
            # "встал" was marked first, the bedtime is being filled in now.
            woke = await self.dao.sleep_ended_between(self.user.id, start, start + MAX_SLEEP)
            if woke is not None and woke.duration_sec is None:
                woke.occurred_at = start
                return Saved(await self._refresh_sleep(woke), "corrected")
        opened = await self.dao.open_sleep(self.user.id, self.now - MAX_SLEEP, self.now)
        if opened is not None:
            if at is None and not confirmed:
                return Saved(opened, "already_open")
            if start <= opened.occurred_at + REPEATED_MARK:
                opened.occurred_at = start
                return Saved(await self._refresh_sleep(opened), "corrected")
            # Much later: another sleep. The older one stays, without a wake-up.
        return Saved(await self.dao.add(self._blank("sleep", start, raw)))

    async def got_up(self, at: Optional[datetime] = None, raw: str = "") -> Saved:
        end = self._utc_or_now(at)
        opened = await self.dao.open_sleep(self.user.id, end - MAX_SLEEP, end - timedelta(seconds=1))
        if opened is not None:
            opened.ended_at = end
            # Strictly later than created_at: undo must reopen, not delete.
            opened.acted_at = max(self.now, opened.created_at + timedelta(seconds=1))
            if raw:
                opened.raw_text = f"{opened.raw_text}\n{raw}".strip()
            return Saved(await self._refresh_sleep(opened), "closed")
        recent = await self.dao.sleep_ended_between(self.user.id, end - REPEATED_MARK, end + REPEATED_MARK)
        if recent is not None:
            if at is None:
                return Saved(recent, "already_up")
            if recent.duration_sec is None:
                recent.occurred_at = end
            if recent.occurred_at <= end:
                recent.ended_at = end
                return Saved(await self._refresh_sleep(recent), "corrected")
        # The bedtime was never marked: keep the fact, ask for it on the card.
        entry = self._blank("sleep", end, raw)
        entry.ended_at = end
        return Saved(await self.dao.add(entry))

    async def _sleep_span(self, parsed: ParsedEntry) -> Saved:
        start, end = self._utc_or_now(parsed.start), self._utc_or_now(parsed.end)
        existing = await self.dao.open_sleep(self.user.id, start - REPEATED_MARK, end)
        if existing is None:
            existing = await self.dao.overlapping_sleep(self.user.id, start, end)
        if existing is None:
            existing = await self.dao.sleep_ended_between(self.user.id, end - timedelta(minutes=1), end + REPEATED_MARK)
            if existing is not None and existing.duration_sec is not None:
                existing = None
        if existing is not None:
            existing.occurred_at, existing.ended_at = start, end
            existing.raw_text = f"{existing.raw_text}\n{parsed.raw}".strip()
            return Saved(await self._refresh_sleep(existing), "corrected")
        entry = self._blank("sleep", start, parsed.raw)
        entry.ended_at = end
        self._derive_sleep(entry)
        return Saved(await self.dao.add(entry))

    def _derive_sleep(self, entry: HealthEntry) -> None:
        """Duration, nap flag and counting day from the two timestamps.
        Duration is a UTC difference, so a DST night is measured correctly."""
        start_local = self.to_local(entry.occurred_at)
        if entry.ended_at is None:
            entry.duration_sec, entry.is_nap = None, False
            entry.local_date = start_local.date().isoformat()
            return
        slept = entry.ended_at - entry.occurred_at
        entry.local_date = self.to_local(entry.ended_at).date().isoformat()
        entry.duration_sec = int(slept.total_seconds()) or None
        entry.is_nap = bool(entry.duration_sec) and 9 <= start_local.hour < 20 and slept <= NAP_MAX

    async def _refresh_sleep(self, entry: HealthEntry) -> HealthEntry:
        self._derive_sleep(entry)
        await self.dao.session.flush()
        return entry

    # --- undo and edit ---------------------------------------------------

    async def undo(self, entry: HealthEntry) -> str:
        """Returns "reopened" (a wake-up was taken back) or "removed"."""
        if entry.kind == "sleep" and entry.ended_at is not None and entry.acted_at > entry.created_at:
            entry.ended_at = None
            entry.acted_at = entry.created_at
            await self._refresh_sleep(entry)
            return "reopened"
        await self.dao.remove(entry)
        return "removed"

    async def set_kind(self, entry: HealthEntry, kind: str) -> HealthEntry:
        # "в 14:00" in the text is relative to when it was written, not to this tap.
        written = self.to_local(entry.created_at)
        await self._reparse(entry, await self.parser.parse_as(kind, entry.raw_text or entry.title or "", written))
        return entry

    async def set_text(self, entry: HealthEntry, text: str) -> bool:
        """Replace what is recorded; its time stays unless the text names one.
        False if the text holds several records (nothing is changed)."""
        if entry.kind == "workout" and entry.sets:
            # "40 20 20 18" typed over an exercise: new numbers, same exercise.
            bodyweight = all(s.weight_kg is None or s.weight_kg < 0 for s in entry.sets)
            if groups := parse_sets(text, bodyweight=bodyweight, last_weight=entry.sets[-1].weight_kg):
                entry.sets = [
                    HealthExerciseSet(position=i, weight_kg=g.weight, sets=g.sets, reps=g.reps)
                    for i, g in enumerate(groups)
                ]
                await self.dao.session.flush()
                return True
        parsed = await self.parser.parse(text, self.now_local)
        if len(parsed) != 1:
            return False
        item = parsed[0]
        if item.kind == "unsorted" and entry.kind != "unsorted":
            item = await self.parser.parse_as(entry.kind, text, self.now_local)
        entry.raw_text = text.strip()
        await self._reparse(entry, item)
        return True

    async def _reparse(self, entry: HealthEntry, parsed: ParsedEntry) -> None:
        if parsed.kind == "sleep":
            was_sleep = entry.kind == "sleep"
            if not was_sleep:
                self._fill(entry, parsed)
                entry.products = []
                entry.ended_at = entry.occurred_at
            if parsed.sleep == "span":
                entry.occurred_at, entry.ended_at = self._utc_or_now(parsed.start), self._utc_or_now(parsed.end)
            elif parsed.sleep == "start":
                start = self._utc_or_now(parsed.at) if parsed.at else entry.occurred_at
                if not was_sleep or (entry.ended_at is not None and entry.ended_at <= start):
                    entry.ended_at = None
                entry.occurred_at = start
            elif parsed.at is not None:
                end = self._utc_or_now(parsed.at)
                if (entry.ended_at is not None and entry.duration_sec is None) or entry.occurred_at >= end:
                    entry.occurred_at = end
                entry.ended_at = end
            await self._refresh_sleep(entry)
            return
        self._fill(entry, parsed)
        await self._tag_products(entry)
        entry.ended_at, entry.is_nap = None, False
        if parsed.at is not None:
            entry.occurred_at = self._utc_or_now(parsed.at)
        entry.local_date = self.to_local(entry.occurred_at).date().isoformat()
        await self.dao.session.flush()

    async def set_time(self, entry: HealthEntry, field: str, clock: ClockInput) -> bool:
        """Fix a time after the fact. *field*: "s" start / moment, "e" wake-up.
        False if the result would be in the future or turn a sleep inside out."""
        now = self.now_local

        def on(day: date) -> datetime:
            return datetime(day.year, day.month, day.day, clock.hour, clock.minute)

        if clock.day_offset is not None:
            moment = on(now.date() + timedelta(days=clock.day_offset))
        elif entry.kind != "sleep":
            moment = on(date.fromisoformat(entry.local_date))
        elif field == "e":
            moment = on(self.to_local(entry.occurred_at).date())
            only_wake_known = entry.ended_at is not None and entry.duration_sec is None
            if not only_wake_known and moment <= self.to_local(entry.occurred_at):
                moment += timedelta(days=1)
        else:
            limit = self.to_local(entry.ended_at) if entry.ended_at else now
            moment = on(limit.date())
            if moment >= limit:
                moment -= timedelta(days=1)
        return await self._apply_time(entry, field, self.to_utc(moment))

    async def shift_time(self, entry: HealthEntry, field: str, minutes: int) -> bool:
        base = entry.ended_at if field == "e" else entry.occurred_at
        if base is None:
            return False
        return await self._apply_time(entry, field, base + timedelta(minutes=minutes))

    async def _apply_time(self, entry: HealthEntry, field: str, moment: datetime) -> bool:
        if moment > self.now:
            return False
        if entry.kind != "sleep":
            entry.occurred_at = moment
            entry.local_date = self.to_local(moment).date().isoformat()
            await self.dao.session.flush()
            return True
        unknown_start = entry.ended_at is not None and entry.duration_sec is None
        start, end = entry.occurred_at, entry.ended_at
        if field == "e":
            end = moment
            if unknown_start:
                start = moment
        else:
            start = moment
        if end is not None and not (unknown_start and field == "e") and not start < end <= start + timedelta(hours=24):
            return False
        if field == "e" and entry.ended_at is None:
            entry.acted_at = max(self.now, entry.created_at + timedelta(seconds=1))
        entry.occurred_at, entry.ended_at = start, end
        await self._refresh_sleep(entry)
        return True

    # --- texts -----------------------------------------------------------

    def _clock(self, utc_naive: datetime) -> str:
        return self.to_local(utc_naive).strftime("%H:%M")

    def entry_line(self, entry: HealthEntry, l10n: dict[str, Any], *, limit: int = 80) -> str:
        """The record itself, without its icon."""
        title = preview_line(entry.title or " ".join(entry.raw_text.split()), limit)
        if entry.kind == "water":
            return plural(l10n, "health_plural_glasses", entry.amount or 1)
        if entry.kind == "sleep":
            if entry.ended_at is None:
                return l10n["health_sleep_open"].format(start=self._clock(entry.occurred_at))
            if entry.duration_sec is None:
                return l10n["health_sleep_no_start"].format(end=self._clock(entry.ended_at))
            return "{}–{} · {}{}".format(
                self._clock(entry.occurred_at), self._clock(entry.ended_at), format_duration(entry.duration_sec, l10n),
                f" · {l10n['health_nap']}" if entry.is_nap else "",
            )
        if entry.kind == "weight" and entry.weight_kg is not None:
            return f"{entry.weight_kg:g} {l10n['health_unit_kg']}"
        if entry.kind == "food" and entry.portion:
            return f"{title} · {l10n['health_portion_' + entry.portion].lower()}"
        if entry.kind in ("workout", "activity"):
            details = [format_sets(entry.sets, l10n)] if entry.sets else []
            if entry.duration_sec:
                details.append(format_duration(entry.duration_sec, l10n))
            return f"{title} — {', '.join(details)}" if details else title
        return title

    def describe(self, entry: HealthEntry, l10n: dict[str, Any]) -> str:
        text = f"{ICONS[entry.kind]} {self.entry_line(entry, l10n, limit=1000)}"
        day = date.fromisoformat(entry.local_date)
        moment = [] if entry.kind == "sleep" else [self._clock(entry.occurred_at)]
        if day != self.today:
            moment.insert(0, format_day(day, l10n))
        return f"{text}\n🕐 {', '.join(moment)}" if moment else text

    async def exercise_context(self, entry: HealthEntry, l10n: dict[str, Any]) -> str:
        """What was done last time, and how often."""
        if entry.kind != "workout" or not entry.title_key:
            return ""
        previous = await self.dao.last_exercise_day(self.user.id, entry.title_key, entry.local_date)
        lines = [self._last_time(previous, l10n) if previous else l10n["health_first_time"]]
        days = await self._recent_days(entry.title_key)
        lines.append(l10n["health_exercise_days"].format(days=plural(l10n, "health_plural_days", days)))
        return "\n".join(lines)

    async def exercise_lookup(self, text: str, l10n: dict[str, Any]) -> Optional[str]:
        """A bare exercise name ("жим") asks what it was last time — nothing
        is recorded. None if this is not a known exercise."""
        key = title_key(text)
        previous = await self.dao.last_exercise_day(self.user.id, key)
        if not previous:
            return None
        days = plural(l10n, "health_plural_days", await self._recent_days(key))
        return "\n".join([
            f"🏋️ {previous[-1].title}", self._last_time(previous, l10n),
            l10n["health_exercise_days"].format(days=days), l10n["health_lookup_hint"],
        ])

    async def _recent_days(self, key: str) -> int:
        return await self.dao.exercise_days(self.user.id, key, self._frequency_since())

    def _frequency_since(self) -> str:
        return (self.today - timedelta(days=FREQUENCY_DAYS - 1)).isoformat()

    def _last_time(self, entries: Sequence[HealthEntry], l10n: dict[str, Any]) -> str:
        return l10n["health_last_time"].format(
            date=format_day(date.fromisoformat(entries[0].local_date), l10n), result=self._results(entries, l10n)
        )

    @staticmethod
    def _results(entries: Sequence[HealthEntry], l10n: dict[str, Any]) -> str:
        parts = [format_sets(e.sets, l10n) for e in entries if e.sets]
        parts += [format_duration(e.duration_sec, l10n) for e in entries if not e.sets and e.duration_sec]
        return preview_line(", ".join(parts), 200) or "—"

    async def today_brief(self, l10n: dict[str, Any]) -> str:
        today = self.today.isoformat()
        entries = await self.dao.for_dates(self.user.id, today, today)
        return f"{l10n['health_title']} · {format_day(self.today, l10n)}\n\n{self._totals(entries, l10n)}"

    def _totals(self, entries: Sequence[HealthEntry], l10n: dict[str, Any]) -> str:
        by_kind = Counter(e.kind for e in entries)
        lines = [f"💧 {plural(l10n, 'health_plural_glasses', sum(e.amount or 0 for e in entries if e.kind == 'water'))}"]
        sleeps = [e for e in entries if e.kind == "sleep"]
        night = sum(e.duration_sec or 0 for e in sleeps if not e.is_nap)
        naps = sum(e.duration_sec or 0 for e in sleeps if e.is_nap)
        parts = [format_duration(night, l10n)] if night else []
        if naps:
            parts.append(f"{l10n['health_nap']} {format_duration(naps, l10n)}")
        parts += [self.entry_line(e, l10n) for e in sleeps if e.duration_sec is None]
        lines.append(f"😴 {' · '.join(parts) or '—'}")
        lines.append(f"🍽 {plural(l10n, 'health_plural_records', by_kind['food'])}")
        exercises = len({e.title_key for e in entries if e.kind == "workout"})
        lines.append(f"🏋️ {plural(l10n, 'health_plural_exercises', exercises) if exercises else '—'}")
        moved = sum(e.duration_sec or 0 for e in entries if e.kind == "activity")
        activity = format_duration(moved, l10n) if moved else str(by_kind["activity"] or "—")
        lines.append(f"🚶 {activity}")
        if weighed := [e for e in entries if e.weight_kg is not None]:
            lines.append(f"⚖️ {self.entry_line(weighed[-1], l10n)}")
        if by_kind["unsorted"]:
            lines.append(f"❔ {l10n['health_unsorted_count'].format(count=by_kind['unsorted'])}")
        return "\n".join(lines)

    async def day_text(self, day: date, l10n: dict[str, Any]) -> str:
        entries = await self.dao.for_dates(self.user.id, day.isoformat(), day.isoformat())
        text = f"{l10n['health_day_title'].format(date=format_day(day, l10n))}\n\n{self._totals(entries, l10n)}"
        products = list(dict.fromkeys(p.title for e in entries for p in e.products))
        if products:
            text += "\n" + l10n["health_day_products"].format(products=preview_line(", ".join(products), 300))
        if meals := protein_meals(entries):
            text += "\n" + l10n["health_day_protein"].format(count=meals)
        # Glasses are only counted: one line per tap would drown the rest.
        shown, hidden = limit_items([e for e in entries if e.kind != "water"], _DAY_LINES)
        if shown:
            text += "\n\n" + "\n".join(
                # A sleep line already starts with its own times.
                f"{'' if e.kind == 'sleep' else self._clock(e.occurred_at) + ' '}"
                f"{ICONS[e.kind]} {self.entry_line(e, l10n, limit=45)}" for e in shown
            )
        if hidden:
            text += "\n" + l10n["health_more"].format(count=hidden)
        return text

    async def week_text(self, last: date, l10n: dict[str, Any], *, mornings: int = 0) -> str:
        """*mornings*: days with the morning exercise; they live among the habits."""
        first = last - timedelta(days=6)
        entries = await self.dao.for_dates(self.user.id, first.isoformat(), last.isoformat())
        title = l10n["health_week_title"].format(first=first.strftime("%d.%m"), last=last.strftime("%d.%m"))
        if not entries and not mornings:
            return f"{title}\n\n{l10n['health_empty']}"

        def of(kind: str) -> list[HealthEntry]:
            return [e for e in entries if e.kind == kind]

        def days(items: Sequence[HealthEntry]) -> str:
            return plural(l10n, "health_plural_days", len({e.local_date for e in items}))

        lines = []
        nights = [e for e in of("sleep") if e.duration_sec and not e.is_nap]
        if nights:
            count = len({e.local_date for e in nights})
            lines.append("😴 " + l10n["health_week_sleep"].format(
                average=format_duration(sum(e.duration_sec for e in nights) // count, l10n),
                nights=plural(l10n, "health_plural_nights", count),
            ))
        naps = [e for e in of("sleep") if e.is_nap]
        if naps:
            lines.append("💤 " + l10n["health_week_naps"].format(
                count=len(naps), total=format_duration(sum(e.duration_sec or 0 for e in naps), l10n)
            ))
        if water := of("water"):
            # Averaged over days with a record: an unmarked day is unknown, not zero.
            average = sum(e.amount or 0 for e in water) / len({e.local_date for e in water})
            lines.append("💧 " + l10n["health_week_water"].format(average=f"{average:.1f}", days=days(water)))
        if food := of("food"):
            lines.append("🍽 " + l10n["health_week_food"].format(
                records=plural(l10n, "health_plural_records", len(food)), days=days(food)
            ))
        if mornings:
            lines.append("🤸 " + l10n["health_week_morning"].format(days=plural(l10n, "health_plural_days", mornings)))
        if workouts := of("workout"):
            lines.append("🏋️ " + l10n["health_week_workouts"].format(days=days(workouts)))
            by_exercise: dict[str, list[HealthEntry]] = {}
            for e in workouts:
                by_exercise.setdefault(e.title_key or "", []).append(e)
            ranked = sorted(by_exercise.values(), key=lambda items: -len({e.local_date for e in items}))
            shown, hidden = limit_items(ranked, _EXERCISE_LINES)
            for items in shown:
                last_day = [e for e in items if e.local_date == items[-1].local_date]
                lines.append("   {} ×{} · {}".format(
                    preview_line(items[-1].title or "", 40), len({e.local_date for e in items}),
                    preview_line(self._results(last_day, l10n), 60),
                ))
            if hidden:
                lines.append("   " + l10n["health_more"].format(count=hidden))
        if activities := of("activity"):
            totals: dict[str, list] = {}
            for e in activities:
                item = totals.setdefault(e.title_key or "", [preview_line(e.title or "", 40), 0, 0])
                item[1] += 1
                item[2] += e.duration_sec or 0
            lines.append("🚶 " + l10n["health_week_activity"].format(days=days(activities)))
            shown, hidden = limit_items(sorted(totals.values(), key=lambda t: -t[2]), 15)
            lines += [
                f"   {name} ×{count}" + (f" · {format_duration(total, l10n)}" if total else "")
                for name, count, total in shown
            ]
            if hidden:
                lines.append("   " + l10n["health_more"].format(count=hidden))
        if weight := of("weight"):
            line = l10n["health_week_weight"].format(average=_average_weight(weight))
            before = [e for e in await self.dao.for_dates(
                self.user.id, (first - timedelta(days=7)).isoformat(), (first - timedelta(days=1)).isoformat()
            ) if e.kind == "weight"]
            if before:
                line += " · " + l10n["health_week_weight_before"].format(average=_average_weight(before))
            lines.append(f"⚖️ {line}")
        if unsorted := of("unsorted"):
            lines.append("❔ " + l10n["health_unsorted_count"].format(count=len(unsorted)))
        return f"{title}\n\n" + "\n".join(lines or [l10n["health_empty"]])

    async def exercises_text(self, l10n: dict[str, Any]) -> str:
        rows = await self.dao.exercise_frequency(self.user.id, self._frequency_since(), _EXERCISE_LINES)
        if not rows:
            return f"{l10n['health_exercises_title']}\n\n{l10n['health_exercises_empty']}"
        lines = []
        for key, recent, total, last_day in rows:
            last = await self.dao.last_exercise_day(self.user.id, key)
            lines.append(l10n["health_exercise_row"].format(
                name=preview_line(last[-1].title or key, 40), recent=recent, total=total,
                date=format_day(date.fromisoformat(last_day), l10n), result=preview_line(self._results(last, l10n), 60),
            ))
        return f"{l10n['health_exercises_title']}\n\n" + "\n".join(lines)


def protein_meals(entries: Sequence[HealthEntry]) -> int:
    """Meals with a protein product; records minutes apart are one meal."""
    meals, previous = 0, None
    for entry in sorted(entries, key=lambda e: e.occurred_at):
        if any(p.is_protein for p in entry.products):
            if previous is None or entry.occurred_at - previous > MEAL_GAP:
                meals += 1
            previous = entry.occurred_at
    return meals


def _average_weight(entries: Sequence[HealthEntry]) -> str:
    values = [e.weight_kg for e in entries if e.weight_kg is not None]
    return f"{sum(values) / len(values):.1f}" if values else "—"


def format_duration(seconds: int, l10n: dict[str, Any]) -> str:
    if seconds < 60 or (seconds < 600 and seconds % 60):
        return f"{seconds} {l10n['health_unit_sec']}"
    hours, minutes = divmod(round(seconds / 60), 60)
    parts = [f"{hours} {l10n['health_unit_h']}"] if hours else []
    if minutes or not hours:
        parts.append(f"{minutes} {l10n['health_unit_min']}")
    return " ".join(parts)


def format_sets(groups: Sequence[HealthExerciseSet | SetGroup], l10n: dict[str, Any]) -> str:
    """"60 кг 3×8"; sets typed one by one are joined: "40 кг 20/20/18"."""
    merged: list[tuple[Optional[float], list[int], list[str]]] = []
    for g in groups:
        weight = g.weight if isinstance(g, SetGroup) else g.weight_kg
        single = bool(g.reps) and (g.sets or 1) == 1
        if single and merged and merged[-1][0] == weight and merged[-1][1]:
            merged[-1][1].append(g.reps)
        elif single:
            merged.append((weight, [g.reps], []))
        else:
            merged.append((weight, [], [f"{g.sets}×{g.reps}"] if g.reps else []))
    parts = []
    for weight, reps, fixed in merged:
        bits = []
        if weight is not None:
            value = f"{abs(weight):g} {l10n['health_unit_kg']}"
            bits.append(l10n["health_assist"].format(weight=value) if weight < 0 else value)
        if len(reps) == 1:
            bits.append(f"×{reps[0]}")
        elif reps:
            same = len(set(reps)) == 1
            bits.append(f"{len(reps)}×{reps[0]}" if same else "/".join(map(str, reps)))
        parts.append(" ".join(bits + fixed))
    return ", ".join(p for p in parts if p)


def format_day(day: date, l10n: dict[str, Any]) -> str:
    return f"{l10n['health_weekdays'][day.weekday()]} {day.strftime('%d.%m')}"


def export_entries(entries: Sequence[HealthEntry]) -> list[dict[str, Any]]:
    """JSON-ready rows for the data export (UTC times, like its other parts)."""
    def iso(value: Optional[datetime]) -> Optional[str]:
        return value.isoformat() if value else None

    return [
        {
            "id": e.id, "kind": e.kind, "raw_text": e.raw_text, "title": e.title,
            "occurred_at": iso(e.occurred_at), "ended_at": iso(e.ended_at), "local_date": e.local_date,
            "weight_kg": e.weight_kg, "products": [p.title for p in e.products],
            "duration_sec": e.duration_sec, "glasses": e.amount, "portion": e.portion, "is_nap": e.is_nap,
            "sets": [{"weight_kg": s.weight_kg, "sets": s.sets, "reps": s.reps} for s in e.sets],
            "created_at": iso(e.created_at),
        }
        for e in entries
    ]
