"""Stored diary records: sleep arithmetic, undo, edits, summaries, export,
reset and the backup scripts — against a real SQLite database."""

import gzip
import json
import shutil
import sqlite3
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytz
from sqlalchemy import func, select

from bot.database.dao.habit_event import HabitEventDAO
from bot.database.dao.health import HealthDAO
from bot.database.dao.reminder import ReminderDAO
from bot.database.engine import create_engine, create_session_maker, init_db
from bot.database.models import Base, HealthEntry, HealthExerciseSet, User
from bot.handlers.settings import build_data_export
from bot.lexicon import get_l10n
from bot.services.health_diary import HealthDiaryService, export_entries
from bot.services.health_parser import ClockInput
from bot.services.user_data import UserDataService

L10N = get_l10n("ru")
TZ = "Europe/Moscow"
SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


@pytest.fixture
async def db(tmp_path):
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/porabot.db")
    await init_db(engine)
    async with create_session_maker(engine)() as session:
        session.add(User(id=1, timezone=TZ, language="ru"))
        await session.commit()
        yield session
    await engine.dispose()


async def diary(db, local: str, tz: str = TZ) -> HealthDiaryService:
    """The service as if it were *local* ("2026-12-18 07:10") o'clock."""
    user = await db.get(User, 1)
    user.timezone = tz
    now = pytz.timezone(tz).localize(datetime.fromisoformat(local))
    return HealthDiaryService(HealthDAO(db), user, now_utc=now)


async def add(db, local: str, text: str) -> HealthEntry:
    [saved] = await (await diary(db, local)).add_text(text)
    return saved.entry


async def count(db, model=HealthEntry) -> int:
    return (await db.execute(select(func.count()).select_from(model))).scalar_one()


# --- sleep -----------------------------------------------------------------

async def test_night_across_midnight_belongs_to_the_morning(db) -> None:
    await (await diary(db, "2026-12-17 23:40")).went_to_bed()
    saved = await (await diary(db, "2026-12-18 07:10")).got_up()
    entry = saved.entry
    assert saved.status == "closed"
    assert (entry.local_date, entry.duration_sec, entry.is_nap) == ("2026-12-18", 7.5 * 3600, False)
    assert entry.occurred_at == datetime(2026, 12, 17, 20, 40)  # naive UTC
    assert await count(db) == 1


async def test_daytime_sleep_is_a_nap_next_to_the_night(db) -> None:
    await add(db, "2026-12-18 08:00", "спал с 23 до 7")
    await (await diary(db, "2026-12-18 14:00")).went_to_bed()
    service = await diary(db, "2026-12-18 14:40")
    nap = (await service.got_up()).entry
    assert (nap.is_nap, nap.duration_sec, nap.local_date) == (True, 2400, "2026-12-18")
    assert "😴 8 ч · дневной сон 40 мин" in await service.day_text(date(2026, 12, 18), L10N)
    week = await service.week_text(date(2026, 12, 18), L10N)
    assert "В среднем 8 ч за ночь (1 ночь)" in week  # the nap does not dilute the night


@pytest.mark.parametrize("bed, up, hours", [("2026-03-28 23:00", "2026-03-29 07:00", 7), ("2026-10-24 23:00", "2026-10-25 07:00", 9)])
async def test_dst_night_has_its_real_length(db, bed, up, hours) -> None:
    await (await diary(db, bed, "Europe/Madrid")).went_to_bed()
    entry = (await (await diary(db, up, "Europe/Madrid")).got_up()).entry
    assert entry.duration_sec == hours * 3600


async def test_wake_up_without_bedtime_is_kept_and_completed_later(db) -> None:
    service = await diary(db, "2026-12-18 07:10")
    entry = (await service.got_up()).entry
    assert entry.duration_sec is None and entry.ended_at == entry.occurred_at
    assert "когда лёг — не отмечено" in service.describe(entry, L10N)
    [saved] = await (await diary(db, "2026-12-18 09:00")).add_text("лёг в 23:10")
    assert (saved.status, saved.entry.id, saved.entry.duration_sec) == ("corrected", entry.id, 8 * 3600)


