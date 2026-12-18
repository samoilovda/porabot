"""Training program, meal-plan buttons and body weight, mostly through the
real dispatcher (fixture `app` of test_health_handlers)."""

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from aiogram import Bot
from sqlalchemy import select, update
from test_health_diary import add, db, diary  # noqa: F401
from test_health_handlers import DIARY, L10N, OWNER, STRANGER, app  # noqa: F401

import bot.handlers.health_gym as gym_handlers
import bot.services.health_products as health_products
from bot.config import config
from bot.database.dao.habit_event import HabitEventDAO
from bot.database.dao.health import HealthDAO
from bot.database.dao.reminder import ReminderDAO
from bot.database.models import (
    HabitEvent,
    HealthEntry,
    HealthEntryProduct,
    HealthExerciseSet,
    HealthProduct,
    HealthProgramExercise,
    HealthProgramPart,
    HealthWorkout,
    HealthWorkoutItem,
    Reminder,
    User,
)
from bot.handlers.habits import HabitState
from bot.keyboards.inline import get_task_done_keyboard
from bot.middlewares.health_mode import IDLE_TIMEOUT_SECONDS, LAST_USED_KEY, TRAINING_TIMEOUT_SECONDS
from bot.services.health_diary import export_entries, format_sets
from bot.services.health_gym import GymService, export_plan
from bot.services.health_parser import SetGroup, parse_sets
from bot.services.health_products import (
    ProgramError,
    defaults_path,
    parse_part,
    parse_products,
    part_text,
    products_of,
    products_text,
    program_of,
)
from bot.services.user_data import UserDataService
from bot.states.health import HealthDiary

PLAN_MODELS = (
    HealthProduct, HealthProgramPart, HealthProgramExercise, HealthWorkout, HealthWorkoutItem, HealthEntryProduct,
    HealthExerciseSet, HealthEntry,
)


def _exercise(title: str, sets: int, reps: int | None, bodyweight: bool = False) -> dict:
    return {"title": title, "sets": [sets, sets], "reps": reps and [reps, reps], "bodyweight": bodyweight}


DEFAULTS = {
    "parts": [
        {"title": "День А", "note": "пример", "exercises": [
            _exercise("Берпи", 3, None, True), _exercise("Рывок гири", 3, 15), _exercise("Выпады", 3, 15),
            _exercise("Гребля", 4, 15), _exercise("Канат", 4, 15), _exercise("Планка", 3, None, True),
            _exercise("Бросок мяча", 4, 15),
        ]},
        {"title": "День Б", "note": "", "exercises": [_exercise("Трастер", 4, 15), _exercise("Складка", 3, 12)]},
    ],
    "products": [
        {"title": "Тофу", "protein": True, "keywords": "тофу"},
        {"title": "Суп", "protein": False, "keywords": "суп"},
        {"title": "Нут", "protein": True, "keywords": "нут, хумус"},
        {"title": "Лапша с сыром", "protein": False, "keywords": "лапш+сыр"},
    ],
}


