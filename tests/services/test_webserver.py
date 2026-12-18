"""4.4/4.6: aiohttp routes (bot/services/webserver.py) — uses aiohttp's own
test client (aiohttp.test_utils) rather than hand-rolled HTTP mocking."""

import hashlib
import hmac
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.database import models  # noqa: F401
from bot.database.dao.reminder import ReminderDAO
from bot.database.dao.user import UserDAO
from bot.database.engine import Base
from bot.database.models import User
from bot.services.webserver import HTTP_RATE_LIMITER_KEY, HttpRateLimiter, create_app, start_web_server

BOT_TOKEN = "123456:AAFake-Bot-Token-For-Tests"


def _signed_init_data(user_id: int, bot_token: str = BOT_TOKEN) -> str:
    fields = {
        "user": json.dumps({"id": user_id, "first_name": "Test"}, separators=(",", ":")),
        "auth_date": str(int(time.time())),
    }
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


@pytest.fixture
async def session_pool():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    yield maker
    await engine.dispose()


@pytest.fixture
async def client(session_pool):
    app = create_app(session_pool, bot_token=BOT_TOKEN)
    server = TestServer(app)
    test_client = TestClient(server)
    await test_client.start_server()
    yield test_client
    await test_client.close()


async def test_healthz_returns_ok(client) -> None:
    resp = await client.get("/healthz")
    assert resp.status == 200
    assert await resp.text() == "ok"


async def test_ics_feed_unknown_token_returns_404(client) -> None:
    resp = await client.get("/ics/nonexistent-token.ics")
    assert resp.status == 404


async def test_calendar_access_log_masks_request_target(caplog) -> None:
    with patch("bot.services.webserver.web.TCPSite") as site:
        site.return_value.start = AsyncMock()
        runner = await start_web_server(create_app(None), "127.0.0.1", 0)
    try:
        access_logger = runner.server().access_logger
        with caplog.at_level(logging.INFO, logger="aiohttp.access"):
            for path in ("/ics/calendar-secret.ics?copy=calendar-secret", "/%69cs/calendar-secret.ics"):
                access_logger.log(
                    make_mocked_request("GET", path, headers={"Referer": path}),
                    web.Response(status=404),
                    0.01,
                )
            access_logger.log(make_mocked_request("GET", "/healthz"), web.Response(), 0.01)

        *calendar_logs, health_log = [record for record in caplog.records if record.name == "aiohttp.access"]
        assert len(calendar_logs) == 2
        assert all("/ics/[redacted].ics" in record.getMessage() for record in calendar_logs)
        assert all("calendar-secret" not in str(vars(record)) for record in calendar_logs)
        assert "GET /healthz HTTP/1.1" in health_log.getMessage()
    finally:
        await runner.cleanup()


async def test_ics_feed_valid_token_returns_calendar(session_pool, client) -> None:
    async with session_pool() as session:
        session.add(User(id=1, username="u", timezone="UTC"))
        await session.flush()
        user_dao = UserDAO(session)
        token = await user_dao.ensure_ics_feed_token(1)

        reminder_dao = ReminderDAO(session)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        await reminder_dao.create_reminder(user_id=1, text="Buy milk", execution_time=now + timedelta(hours=1))
        await session.commit()

    resp = await client.get(f"/ics/{token}.ics")
    assert resp.status == 200
    assert resp.content_type == "text/calendar"
    body = await resp.text()
    assert "BEGIN:VCALENDAR" in body
    assert "SUMMARY:Buy milk" in body


async def test_ics_feed_regenerated_token_invalidates_old_link(session_pool, client) -> None:
    async with session_pool() as session:
        session.add(User(id=1, username="u", timezone="UTC"))
        await session.flush()
        user_dao = UserDAO(session)
        old_token = await user_dao.ensure_ics_feed_token(1)
        new_token = await user_dao.regenerate_ics_feed_token(1)
        await session.commit()

    assert old_token != new_token
    old_resp = await client.get(f"/ics/{old_token}.ics")
    assert old_resp.status == 404
    new_resp = await client.get(f"/ics/{new_token}.ics")
    assert new_resp.status == 200


# ---------------------------------------------------------------------------
# 4.6: Mini App static frontend + JSON API
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("method", "path", "init_data", "limit", "status"),
    [
        ("GET", "/api/miniapp/scores", True, 30, 200),
        ("HEAD", "/api/miniapp/scores", True, 30, 200),
        ("GET", "/api/miniapp/profile", False, 30, 401),
        ("GET", "/api/miniapp/heatmap", True, 30, 404),
        ("GET", "/api/miniapp/missing", True, 30, 404),
        ("GET", "/api/miniapp/scores", True, 0, 429),
        ("GET", "/healthz", False, 30, 200),
    ],
)
async def test_miniapp_cache_headers(session_pool, method, path, init_data, limit, status) -> None:
    app = create_app(session_pool, bot_token=BOT_TOKEN)
    app[HTTP_RATE_LIMITER_KEY] = HttpRateLimiter(max_requests=limit)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        headers = {"X-Telegram-Init-Data": _signed_init_data(1)} if init_data else {}
        request = make_mocked_request(method, path, headers=headers, app=app)
        try:
            response = await runner.server.request_handler(request)
        except web.HTTPException as error:
            response = error
        await response.prepare(request)

        assert response.status == status
        if path.startswith("/api/miniapp/"):
            assert response.headers["Cache-Control"] == "no-store"
            assert "X-Telegram-Init-Data" in ",".join(response.headers.getall("Vary", []))
        else:
            assert "Cache-Control" not in response.headers
            assert "Vary" not in response.headers
    finally:
        await runner.cleanup()