async def test_second_tap_on_bed_asks_instead_of_rewriting(db) -> None:
    first = (await (await diary(db, "2026-12-17 23:00")).went_to_bed()).entry
    later = await diary(db, "2026-12-17 23:30")
    assert (await later.went_to_bed()).status == "already_open"
    assert first.occurred_at == datetime(2026, 12, 17, 20, 0)
    await later.went_to_bed(confirmed=True)
    assert first.occurred_at == datetime(2026, 12, 17, 20, 30) and await count(db) == 1


async def test_second_tap_on_up_adds_nothing(db) -> None:
    await (await diary(db, "2026-12-17 23:00")).went_to_bed()
    await (await diary(db, "2026-12-18 07:00")).got_up()
    saved = await (await diary(db, "2026-12-18 07:05")).got_up()
    assert saved.status == "already_up" and saved.entry.duration_sec == 8 * 3600
    assert await count(db) == 1


async def test_forgotten_wake_up_does_not_make_a_24_hour_sleep(db) -> None:
    old = (await (await diary(db, "2026-12-16 23:00")).went_to_bed()).entry
    new = await (await diary(db, "2026-12-17 23:00")).went_to_bed()
    assert new.status == "new"
    assert (await (await diary(db, "2026-12-18 07:00")).got_up()).entry.id == new.entry.id
    assert old.ended_at is None  # kept, to be completed by hand


async def test_typed_span_corrects_the_tapped_night(db) -> None:
    await (await diary(db, "2026-12-17 23:40")).went_to_bed()
    await (await diary(db, "2026-12-18 07:30")).got_up()
    entry = await add(db, "2026-12-18 09:00", "спал с 23 до 7")
    assert await count(db) == 1  # one night, not two overlapping ones
    assert entry.duration_sec == 8 * 3600


async def test_sleep_times_can_be_fixed_afterwards(db) -> None:
    await (await diary(db, "2026-12-18 00:50")).went_to_bed()
    service = await diary(db, "2026-12-18 08:00")
    entry = (await service.got_up()).entry
    assert await service.set_time(entry, "s", ClockInput(23, 30))  # back over midnight
    assert await service.set_time(entry, "e", ClockInput(7, 10))
    assert (entry.duration_sec, entry.local_date) == (7 * 3600 + 40 * 60, "2026-12-18")
    assert await service.shift_time(entry, "e", -30)
    assert entry.duration_sec == 7 * 3600 + 10 * 60
    assert not await service.set_time(entry, "e", ClockInput(9, 0))  # still ahead
    assert entry.duration_sec == 7 * 3600 + 10 * 60


# --- undo, edit, delete ----------------------------------------------------

async def test_undo_takes_back_wake_up_then_bedtime(db) -> None:
    await (await diary(db, "2026-12-17 23:00")).went_to_bed()
    service = await diary(db, "2026-12-18 07:00")
    await service.got_up()
    assert await service.undo(await service.dao.latest(1)) == "reopened"
    entry = await service.dao.latest(1)
    assert (entry.ended_at, entry.duration_sec, entry.local_date) == (None, None, "2026-12-17")
    assert await service.undo(entry) == "removed"
    assert await service.dao.latest(1) is None


async def test_undo_follows_the_order_of_actions_not_of_times(db) -> None:
    await add(db, "2026-12-18 12:00", "гречка")
    await add(db, "2026-12-18 12:01", "вчера на ужин рыба")
    assert (await HealthDAO(db).latest(1)).title == "на ужин рыба"


async def test_edit_text_keeps_time_and_may_change_type(db) -> None:
    entry = await add(db, "2026-12-18 12:00", "гречка")
    service = await diary(db, "2026-12-18 15:00")
    assert await service.set_text(entry, "жим 62,5 3х8")
    assert (entry.kind, entry.occurred_at) == ("workout", datetime(2026, 12, 18, 9, 0))
    assert [(s.weight_kg, s.sets, s.reps) for s in entry.sets] == [(62.5, 3, 8)]
    assert await service.set_text(entry, "жим 65 5х5")
    await db.commit()
    assert await count(db, HealthExerciseSet) == 1  # old set rows are gone
    assert not await service.set_text(entry, "вода\nгречка")