@pytest.fixture(autouse=True)
def defaults_file(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "health_defaults.json"
    path.write_text(json.dumps(DEFAULTS, ensure_ascii=False), "utf-8")
    monkeypatch.setattr(config, "HEALTH_DEFAULTS_FILE", str(path))
    return path


async def start(app, part: int = 0) -> str:  # noqa: F811
    await app.tap("hd:gym")
    return await app.tap([d for d in app.buttons() if d.startswith("hd:g:start:")][part])


def button(app, action: str) -> str:  # noqa: F811
    return next(d for d in app.buttons() if d.startswith(f"hd:g:{action}"))


async def yesterday(app) -> None:  # noqa: F811
    """Move everything recorded so far a day back."""
    async with app.pool() as session:
        for entry in (await session.execute(select(HealthEntry))).scalars():
            entry.occurred_at -= timedelta(days=1)
            entry.acted_at -= timedelta(days=1)
            entry.created_at -= timedelta(days=1)
            entry.local_date = (datetime.fromisoformat(entry.local_date) - timedelta(days=1)).date().isoformat()
        await session.execute(update(HealthWorkout).values(
            started_at=datetime(2026, 1, 1), local_date="2026-01-01"
        ))
        await session.commit()


async def logged(app) -> list[tuple]:  # noqa: F811
    return [(e.title, [(s.weight_kg, s.sets, s.reps) for s in e.sets]) for e in await app.rows() if e.kind == "workout"]


# --- short input -------------------------------------------------------------

@pytest.mark.parametrize(("text", "bodyweight", "last", "expected"), [
    ("50 12 12 10", False, None, [(50, 1, 12), (50, 1, 12), (50, 1, 10)]),
    ("40кг 20 20", False, None, [(40, 1, 20), (40, 1, 20)]),
    ("62,5 20", False, None, [(62.5, 1, 20)]),
    ("50 12, 55 10", False, None, [(50, 1, 12), (55, 1, 10)]),
    ("50 3х12", False, None, [(50, 3, 12)]),
    ("18", False, 40, [(40, 1, 18)]),
    ("18", False, None, None),
    ("12 10 8", True, None, [(None, 1, 12), (None, 1, 10), (None, 1, 8)]),
    ("помощь 20 10 8", True, None, [(-20, 1, 10), (-20, 1, 8)]),
    ("-20 10 8", True, None, [(-20, 1, 10), (-20, 1, 8)]),
    ("+10 8 8", True, None, [(10, 1, 8), (10, 1, 8)]),
    ("складка 30 20", False, None, None),
    ("вес 78,4", True, None, None),
])
def test_bare_sets(text, bodyweight, last, expected) -> None:
    groups = parse_sets(text, bodyweight=bodyweight, last_weight=last)
    assert (groups and [(g.weight, g.sets, g.reps) for g in groups]) == expected


def test_sets_are_shown_compactly() -> None:
    def shown(*groups) -> str:
        return format_sets([SetGroup(*g) for g in groups], L10N)

    assert shown((50, 1, 12), (50, 1, 12), (50, 1, 10)) == "50 кг 12/12/10"
    assert shown((40, 1, 20), (40, 1, 20), (45, 1, 18)) == "40 кг 2×20, 45 кг ×18"
    assert shown((-20, 1, 10)) == "помощь 20 кг ×10"
    assert shown((None, 1, 12), (None, 1, 10)) == "12/10"


# --- the walk ----------------------------------------------------------------

async def test_walk_through_a_part(app) -> None:  # noqa: F811
    first = await start(app)
    assert "День А · 1/7" in first and "Берпи" in first and "План: 3×макс" in first
    assert L10N["health_first_time"] in first and not any(":same:" in d for d in app.buttons())
    assert await app.state() == HealthDiary.training.state

    answer = await app.text("12 10 8")
    assert len(app.sent) == 1  # one reply: what was saved and what is next
    assert "Берпи: 12/10/8" in answer and "2/7" in answer and "План: 3×15" in answer
    # Set by set: the weight is remembered, the bot waits for the third set.
    assert "2/7" in await app.text("40 20")
    assert "40 кг 2×20" in await app.text("20")
    assert "3/7" in await app.text("18")
    assert await logged(app) == [
        ("Берпи", [(None, 1, 12), (None, 1, 10), (None, 1, 8)]),
        ("Рывок гири", [(40, 1, 20), (40, 1, 20), (40, 1, 18)]),
    ]


async def test_same_as_last_time(app) -> None:  # noqa: F811
    await start(app)
    await app.text("помощь 20 10 8 8")
    await yesterday(app)
    assert "помощь 20 кг 10/8/8" in await start(app)
    same = button(app, "same")
    assert "2/7" in await app.tap(same)
    await app.tap(same)  # a double tap must not record twice
    assert [sets for _, sets in await logged(app)] == [[(-20, 1, 10), (-20, 1, 8), (-20, 1, 8)]] * 2


async def test_busy_skip_and_free_order(app) -> None:  # noqa: F811
    await start(app)
    assert "2/7" in await app.tap(button(app, "later"))
    assert "3/7" in await app.tap(button(app, "skip"))
    await app.tap("hd:g:list")
    last = [d for d in app.buttons() if d.startswith("hd:g:item:")][-1]
    assert "7/7" in await app.tap(last)
    # After the last one come the ones left behind; the skipped one does not.
    assert "1/7" in await app.text("30 20 20 20 20")
    assert "3/7" in await app.text("10 10 10")
    finished = await app.tap("hd:g:fin")
    assert "записано 2 из 7" in finished and "⏭ Рывок гири" in finished
    assert await app.state() == HealthDiary.active.state


async def test_other_exercises_and_full_phrases(app) -> None:  # noqa: F811
    await start(app, 1)
    await app.text("жим 60 3х8")
    assert "hd:g:go" in app.buttons()
    await app.text("складка 30 3х12")  # in the program, out of order
    assert "✅ Складка" in await app.tap("hd:g:list")
    assert "1/2" in await app.tap("hd:g:go")
    await app.text("обед: тофу")
    assert [e.kind for e in await app.rows()] == ["workout", "workout", "food"]


async def test_bare_numbers_are_sets_not_a_snooze(app) -> None:  # noqa: F811
    async with app.pool() as session:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        session.add(Reminder(id=5, user_id=OWNER, reminder_text="таблетка", execution_time=now - timedelta(minutes=1)))
        user = await session.get(User, OWNER)
        user.last_reminder_message_id, user.last_reminder_sent_at = 50, now
        user.last_reminder_done_data = get_task_done_keyboard(5, L10N).inline_keyboard[0][0].callback_data
        await session.commit()
    await start(app)
    assert "×30" in await app.text("30")
    assert await logged(app) == [("Берпи", [(None, 1, 30)])]
    await app.text("+")  # the reminder itself still takes its usual answer
    assert [r.status for r in await app.rows(Reminder)] == ["completed"]


async def test_number_without_a_weight_is_not_recorded(app) -> None:  # noqa: F811
    await start(app, 1)
    assert L10N["health_gym_bad_sets"] in await app.text("20")
    assert await app.rows() == []


async def test_undo_takes_back_one_set(app) -> None:  # noqa: F811
    await start(app)
    await app.text("12 10 8")
    assert "12/10" in await app.text("отмена")
    await app.tap(button(app, "drop"))
    await app.tap(button(app, "drop"))
    assert await app.rows() == [] and await app.rows(HealthExerciseSet) == []
    assert button(app, "skip")


async def test_deleting_the_record_reopens_the_exercise(app) -> None:  # noqa: F811
    await start(app)
    await app.text("12 10 8")
    [entry] = await app.rows()
    await app.tap(f"hd:delok:{entry.id}")
    assert "▫️ Берпи" in await app.tap("hd:g:list")


async def test_editing_numbers_keeps_the_exercise(app) -> None:  # noqa: F811
    await start(app, 1)
    await app.text("40 20 20 20 20")
    [entry] = await app.rows()
    await app.tap(f"hd:tx:{entry.id}")
    await app.text("45 20 18")
    assert await logged(app) == [("Трастер", [(45, 1, 20), (45, 1, 18)])]
    assert await app.state() == HealthDiary.training.state  # back to the workout


async def test_workout_survives_leaving_the_diary(app) -> None:  # noqa: F811
    await start(app)
    await app.text("12 10 8")
    await app.text(L10N["btn_my_tasks"])
    assert await app.state() is None
    await app.text(DIARY)
    assert await app.state() == HealthDiary.training.state
    assert "2/7" in await app.tap("hd:g:go")


async def test_training_stays_on_longer_than_the_diary(app) -> None:  # noqa: F811
    await start(app)
    for quiet, expected in ((IDLE_TIMEOUT_SECONDS + 60, True), (TRAINING_TIMEOUT_SECONDS + 60, False)):
        await app.dp.storage.update_data(app.key(), {LAST_USED_KEY: time.time() - quiet})
        await app.text("вода")
        assert (await app.state() == HealthDiary.training.state) is expected


async def test_second_tap_on_start_keeps_the_workout(app) -> None:  # noqa: F811
    await start(app)
    await app.text("12 10 8")
    assert "2/7" in await start(app)
    assert len(await app.rows(HealthWorkout)) == 1


async def test_buttons_of_an_old_workout_do_nothing(app) -> None:  # noqa: F811
    await start(app)
    old = button(app, "skip")
    await start(app, 1)
    await app.tap(old)
    assert [m.text for m in app.sent] == [L10N["context_expired"]]
    assert not any(i.skipped for i in await app.rows(HealthWorkoutItem))


async def test_gym_buttons_leave_another_flow_alone(app) -> None:  # noqa: F811
    await start(app)
    skip = button(app, "skip")
    await app.dp.storage.set_state(app.key(), HabitState.waiting_for_time)
    await app.tap(skip)
    assert await app.state() == HabitState.waiting_for_time.state


async def test_strangers_have_no_gym_and_no_seeded_lists(app) -> None:  # noqa: F811
    await start(app)
    ids = {m: len(await app.rows(m)) for m in PLAN_MODELS}
    for data in ("hd:gym", "hd:food", "hd:g:start:1", "hd:g:skip:1", "hd:f:0:1", "hd:ed:food", "hd:ed:1"):
        await app.tap(data, STRANGER)
        assert not app.buttons()
    assert {m: len(await app.rows(m)) for m in PLAN_MODELS} == ids
    assert {p.user_id for p in await app.rows(HealthProgramPart)} == {OWNER}
    assert await app.state(STRANGER) is None


# --- editing the lists -------------------------------------------------------

async def test_program_is_edited_as_text(app) -> None:  # noqa: F811
    await app.tap("hd:gym")
    edit = next(d for d in app.buttons() if d.startswith("hd:ed:"))
    shown = await app.tap(edit)
    assert "Берпи — 3×макс, свой вес" in shown
    assert "Не понял строку" in await app.text("Выпады — 4х20\nчто-то не то")
    assert len(await app.rows(HealthProgramExercise)) == 9  # nothing half-applied
    assert L10N["health_list_saved"] in await app.text("Выпады — 3-4х12-15\nПланка — 3×макс, свой вес")
    assert await app.state() == HealthDiary.active.state
    assert "1/2" in await start(app)
    assert "План: 3–4×12–15" in await app.tap("hd:g:go")


async def test_lists_survive_a_round_trip(db) -> None:  # noqa: F811
    dao = HealthDAO(db)
    for part in await program_of(dao, 1):
        back = parse_part(part_text(part, L10N))
        assert not isinstance(back, ProgramError)
        fields = ("position", "title", "sets_min", "sets_max", "reps_min", "reps_max", "is_bodyweight")
        assert [[getattr(e, f) for f in fields] for e in back] == [
            [getattr(e, f) for f in fields] for e in part.exercises
        ]
    products = await products_of(dao, 1)
    back = parse_products(products_text(products, L10N), 1)
    assert [(p.title, p.is_protein, p.keywords) for p in back] == [
        (p.title, p.is_protein, p.keywords) for p in products
    ]
    assert parse_products("\n", 1) is None and isinstance(parse_part(""), ProgramError)


# --- food --------------------------------------------------------------------

async def test_food_buttons_build_one_meal(app) -> None:  # noqa: F811
    await app.tap("hd:food")
    taps = list(app.buttons())
    chicken = next(d for d, label in app.buttons().items() if label == "Тофу")
    rice = next(d for d, label in app.buttons().items() if label == "Суп")
    # Both tapped before the keyboard was redrawn.
    await app.tap(chicken)
    await app.tap(rice)
    [meal] = await app.rows()
    assert (meal.title, [p.is_protein for p in meal.products]) == ("Тофу, Суп", [True, False])
    assert "✅ Тофу" in app.buttons().values() and len(taps) == len(app.buttons()) - 1
    for product in (chicken, rice):  # untick both: the record goes away
        await app.tap(f"hd:f:{meal.id}:{product.rsplit(':', 1)[1]}")
    assert await app.rows() == []


async def test_simultaneous_food_taps_make_one_meal(app, monkeypatch) -> None:  # noqa: F811
    screen = gym_handlers._food_screen

    async def slow_screen(*args):  # widen the gap between reading and committing
        await asyncio.sleep(0.05)
        return await screen(*args)

    monkeypatch.setattr(gym_handlers, "_food_screen", slow_screen)
    await app.tap("hd:food")
    taps = [d for d in app.buttons() if d.startswith("hd:f:0:")][:4]

    async def feed(update):  # one patch around all: overlapping ones undo each other
        await app.dp.feed_update(app.bot, update)

    app._feed = feed
    with patch.object(Bot, "__call__", AsyncMock(side_effect=app._api)):
        await asyncio.gather(*(app.tap(d) for d in taps))
    [meal] = await app.rows()
    assert len(meal.products) == 4


async def test_old_food_screen_starts_a_new_meal(app) -> None:  # noqa: F811
    await app.tap("hd:food")
    product = next(d for d in app.buttons() if d.startswith("hd:f:0:")).rsplit(":", 1)[1]
    await app.tap(f"hd:f:0:{product}")
    [meal] = await app.rows()
    async with app.pool() as session:
        old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=3)
        await session.execute(update(HealthEntry).values(created_at=old, occurred_at=old, acted_at=old))
        await session.commit()
    await app.tap(f"hd:f:{meal.id}:{product}")
    assert len(await app.rows()) == 2


