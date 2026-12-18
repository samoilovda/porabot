"""Walking through a part of the training program, exercise by exercise.

Only facts are shown — the plan, the last result, what is recorded. No advice
on the load. The current exercise is stored with the workout, so a restart or
a detour through the menu loses nothing.
"""

import re
from datetime import date, timedelta
from typing import Any, Optional, Sequence

from bot.database.models import (
    HealthEntry,
    HealthExerciseSet,
    HealthProgramPart,
    HealthWorkout,
    HealthWorkoutItem,
)
from bot.services.health_diary import HealthDiaryService, format_day, format_sets
from bot.services.health_parser import SetGroup, parse_sets, title_key
from bot.services.health_products import plan_text, program_of

# An unfinished workout older than this is over, whatever was pressed.
WORKOUT_TTL = timedelta(hours=6)

# Exercise pages of the technique site (fit.samoilov.icu/#<id>), by the exact
# title an exercise has in the program (compared as title_key). No fuzzy
# matching: an exercise missing here simply has no "Technique" button.
TECHNIQUE_IDS = {
    "подтягивания": "pullup",
    "тяга вертикального блока": "pulldown",
    "тяга горизонтального блока": "row",
    "шраги сидя": "shrug",
    "разведение на заднюю дельту в бабочке": "reardelt",
    "гиперэкстензия": "hyper",
    "сгибания ног": "legcurl",
    "жим в хаммере на верх груди": "inclinepress",
    "жим узким хватом в смите": "smith",
    "жим в хаммере на плечи": "shoulderpress",
    "махи гантелей через стороны": "lateral",
    "пресс": "crunch",
    "жим ногами узкой постановкой": "legpress",
    "сведение ног": "adduction",
}


def technique_id(title: str) -> Optional[str]:
    """The site's id for this exercise: the exact title, or the exact title
    once a trailing note in brackets is dropped ("… (прямая, обратный хват)")."""
    key = title_key(title)
    if key in TECHNIQUE_IDS:
        return TECHNIQUE_IDS[key]
    bare = re.sub(r"\s*\([^()]*\)$", "", key)
    return TECHNIQUE_IDS.get(bare) if bare != key else None


def is_open(item: HealthWorkoutItem) -> bool:
    return item.entry is None and not item.skipped


def sets_done(item: HealthWorkoutItem) -> int:
    return sum(s.sets or 1 for s in item.entry.sets) if item.entry else 0