async def test_miniapp_index_serves_html(client) -> None:
    resp = await client.get("/miniapp")
    assert resp.status == 200
    assert "text/html" in resp.content_type
    body = await resp.text()
    assert "<title>Porabot</title>" in body


async def test_miniapp_static_assets_served_with_correct_content_type(client) -> None:
    js_resp = await client.get("/miniapp/app.js")
    assert js_resp.status == 200
    assert "javascript" in js_resp.content_type

    css_resp = await client.get("/miniapp/style.css")
    assert css_resp.status == 200
    assert "css" in css_resp.content_type


async def test_miniapp_scores_rejects_missing_init_data(client) -> None:
    resp = await client.get("/api/miniapp/scores")
    assert resp.status == 401


async def test_miniapp_scores_rejects_invalid_init_data(client) -> None:
    resp = await client.get("/api/miniapp/scores", headers={"X-Telegram-Init-Data": "garbage"})
    assert resp.status == 401


async def test_miniapp_scores_returns_active_habits_for_authenticated_user(session_pool, client) -> None:
    async with session_pool() as session:
        session.add(User(id=7, username="u", timezone="UTC"))
        await session.flush()
        reminder_dao = ReminderDAO(session)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        habit = await reminder_dao.create_reminder(
            user_id=7, text="Meditate", execution_time=now + timedelta(hours=1),
            is_habit=True, is_recurring=True, rrule_string="FREQ=DAILY",
        )
        await session.commit()
        habit_id = habit.id

    init_data = _signed_init_data(7)
    resp = await client.get("/api/miniapp/scores", headers={"X-Telegram-Init-Data": init_data})
    assert resp.status == 200
    payload = await resp.json()
    assert payload["habits"] == [
        {"id": habit_id, "text": "Meditate", "score": 0, "history_count": 0, "done_count": 0, "missed_count": 0, "not_today_count": 0, "missed_only_count": 0, "streak_current": 0, "streak_best": 0}
    ]


async def test_miniapp_profile_rejects_missing_init_data(client) -> None:
    resp = await client.get("/api/miniapp/profile")
    assert resp.status == 401


async def test_miniapp_profile_returns_the_bot_profile_language(session_pool, client) -> None:
    """Step 10 (2026-09-26 audit remediation): the Mini App's language
    toggle follows the bot PROFILE's language (User.language, set via
    /language) — not Telegram client's own locale, which initData also
    carries but is a different, unrelated setting this endpoint must not
    be confused with."""
    async with session_pool() as session:
        session.add(User(id=9, username="u", timezone="UTC", language="ru"))
        await session.flush()
        await session.commit()

    init_data = _signed_init_data(9)
    resp = await client.get("/api/miniapp/profile", headers={"X-Telegram-Init-Data": init_data})
    assert resp.status == 200
    payload = await resp.json()
    assert payload == {"language": "ru"}


async def test_miniapp_profile_defaults_when_user_has_no_language_set(session_pool, client) -> None:
    async with session_pool() as session:
        session.add(User(id=10, username="u", timezone="UTC"))
        await session.flush()
        await session.commit()

    init_data = _signed_init_data(10)
    resp = await client.get("/api/miniapp/profile", headers={"X-Telegram-Init-Data": init_data})
    assert resp.status == 200
    payload = await resp.json()
    assert payload == {"language": "ru"}  # DEFAULT_LANG


async def test_miniapp_heatmap_rejects_missing_init_data(client) -> None:
    resp = await client.get("/api/miniapp/heatmap")
    assert resp.status == 401


async def test_miniapp_heatmap_returns_day_range_for_authenticated_user(session_pool, client) -> None:
    async with session_pool() as session:
        session.add(User(id=8, username="u", timezone="UTC"))
        await session.flush()
        await session.commit()

    init_data = _signed_init_data(8)
    resp = await client.get("/api/miniapp/heatmap?days=7", headers={"X-Telegram-Init-Data": init_data})
    assert resp.status == 200
    payload = await resp.json()
    assert len(payload["days"]) == 7


@pytest.fixture(autouse=True)
def _web_open_to_everyone(monkeypatch):
    """These checks are about the feature itself; MINI_APP_OWNER_ONLY (on by
    default) is covered in test_gym_miniapp.py."""
    from bot.config import config

    monkeypatch.setattr(config, "MINI_APP_OWNER_ONLY", False)