async def test_food_button_list_is_edited_as_text(app) -> None:  # noqa: F811
    await app.tap("hd:ed:food")
    await app.text("Нут [белок]: нут, хумус\nТофу [белок]")
    assert [p.title for p in await app.rows(HealthProduct)] == ["Нут", "Тофу"]
    await app.text("/health салат с тофу")
    [entry] = await app.rows()
    assert [p.title for p in entry.products] == ["Тофу"]


async def test_day_shows_plan_products_and_protein_meals(db) -> None:  # noqa: F811
    for at, text in (("08:00", "завтрак: тофу"), ("13:00", "обед: суп"), ("13:10", "обед: хумус"), ("19:00", "чай")):
        await add(db, f"2026-12-18 {at}", text)
    service = await diary(db, "2026-12-18 21:00")
    text = await service.day_text(service.today, L10N)
    assert "Приёмов пищи с белком: 2" in text
    assert "Из плана: " in text and all(p in text for p in ("Тофу", "Суп", "Нут"))
    empty = await (await diary(db, "2026-12-19 21:00")).day_text(service.today + timedelta(days=1), L10N)
    assert "белк" not in empty and "план" not in empty.lower()  # gaps are not mentioned


@pytest.mark.parametrize(("text", "titles"), [
    ("обед: хумус и суп", ["Суп", "Нут"]), ("обед: лапша с сыром", ["Лапша с сыром"]), ("обед: лапша с грибами", []),
])
async def test_products_in_a_phrase(db, text, titles) -> None:  # noqa: F811
    assert [p.title for p in (await add(db, "2026-12-18 13:00", text)).products] == titles