class GymService:
    def __init__(self, diary: HealthDiaryService) -> None:
        self.diary = diary
        self.dao = diary.dao
        self.user = diary.user

    async def program(self) -> Sequence[HealthProgramPart]:
        return await program_of(self.dao, self.user.id)

    async def active(self) -> Optional[HealthWorkout]:
        return await self.dao.active_workout(self.user.id, self.diary.now - WORKOUT_TTL)

    async def start(self, part: HealthProgramPart) -> HealthWorkout:
        await self.dao.finish_workouts(self.user.id, self.diary.now)
        self.dao.session.add(HealthWorkout(
            user_id=self.user.id, title=part.title, local_date=self.diary.today.isoformat(),
            started_at=self.diary.now, current=0,
            items=[
                HealthWorkoutItem(
                    position=i, title=e.title, sets_min=e.sets_min, sets_max=e.sets_max, reps_min=e.reps_min,
                    reps_max=e.reps_max, is_bodyweight=e.is_bodyweight, skipped=False, entry=None,
                )
                for i, e in enumerate(part.exercises)
            ],
        ))
        await self.dao.session.flush()
        workout = await self.active()
        assert workout is not None
        return workout

    async def finish(self, workout: HealthWorkout) -> None:
        workout.finished_at = self.diary.now
        await self.dao.session.flush()

    @staticmethod
    def current(workout: HealthWorkout) -> Optional[HealthWorkoutItem]:
        return next((i for i in workout.items if i.position == workout.current), None)

    @staticmethod
    def advance(workout: HealthWorkout) -> None:
        """To the next untouched exercise, wrapping around to postponed ones."""
        here = workout.current if workout.current is not None else -1
        waiting = [i.position for i in workout.items if is_open(i) and i.position != here]
        if waiting:
            workout.current = min(waiting, key=lambda p: (p < here, p))
        elif (item := GymService.current(workout)) is None or not is_open(item):
            workout.current = None

    # --- recording -------------------------------------------------------

    async def type_sets(self, workout: HealthWorkout, text: str) -> Optional[HealthWorkoutItem]:
        """Record bare numbers for the current exercise; the exercise they went
        to, or None if the text is not bare numbers."""
        item = self.current(workout)
        if item is None:
            return None
        last = item.entry.sets[-1].weight_kg if item.entry and item.entry.sets else None
        groups = parse_sets(text, bodyweight=item.is_bodyweight, last_weight=last)
        if groups is None:
            return None
        await self._add(item, groups)
        done = sets_done(item)
        at_once = sum(g.sets or 1 for g in groups)
        # Typed set by set, a "3–4" exercise waits for the optional set.
        if done >= item.sets_max or (done >= item.sets_min and at_once > 1):
            self.advance(workout)
        await self.dao.session.flush()
        return item

    async def record_set(
        self, workout: HealthWorkout, item: HealthWorkoutItem, weight: Optional[float], reps: int
    ) -> None:
        """One set marked on the gym screen: the same record as "50 12" typed
        in the chat while this exercise is on screen."""
        workout.current = item.position
        item.skipped = False
        await self._add(item, [SetGroup(weight, 1, reps)])
        if sets_done(item) >= item.sets_max:
            self.advance(workout)
        await self.dao.session.flush()

    async def _add(self, item: HealthWorkoutItem, groups: Sequence[SetGroup]) -> None:
        if item.entry is None:
            entry = self.diary._blank("workout", self.diary.now, "")
            entry.title, entry.title_key = item.title, title_key(item.title)
            item.entry = await self.dao.add(entry)
            item.skipped = False
        item.entry.acted_at = self.diary.now  # "undo" means this
        start = len(item.entry.sets)
        for i, g in enumerate(groups):
            item.entry.sets.append(
                HealthExerciseSet(position=start + i, weight_kg=g.weight, sets=g.sets, reps=g.reps)
            )
        await self.dao.session.flush()

    async def previous(self, item: HealthWorkoutItem) -> Sequence[HealthEntry]:
        return await self.dao.last_exercise_day(self.user.id, title_key(item.title), self.diary.today.isoformat())

    async def same_as_last(self, workout: HealthWorkout, item: HealthWorkoutItem) -> bool:
        groups = [SetGroup(s.weight_kg, s.sets, s.reps) for e in await self.previous(item) for s in e.sets]
        if not groups or item.entry is not None:
            return False
        await self._add(item, groups)
        workout.current = item.position
        self.advance(workout)
        await self.dao.session.flush()
        return True

    async def drop_last_set(self, workout: HealthWorkout, item: HealthWorkoutItem) -> None:
        """Take back the last typed group; the record goes with its last one."""
        workout.current = item.position
        entry = item.entry
        if entry is None:
            return
        if len(entry.sets) > 1:
            entry.sets.pop()
        else:
            item.entry = None
            await self.dao.session.flush()
            await self.dao.remove(entry)
        await self.dao.session.flush()

    async def adopt(self, workout: HealthWorkout, entries: Sequence[HealthEntry]) -> None:
        """A full phrase ("берпи 3х10") ticks its program exercise."""
        for entry in entries:
            if entry.kind != "workout":
                continue
            item = next((i for i in workout.items if i.entry is None and title_key(i.title) == entry.title_key), None)
            if item is not None:
                item.entry, item.skipped = entry, False
                if workout.current == item.position:
                    self.advance(workout)
        await self.dao.session.flush()

    # --- texts -----------------------------------------------------------

    async def item_text(self, workout: HealthWorkout, item: HealthWorkoutItem, l10n: dict[str, Any]) -> str:
        lines = [
            f"🏋️ {workout.title} · {item.position + 1}/{len(workout.items)}", "", item.title,
            l10n["health_gym_plan"].format(plan=plan_text(item, l10n)),
        ]
        previous = await self.previous(item)
        lines.append(self.diary._last_time(previous, l10n) if previous else l10n["health_first_time"])
        if item.entry is not None:
            lines.append(l10n["health_gym_now"].format(
                result=format_sets(item.entry.sets, l10n) or "—", done=sets_done(item)
            ))
        lines += ["", l10n["health_gym_hint_bodyweight" if item.is_bodyweight else "health_gym_hint"]]
        return "\n".join(lines)

    def overview_text(self, workout: HealthWorkout, l10n: dict[str, Any], *, finished: bool = False) -> str:
        lines = [f"{self.icon(i)} {self.item_label(i, l10n)}" for i in workout.items]
        done = sum(i.entry is not None for i in workout.items)
        title = l10n["health_gym_finished" if finished else "health_gym_list"].format(
            title=workout.title, done=done, total=len(workout.items)
        )
        return f"{title}\n\n" + "\n".join(lines)

    @staticmethod
    def icon(item: HealthWorkoutItem) -> str:
        return "✅" if item.entry is not None else "⏭" if item.skipped else "▫️"

    @staticmethod
    def item_label(item: HealthWorkoutItem, l10n: dict[str, Any]) -> str:
        if item.entry is None:
            return f"{item.title} — {plan_text(item, l10n)}"
        return f"{item.title}: {format_sets(item.entry.sets, l10n) or '—'}"

    async def menu_text(self, l10n: dict[str, Any]) -> str:
        days = await self.dao.last_workout_days(self.user.id)
        parts = await self.program()
        if not parts:
            return l10n["health_gym_empty"]
        lines = [l10n["health_gym_menu"], ""]
        for part in parts:
            last = format_day(date.fromisoformat(days[part.title]), l10n) if part.title in days else "—"
            title = f"{part.title} ({part.note})" if part.note else part.title
            lines.append(l10n["health_gym_part_row"].format(title=title, date=last))
        return "\n".join(lines)