async def test_unsorted_phrase_gets_its_type(db) -> None:
    service = await diary(db, "2026-12-18 12:00")
    entry = await add(db, "2026-12-18 12:00", "толстолобик")
    assert (entry.kind, entry.raw_text) == ("unsorted", "толстолобик")
    for kind in ("workout", "activity", "water", "sleep", "note", "food"):
        await service.set_kind(entry, kind)
        assert (entry.kind, entry.raw_text, entry.local_date) == (kind, "толстолобик", "2026-12-18")
    assert entry.title == "толстолобик" and entry.ended_at is None


# --- workouts and summaries ------------------------------------------------

async def test_previous_result_and_frequency(db) -> None:
    await add(db, "2026-11-01 19:00", "жим 50 3х8")
    await add(db, "2026-12-11 19:00", "жим 55 3х8")
    await add(db, "2026-12-16 19:00", "жим 57,5 3х8")
    await add(db, "2026-12-16 19:10", "жим 60 1х5")
    await add(db, "2026-12-16 19:20", "присед 80 5х5")
    entry = await add(db, "2026-12-18 19:00", "Жим 60 3х8")
    service = await diary(db, "2026-12-18 19:05")
    context = await service.exercise_context(entry, L10N)
    assert "Прошлый раз (ср 16.12): 57.5 кг 3×8, 60 кг ×5" in context
    assert "За 30 дней: 3 дня" in context
    exercises = await service.exercises_text(L10N)
    assert "Жим — 3 / 4, последний раз пт 18.12: 60 кг 3×8" in exercises
    assert "присед — 1 / 1" in exercises
    assert "Прошлый раз (пт 18.12)" in await service.exercise_lookup("жим", L10N)
    assert await service.exercise_lookup("тяга", L10N) is None


async def test_day_and_week_texts(db) -> None:
    for text in ("стакан воды", "2 стакана воды", "гречка", "прогулка 40 мин", "жим 60 3х8"):
        await add(db, "2026-12-18 12:00", text)
    await add(db, "2026-12-12 12:00", "прогулка 20 мин")
    await add(db, "2026-12-11 12:00", "йога 1 час")  # outside the 7 days
    service = await diary(db, "2026-12-18 20:00")
    day = await service.day_text(date(2026, 12, 18), L10N)
    for part in ("💧 3 стакана", "🍽 1 запись", "🏋️ 1 упражнение", "🚶 40 мин", "12:00 🏋️ жим — 60 кг 3×8"):
        assert part in day
    week = await service.week_text(date(2026, 12, 18), L10N)
    assert "Неделя 12.12–18.12" in week and "прогулка ×2 · 1 ч" in week and "йога" not in week


@pytest.mark.parametrize("lang", ["ru", "en", "es", "pt"])
async def test_texts_fit_telegram_and_render_in_every_language(db, lang) -> None:
    l10n = get_l10n(lang)
    service = await diary(db, "2026-12-18 20:00")
    for i in range(90):
        await service.save((await service.parser.parse_as("workout", f"{'упражнение ' * 30}{i} 60 3х8", service.now_local)))
        await service.add_text("гречка " * 50)
    for text in ("лёг в 23:00", "встал в 7:00", "спал с 13 до 14", "прогулка 40 мин", "вода", "непонятно"):
        await service.add_text(text)
    for text in (
        await service.day_text(date(2026, 12, 18), l10n), await service.week_text(date(2026, 12, 18), l10n),
        await service.exercises_text(l10n), await service.today_brief(l10n),
    ):
        assert len(text) <= 4096
        assert "{" not in text


# --- other people's and the user's own data --------------------------------

async def test_records_are_scoped_to_their_user(db) -> None:
    entry = await add(db, "2026-12-18 12:00", "гречка")
    assert await HealthDAO(db).get_owned(entry.id, 2) is None
    assert await HealthDAO(db).latest(2) is None


async def test_export_contains_the_diary(db) -> None:
    await add(db, "2026-12-18 12:00", "жим 60 3х8")
    entries = await HealthDAO(db).all_for_user(1)
    user = await db.get(User, 1)
    payload = json.loads(json.dumps(build_data_export(user, [], [], entries), ensure_ascii=False))
    [row] = payload["health_entries"]
    assert (row["kind"], row["raw_text"], row["local_date"]) == ("workout", "жим 60 3х8", "2026-12-18")
    assert row["sets"] == [{"weight_kg": 60.0, "sets": 3, "reps": 8}]
    assert "health_entries" not in build_data_export(user, [], [])