# --- body weight ---------------------------------------------------------------

async def test_weight_and_its_weekly_average(db) -> None:  # noqa: F811
    entry = await add(db, "2026-12-10 08:00", "вес 79")
    assert (entry.kind, entry.weight_kg) == ("weight", 79)
    await add(db, "2026-12-16 08:00", "вес 78,4")
    await add(db, "2026-12-18 08:00", "вес 78.0 кг")
    service = await diary(db, "2026-12-18 21:00")
    week = await service.week_text(service.today, L10N)
    assert "Вес, среднее: 78.2 кг · неделей раньше: 79.0 кг" in week
    assert "⚖️ 78 кг" in await service.day_text(service.today, L10N)


# --- export, reset -------------------------------------------------------------

async def _fill(db) -> None:  # noqa: F811
    gym = GymService(await diary(db, "2026-12-18 18:00"))
    workout = await gym.start((await gym.program())[0])
    await gym.type_sets(workout, "12 10 8")
    await add(db, "2026-12-18 13:00", "обед: нут и суп")
    await db.commit()


async def test_export_has_the_lists_and_workouts(db) -> None:  # noqa: F811
    await _fill(db)
    dao = HealthDAO(db)
    plan = json.loads(json.dumps(export_plan(await dao.products(1), await dao.program(1), await dao.workouts(1))))
    assert len(plan["health_products"]) == 4
    assert [len(p["exercises"]) for p in plan["health_program"]] == [7, 2]
    [workout] = plan["health_workouts"]
    assert workout["items"][0]["entry_id"] and workout["items"][1]["entry_id"] is None
    assert ["Суп", "Нут"] in [e["products"] for e in export_entries(await dao.all_for_user(1))]