def _expanded(sets: Sequence[HealthExerciseSet]) -> list[dict[str, Any]]:
    """Set by set: "3×10" typed in the chat is three rows on the screen."""
    return [
        {"weight": s.weight_kg, "reps": s.reps} for s in sets for _ in range(max(1, s.sets or 1))
    ]


async def screen_state(gym: GymService, l10n: dict[str, Any]) -> dict[str, Any]:
    """Everything the gym screen of the Mini App shows, as JSON-ready data."""
    parts = await gym.program()
    days = await gym.dao.last_workout_days(gym.user.id)
    workout = await gym.active()

    async def exercise(e: Any) -> dict[str, Any]:
        previous = await gym.previous(e)
        return {
            "title": e.title, "plan": plan_text(e, l10n), "sets_min": e.sets_min, "sets_max": e.sets_max,
            "reps_min": e.reps_min, "reps_max": e.reps_max, "bodyweight": e.is_bodyweight,
            "technique": technique_id(e.title),
            "previous": gym.diary._last_time(previous, l10n) if previous else l10n["health_first_time"],
            "previous_sets": [row for entry in previous for row in _expanded(entry.sets)],
        }

    state: dict[str, Any] = {
        "parts": [
            {
                "id": p.id, "title": p.title, "note": p.note,
                "last": format_day(date.fromisoformat(days[p.title]), l10n) if p.title in days else None,
                "exercises": [await exercise(e) for e in p.exercises],
            }
            for p in parts
        ],
        "workout": None,
    }
    if workout is not None:
        state["workout"] = {
            "id": workout.id, "title": workout.title,
            "part_id": next((p.id for p in parts if p.title == workout.title), None),
            "items": [
                {
                    "id": i.id, "position": i.position, "skipped": i.skipped,
                    "sets": _expanded(i.entry.sets) if i.entry else [], **await exercise(i),
                }
                for i in workout.items
            ],
        }
    return state


def export_plan(
    products: Sequence[Any], parts: Sequence[HealthProgramPart], workouts: Sequence[HealthWorkout]
) -> dict[str, Any]:
    """The diary's non-record data for the JSON export."""
    def planned(e: Any) -> dict[str, Any]:
        return {
            "title": e.title, "sets": [e.sets_min, e.sets_max], "reps": [e.reps_min, e.reps_max],
            "bodyweight": e.is_bodyweight,
        }

    return {
        "health_products": [
            {"title": p.title, "protein": p.is_protein, "keywords": p.keywords} for p in products
        ],
        "health_program": [
            {"title": p.title, "note": p.note, "exercises": [planned(e) for e in p.exercises]} for p in parts
        ],
        "health_workouts": [
            {
                "title": w.title, "local_date": w.local_date, "started_at": w.started_at.isoformat(),
                "finished_at": w.finished_at.isoformat() if w.finished_at else None,
                "items": [{**planned(i), "skipped": i.skipped, "entry_id": i.entry_id} for i in w.items],
            }
            for w in workouts
        ],
    }