def test_export_covers_every_column() -> None:
    exported = set(export_entries([HealthEntry(id=1, kind="food", raw_text="", sets=[])])[0])
    columns = {c.name for c in HealthEntry.__table__.columns}
    internal = {"user_id", "title_key", "acted_at", "amount"}  # amount is exported as "glasses"
    assert columns - internal <= exported


async def test_clear_all_deletes_the_diary_of_that_user_only(db) -> None:
    await add(db, "2026-12-18 12:00", "жим 60 3х8")
    db.add(User(id=2, timezone=TZ))
    await db.flush()
    db.add(HealthEntry(user_id=2, kind="food", occurred_at=datetime(2026, 12, 18), local_date="2026-12-18", sets=[]))
    await db.commit()
    await UserDataService(ReminderDAO(db), HabitEventDAO(db)).reset(await db.get(User, 1))
    assert await count(db) == 1 and await count(db, HealthExerciseSet) == 0
    assert not await HealthDAO(db).has_entries(1) and await HealthDAO(db).has_entries(2)


# --- backup.sh / verify_backup.sh ------------------------------------------

def _run(script: str, *args) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(SCRIPTS / script), *map(str, args)], capture_output=True, text=True)


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("gunzip") is None, reason="needs bash and gzip")
async def test_backup_contains_and_restores_the_diary(db, tmp_path) -> None:
    """The real scripts against the live WAL database, then a restore."""
    entry = await add(db, "2026-12-18 12:00", "жим 62,5 3х8")
    await (await diary(db, "2026-12-17 23:40")).went_to_bed()
    await db.commit()

    backups = tmp_path / "backups"
    made = _run("backup.sh", tmp_path, backups)
    assert made.returncode == 0, made.stderr
    verified = _run("verify_backup.sh", backups)
    assert verified.returncode == 0, verified.stderr
    assert "health_entries: 2 row(s)" in verified.stdout and "health_exercise_sets: 1 row(s)" in verified.stdout
    for table in (t for t in Base.metadata.tables if t.startswith("health_")):
        assert f"{table}: " in verified.stdout, table  # a new table must be added to the script

    [archive] = backups.glob("porabot-*.db.gz")
    restored = tmp_path / "restored.db"
    restored.write_bytes(gzip.decompress(archive.read_bytes()))
    engine = create_engine(f"sqlite+aiosqlite:///{restored}")
    await init_db(engine)  # what the bot itself does on start
    async with create_session_maker(engine)() as session:
        back = await HealthDAO(session).get_owned(entry.id, 1)
        assert export_entries([back]) == export_entries([entry])
        assert len(await HealthDAO(session).all_for_user(1)) == 2
    await engine.dispose()


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("gunzip") is None, reason="needs bash and gzip")
def test_verify_accepts_a_backup_made_before_the_diary_existed(tmp_path) -> None:
    """The deploy runs the NEW verify script on a backup of the OLD schema;
    failing here would block the very deploy that creates the tables."""
    backups = tmp_path / "backups"
    backups.mkdir()
    old = tmp_path / "old.db"
    with sqlite3.connect(old) as conn:
        for table in ("users", "reminders", "habit_events", "payments"):
            conn.execute(f"CREATE TABLE {table} (id INTEGER)")
    conn.close()
    (backups / "porabot-20261218T000000Z.db.gz").write_bytes(gzip.compress(old.read_bytes()))
    result = _run("verify_backup.sh", backups)
    assert result.returncode == 0, result.stderr
    assert "no health_entries table yet" in result.stdout


def test_now_is_normalized_to_naive_utc() -> None:
    user = User(id=1, timezone=TZ)
    service = HealthDiaryService(None, user, now_utc=datetime(2026, 12, 18, 9, 0, tzinfo=timezone(timedelta(hours=3))))
    assert service.now == datetime(2026, 12, 18, 6, 0)