async def test_export_button_has_the_lists(app) -> None:  # noqa: F811
    await app.tap("hd:gym")
    await app.tap("settings_export_data")
    [document] = [m.document for m in app.sent if type(m).__name__ == "SendDocument"]
    assert len(json.loads(document.data)["health_program"]) == 2
    await app.tap("settings_export_data", STRANGER)
    [document] = [m.document for m in app.sent if type(m).__name__ == "SendDocument"]
    assert "health" not in document.data.decode()


async def test_clear_all_removes_every_health_table(db) -> None:  # noqa: F811
    await _fill(db)
    for model in PLAN_MODELS:
        assert (await db.execute(select(model).limit(1))).first(), model
    await UserDataService(ReminderDAO(db), HabitEventDAO(db)).reset(await db.get(User, 1))
    for model in PLAN_MODELS:
        assert not (await db.execute(select(model).limit(1))).first(), model


# --- where the starting lists come from -----------------------------------------

def test_default_path_is_next_to_the_database(monkeypatch) -> None:
    monkeypatch.setattr(config, "HEALTH_DEFAULTS_FILE", "")
    monkeypatch.setattr(config, "DATABASE_URL", "sqlite+aiosqlite:////app/data/porabot.db")
    assert defaults_path() == Path("/app/data/health_defaults.json")
    monkeypatch.setattr(config, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    assert defaults_path() is None


async def test_example_in_the_repository_loads(db, monkeypatch) -> None:  # noqa: F811
    example = Path(__file__).resolve().parents[2] / "docs" / "health_defaults.example.json"
    monkeypatch.setattr(config, "HEALTH_DEFAULTS_FILE", str(example))
    dao = HealthDAO(db)
    assert [len(p.exercises) for p in await program_of(dao, 1)] == [2] and len(await products_of(dao, 1)) == 2


def test_private_file_is_ignored_by_git_and_docker() -> None:
    root = Path(__file__).resolve().parents[2]
    for name in (".gitignore", ".dockerignore"):
        assert "health_defaults.json" in (root / name).read_text("utf-8").splitlines(), name


@pytest.mark.parametrize("content", [
    None, "", "{секрет", "[]", "{}", '{"parts": [], "products": [{"title": "секрет"}]}',
    '{"parts": [{"title": "секрет", "note": "", "exercises": [{"title": "секрет", "sets": [3], "reps": null, "bodyweight": true}]}],'
    ' "products": []}',
])
async def test_without_a_usable_file_the_lists_are_empty_then_picked_up(
    app, defaults_file, caplog, content  # noqa: F811
) -> None:
    good = defaults_file.read_text("utf-8")
    defaults_file.unlink()
    if content is not None:
        defaults_file.write_text(content, "utf-8")
    health_products._reported.clear()
    assert L10N["health_gym_empty"] in await app.tap("hd:gym")
    assert "hd:ed:new" in app.buttons()
    assert L10N["health_food_empty"] in await app.tap("hd:food")
    await app.text("/health обед: суп")
    assert [e.kind for e in await app.rows()] == ["food"]
    records = [r for r in caplog.records if r.name == "bot.services.health_products"]
    assert len(records) == 1 and "секрет" not in caplog.text  # once, and not a word of the content
    for model in (HealthProduct, HealthProgramPart):
        assert await app.rows(model) == []

    defaults_file.write_text(good, "utf-8")  # put in place later, no restart
    assert "День А" in await app.tap("hd:gym")
    assert "Тофу" in (await app.tap("hd:food"), app.buttons())[1].values()


async def test_lists_typed_in_the_chat_are_not_overwritten(app, defaults_file) -> None:  # noqa: F811
    good = defaults_file.read_text("utf-8")
    defaults_file.unlink()
    await app.tap("hd:ed:new")
    assert "Часть 1" in await app.text("Планка — 3×макс, свой вес")
    await app.tap("hd:ed:new")
    await app.text("Канат — 3×12")
    await app.tap("hd:ed:food")
    await app.text("Борщ")
    defaults_file.write_text(good, "utf-8")
    await app.tap("hd:gym")
    await app.tap("hd:food")
    assert [p.title for p in await app.rows(HealthProgramPart)] == ["Часть 1", "Часть 2"]
    assert [p.title for p in await app.rows(HealthProduct)] == ["Борщ"]
    assert "Планка" in await start(app)


# --- morning exercise ------------------------------------------------------------

async def test_morning_exercise_is_one_tap_on_an_ordinary_habit(app) -> None:  # noqa: F811
    await app.text(DIARY)
    assert "hd:morning:done" in app.buttons()
    await app.tap("hd:morning:done")
    assert "hd:morning:undo" in app.buttons()
    await app.tap("hd:morning:done")  # a second tap on the old screen changes nothing
    [habit] = await app.rows(Reminder)
    assert (habit.is_habit, habit.is_fluid_habit, habit.fluid_streak_current) == (True, True, 1)
    [event] = await app.rows(HabitEvent)
    assert (event.outcome, event.reminder_id) == ("done", habit.id)
    assert await app.rows() == []  # no second record in the diary
    assert "Зарядка: 1 день" in await app.tap("hd:week")

    await app.tap("hd:morning:undo")
    assert "hd:morning:done" in app.buttons() and await app.rows(HabitEvent) == []
    assert "Зарядка" not in await app.tap("hd:week")
    [habit] = await app.rows(Reminder)
    assert habit.fluid_streak_current == 0


async def test_two_first_taps_create_one_habit(app) -> None:  # noqa: F811
    async def feed(update):
        await app.dp.feed_update(app.bot, update)

    app._feed = feed
    with patch.object(Bot, "__call__", AsyncMock(side_effect=app._api)):
        await asyncio.gather(*(app.tap("hd:morning:done") for _ in range(3)))
    assert len(await app.rows(Reminder)) == len(await app.rows(HabitEvent)) == 1


async def test_paused_morning_exercise_is_not_marked(app) -> None:  # noqa: F811
    await app.tap("hd:morning:done")
    await app.tap("hd:morning:undo")
    async with app.pool() as session:
        await session.execute(update(Reminder).values(paused_until=datetime(2999, 1, 1)))
        await session.commit()
    await app.tap("hd:morning:done")
    assert [m.text for m in app.sent] == [L10N["health_morning_paused"]]


async def test_stranger_cannot_mark_morning_exercise(app) -> None:  # noqa: F811
    await app.tap("hd:morning:done", STRANGER)
    assert await app.rows(Reminder) == []


async def test_timer_link_marks_morning_exercise(app) -> None:  # noqa: F811
    await app.text("/start morning")
    assert "hd:morning:undo" in app.buttons()
    [event] = await app.rows(HabitEvent)
    assert event.outcome == "done"
    await app.text("/start morning")  # the link opened twice marks once
    assert len(await app.rows(HabitEvent)) == 1


async def test_timer_link_is_plain_start_for_a_stranger(app) -> None:  # noqa: F811
    await app.text("/start morning", STRANGER)
    assert await app.rows(Reminder) == [] and await app.rows(HabitEvent) == []
