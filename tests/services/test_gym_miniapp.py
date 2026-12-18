"""The owner's gym screen (Mini App): its JSON API under /api/miniapp/gym/*,
the same records as the walk through the program in the chat, and the
owner-only web side (MINI_APP_OWNER_ONLY). Made-up program only."""

import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

from bot.config import config
from bot.database.dao.health import HealthDAO
from bot.database.dao.user import UserDAO
from bot.database.engine import create_engine, create_session_maker, init_db
from bot.database.models import HealthEntry, HealthProgramPart, HealthWorkout, User
from bot.keyboards import health as health_kb
from bot.keyboards import inline as inline_module
from bot.lexicon import get_l10n
from bot.services.health_access import gym_screen_url, mini_app_url, web_open_to
from bot.services.health_diary import HealthDiaryService, format_sets
from bot.services.health_gym import GymService, technique_id
from bot.services.health_products import parse_part
from bot.services.webserver import create_app

BOT_TOKEN = "123456:AAFake-Bot-Token-For-Tests"
OWNER, STRANGER = 777, 888
L10N = get_l10n("ru")


def _init_data(user_id: int) -> str:
    fields = {
        "user": json.dumps({"id": user_id, "first_name": "Test"}, separators=(",", ":")),
        "auth_date": str(int(time.time())),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def _as(user_id: int) -> dict:
    return {"X-Telegram-Init-Data": _init_data(user_id)}


@pytest.fixture
async def pool(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_ID", OWNER)
    monkeypatch.setattr(config, "MINI_APP_OWNER_ONLY", True)
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/porabot.db")
    await init_db(engine)
    maker = create_session_maker(engine)
    async with maker() as session:
        session.add_all([
            User(id=OWNER, timezone="UTC", language="ru"), User(id=STRANGER, timezone="UTC", language="en"),
        ])
        await session.flush()
        session.add(HealthProgramPart(
            user_id=OWNER, position=0, title="День А", note="",
            exercises=parse_part("Жим узким хватом в Смите — 3×12\nПодъём на перекладине — 2×10, свой вес"),
        ))
        await session.commit()
    yield maker
    await engine.dispose()


@pytest.fixture
async def bot():
    return AsyncMock()


@pytest.fixture
async def client(pool, bot):
    test_client = TestClient(TestServer(create_app(pool, bot_token=BOT_TOKEN, bot=bot)))
    await test_client.start_server()
    yield test_client
    await test_client.close()


async def _json(resp, status: int = 200) -> dict:
    assert resp.status == status, await resp.text()
    return await resp.json()


# --- technique pages --------------------------------------------------------

@pytest.mark.parametrize("title, expected", [
    ("Жим узким хватом в Смите", "smith"),
    ("  жим  узким хватом в смите ", "smith"),
    ("Тяга горизонтального блока (прямая, обратный хват)", "row"),
    ("Пресс", "crunch"),
    ("Жим", None),  # no guessing: a part of a title is not the title
    ("Пресс на мяче", None),
])
def test_technique_id_is_looked_up_by_exact_title(title, expected) -> None:
    assert technique_id(title) == expected


# --- API --------------------------------------------------------------------

async def test_state_lists_the_program_with_plan_and_technique(client) -> None:
    data = await _json(await client.get("/api/miniapp/gym", headers=_as(OWNER)))
    assert data["language"] == "ru" and data["workout"] is None
    [part] = data["parts"]
    assert part["title"] == "День А" and part["last"] is None
    first, second = part["exercises"]
    assert (first["plan"], first["technique"], first["bodyweight"]) == ("3×12", "smith", False)
    assert (second["technique"], second["bodyweight"]) == (None, True)
    assert first["previous"] == L10N["health_first_time"]


async def test_workout_from_the_screen_is_the_same_record_as_in_the_chat(client, pool, bot) -> None:
    part_id = (await _json(await client.get("/api/miniapp/gym", headers=_as(OWNER))))["parts"][0]["id"]
    data = await _json(await client.post("/api/miniapp/gym/start", json={"part_id": part_id}, headers=_as(OWNER)))
    workout = data["workout"]
    assert workout["part_id"] == part_id
    press, pull = workout["items"]

    for weight, reps in ((50, 12), (52.5, 10), (52.5, 9)):
        data = await _json(await client.post(
            "/api/miniapp/gym/set", json={"item_id": press["id"], "weight": weight, "reps": reps},
            headers=_as(OWNER),
        ))
    await _json(await client.post(
        "/api/miniapp/gym/set", json={"item_id": pull["id"], "weight": -20, "reps": 8}, headers=_as(OWNER)
    ))
    data = await _json(await client.post("/api/miniapp/gym/undo", json={"item_id": press["id"]}, headers=_as(OWNER)))
    assert data["workout"]["items"][0]["sets"] == [{"weight": 50.0, "reps": 12}, {"weight": 52.5, "reps": 10}]

    # A second Start of the part that is on keeps what is recorded.
    data = await _json(await client.post("/api/miniapp/gym/start", json={"part_id": part_id}, headers=_as(OWNER)))
    assert len(data["workout"]["items"][0]["sets"]) == 2

    data = await _json(await client.post("/api/miniapp/gym/finish", json={}, headers=_as(OWNER)))
    assert data["workout"] is None
    assert data["summary"].startswith("🏁 День А")
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args == (OWNER, data["summary"])

    async with pool() as session:
        entries = (await session.execute(select(HealthEntry).order_by(HealthEntry.id))).scalars().all()
        assert [(e.kind, e.title, e.title_key) for e in entries] == [
            ("workout", "Жим узким хватом в Смите", "жим узким хватом в смите"),
            ("workout", "Подъём на перекладине", "подъем на перекладине"),
        ]
        assert format_sets(entries[0].sets, L10N) == "50 кг ×12, 52.5 кг ×10"
        assert format_sets(entries[1].sets, L10N) == L10N["health_assist"].format(weight="20 кг") + " ×8"
        [workout] = (await session.execute(select(HealthWorkout))).scalars().all()
        assert workout.finished_at is not None
        assert [i.entry_id for i in workout.items] == [entries[0].id, entries[1].id]

        # The chat sees it as "last time" the next day, like a typed workout.
        user = await UserDAO(session).get_by_id(OWNER)
        tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
        gym = GymService(HealthDiaryService(HealthDAO(session), user, now_utc=tomorrow))
        workout_next = await gym.start((await gym.program())[0])
        assert format_sets((await gym.previous(workout_next.items[0]))[0].sets, L10N) == "50 кг ×12, 52.5 кг ×10"


async def test_marking_the_last_planned_set_moves_the_chat_on(client, pool) -> None:
    part_id = (await _json(await client.get("/api/miniapp/gym", headers=_as(OWNER))))["parts"][0]["id"]
    data = await _json(await client.post("/api/miniapp/gym/start", json={"part_id": part_id}, headers=_as(OWNER)))
    pull = data["workout"]["items"][1]
    for _ in range(2):
        await _json(await client.post(
            "/api/miniapp/gym/set", json={"item_id": pull["id"], "weight": None, "reps": 10}, headers=_as(OWNER)
        ))
    async with pool() as session:
        [workout] = (await session.execute(select(HealthWorkout))).scalars().all()
        assert workout.current == 0  # back to the exercise still waiting


@pytest.mark.parametrize("body", [
    {"item_id": "x", "weight": 10, "reps": 5},
    {"item_id": 1, "weight": 10, "reps": 0},
    {"item_id": 1, "weight": 5000, "reps": 5},
    {"item_id": 1, "weight": True, "reps": 5},
    ["not", "an", "object"],
])
async def test_bad_set_is_refused(client, body) -> None:
    await _json(await client.post("/api/miniapp/gym/set", json=body, headers=_as(OWNER)), 400)


async def test_exercise_of_an_ended_workout_is_gone(client) -> None:
    part_id = (await _json(await client.get("/api/miniapp/gym", headers=_as(OWNER))))["parts"][0]["id"]
    data = await _json(await client.post("/api/miniapp/gym/start", json={"part_id": part_id}, headers=_as(OWNER)))
    item_id = data["workout"]["items"][0]["id"]
    await _json(await client.post("/api/miniapp/gym/finish", json={}, headers=_as(OWNER)))
    await _json(await client.post(
        "/api/miniapp/gym/set", json={"item_id": item_id, "weight": 10, "reps": 5}, headers=_as(OWNER)
    ), 409)
    await _json(await client.post("/api/miniapp/gym/finish", json={}, headers=_as(OWNER)), 409)


# --- owner only -------------------------------------------------------------

@pytest.mark.parametrize("method, path", [
    ("get", "/api/miniapp/gym"), ("post", "/api/miniapp/gym/start"), ("post", "/api/miniapp/gym/set"),
    ("post", "/api/miniapp/gym/undo"), ("post", "/api/miniapp/gym/finish"),
])
async def test_gym_api_is_the_owners_only(client, monkeypatch, method, path) -> None:
    monkeypatch.setattr(config, "MINI_APP_OWNER_ONLY", False)  # the gym stays the owner's anyway
    resp = await getattr(client, method)(path, json={"part_id": 1}, headers=_as(STRANGER))
    assert resp.status == 404
    resp = await getattr(client, method)(path, json={"part_id": 1})
    assert resp.status == 401


@pytest.mark.parametrize("path", ["/api/miniapp/profile", "/api/miniapp/scores", "/api/miniapp/heatmap"])
async def test_habit_stats_answer_the_owner_only_by_default(client, monkeypatch, path) -> None:
    assert (await client.get(path, headers=_as(STRANGER))).status == 403
    assert (await client.get(path, headers=_as(OWNER))).status == 200
    monkeypatch.setattr(config, "MINI_APP_OWNER_ONLY", False)
    assert (await client.get(path, headers=_as(STRANGER))).status == 200


async def test_calendar_feed_answers_the_owner_only_by_default(client, pool, monkeypatch) -> None:
    async with pool() as session:
        tokens = {uid: await UserDAO(session).ensure_ics_feed_token(uid) for uid in (OWNER, STRANGER)}
        await session.commit()
    assert (await client.get(f"/ics/{tokens[OWNER]}.ics")).status == 200
    assert (await client.get(f"/ics/{tokens[STRANGER]}.ics")).status == 404
    monkeypatch.setattr(config, "MINI_APP_OWNER_ONLY", False)
    assert (await client.get(f"/ics/{tokens[STRANGER]}.ics")).status == 200


def test_gym_page_and_script_are_served() -> None:
    from bot.services.webserver import _MINIAPP_STATIC_FILES

    assert {"gym.html", "gym.js"} <= set(_MINIAPP_STATIC_FILES)


async def test_gym_page_route(client) -> None:
    resp = await client.get("/miniapp/gym")
    assert resp.status == 200 and "gym.js" in await resp.text()
    assert (await client.get("/miniapp/gym.js")).status == 200


# --- buttons ----------------------------------------------------------------

def _buttons(markup) -> list:
    return [b for row in markup.inline_keyboard for b in row]


@pytest.fixture
def web_on(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_ID", OWNER)
    monkeypatch.setattr(config, "MINI_APP_OWNER_ONLY", True)
    monkeypatch.setattr(config, "WEB_SERVER_ENABLED", True)
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "https://bot.example.com")
    monkeypatch.setattr(config, "MINI_APP_URL", "https://bot.example.com/miniapp")


def test_web_side_is_the_owners_by_default(web_on, monkeypatch) -> None:
    assert web_open_to(OWNER) and not web_open_to(STRANGER) and not web_open_to(None)
    assert mini_app_url(OWNER) == "https://bot.example.com/miniapp" and mini_app_url(STRANGER) == ""
    owner = [b.text for b in _buttons(inline_module.get_data_group_keyboard(L10N, OWNER))]
    stranger = [b.text for b in _buttons(inline_module.get_data_group_keyboard(L10N, STRANGER))]
    assert L10N["btn_open_mini_app"] in owner and L10N["btn_ics_feed"] in owner
    assert L10N["btn_open_mini_app"] not in stranger and L10N["btn_ics_feed"] not in stranger
    monkeypatch.setattr(config, "MINI_APP_OWNER_ONLY", False)
    stranger = [b.text for b in _buttons(inline_module.get_data_group_keyboard(L10N, STRANGER))]
    assert L10N["btn_open_mini_app"] in stranger and L10N["btn_ics_feed"] in stranger


def test_gym_screen_button_next_to_the_gym_in_the_diary(web_on, monkeypatch) -> None:
    assert gym_screen_url(OWNER) == "https://bot.example.com/miniapp/gym"
    assert gym_screen_url(STRANGER) == ""
    monkeypatch.setattr(config, "MINI_APP_URL", "https://bot.example.com/miniapp/?v=2")
    assert gym_screen_url(OWNER) == "https://bot.example.com/miniapp/gym?v=2"

    home = health_kb.home_keyboard(L10N, writing=False, gym_url=gym_screen_url(OWNER))
    row = next(r for r in home.inline_keyboard if r[0].callback_data == "hd:gym")
    assert row[1].text == L10N["health_btn_gym_screen"]
    assert row[1].web_app.url == "https://bot.example.com/miniapp/gym?v=2"
    plain = health_kb.home_keyboard(L10N, writing=False)
    assert all(b.web_app is None for b in _buttons(plain))
    assert {b.callback_data for b in _buttons(home)} == {b.callback_data for b in _buttons(plain)} | {None}

    menu = health_kb.gym_menu_keyboard([], None, L10N, can_add=True, gym_url=gym_screen_url(OWNER))
    assert menu.inline_keyboard[0][0].web_app.url.endswith("/miniapp/gym?v=2")


def test_no_gym_screen_without_a_mini_app_url(web_on, monkeypatch) -> None:
    monkeypatch.setattr(config, "MINI_APP_URL", "")
    assert gym_screen_url(OWNER) == ""
