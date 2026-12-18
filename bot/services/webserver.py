"""4.4/4.6: aiohttp HTTP server run as an asyncio task alongside the bot's
long-polling loop (bot/__main__.py) — the bot has never had an HTTP surface
before this. One aiohttp.web.Application, one server task, shared by:

  - 4.4: GET /ics/<token>.ics — a user's read-only calendar feed.
  - 4.6: GET /miniapp/*        — Mini App static frontend.
        GET /api/miniapp/*    — Mini App JSON endpoints, authenticated via
                                 Telegram's initData HMAC scheme.
  - GET/POST /api/miniapp/gym/* — the owner's gym screen (miniapp/gym).

MINI_APP_OWNER_ONLY (default on): the feed and the API answer the owner
(ADMIN_ID) only; the gym screen is the owner's in any case.

aiohttp is already a transitive dependency via aiogram — no new package.
Deliberately NOT deployed publicly by this change: no domain, no TLS, no
reverse proxy. See bot/config.py's PUBLIC_BASE_URL/MINI_APP_URL for what a
human still has to set up before any of this is reachable from the
internet.
"""

import logging
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import pytz
from aiogram import Bot
from aiohttp import hdrs, web
from aiohttp.abc import AbstractAccessLogger
from aiohttp.web_log import AccessLogger
from sqlalchemy.ext.asyncio import async_sessionmaker

from bot.database.dao.habit_event import HabitEventDAO
from bot.database.dao.health import HealthDAO
from bot.database.dao.reminder import ReminderDAO
from bot.database.dao.user import UserDAO
from bot.keyboards.health import home_only_keyboard
from bot.lexicon import DEFAULT_LANG, get_l10n
from bot.services.habit_reports import compute_habit_score
from bot.services.health_access import is_health_owner, web_open_to
from bot.services.health_diary import HealthDiaryService
from bot.services.health_gym import GymService, screen_state
from bot.services.ics_feed import build_ics_calendar
from bot.services.miniapp import build_heatmap_payload, build_scores_payload, validate_init_data
from bot.utils.timezone import resolve_timezone

logger = logging.getLogger(__name__)

# 3.6: typed AppKeys, not plain string subscripts — aiohttp's own
# recommendation (a bare app["x"] raises NotAppKeyWarning). Public (no
# leading underscore) since tests that need to override create_app's
# defaults (e.g. installing a tighter HttpRateLimiter) have to key on the
# exact same AppKey OBJECT, not just a string that happens to read the
# same — AppKey identity, not its label, is what app[...] actually indexes
# by, so a test still using a plain "http_rate_limiter" string would write
# to an entirely different, orphaned slot instead of the one every read
# site below actually looks at.
SESSION_POOL_KEY: web.AppKey[async_sessionmaker] = web.AppKey("session_pool", async_sessionmaker)
BOT_TOKEN_KEY: web.AppKey[str] = web.AppKey("bot_token", str)
TRUSTED_PROXY_KEY: web.AppKey[bool] = web.AppKey("trusted_proxy", bool)
# The bot itself, for the gym screen's summary in the chat; None in tests
# and wherever the server runs without one — then no summary is sent.
BOT_KEY: web.AppKey[Optional[Bot]] = web.AppKey("bot", Bot)

_WEBAPP_DIR = Path(__file__).resolve().parent.parent / "webapp"
_MINIAPP_API_PREFIX = "/api/miniapp/"
_MINIAPP_INIT_DATA_HEADER = "X-Telegram-Init-Data"
_MINIAPP_HEATMAP_DEFAULT_DAYS = 90
_MINIAPP_HEATMAP_MAX_DAYS = 365


class _CalendarAccessLogger(AbstractAccessLogger):
    def __init__(self, logger: logging.Logger, log_format: str) -> None:
        super().__init__(logger, log_format)
        self._default = AccessLogger(logger, log_format)
        self._calendar = AccessLogger(logger, '%a %t "/ics/[redacted].ics" %s %b')

    @property
    def enabled(self) -> bool:
        return self._default.enabled

    def log(self, request: web.BaseRequest | None, response: web.StreamResponse, time: float) -> None:
        access_log = self._calendar if request is not None and request.path.startswith("/ics/") else self._default
        access_log.log(request, response, time)


# ---------------------------------------------------------------------------
# 3.1: IP-based rate limit for unauthenticated HTTP routes
# ---------------------------------------------------------------------------
# /ics/<token>.ics and /api/miniapp/* touch the DB (or, for miniapp, at
# least run initData HMAC validation) on every request, including ones
# with a wrong/missing token — unauthenticated traffic could otherwise load
# the DB directly. Same sliding-window-with-cleanup shape as
# bot/middlewares/rate_limit.py's RateLimitMiddleware (per-key deque of
# monotonic timestamps): cleanup_expired() actually drops entries for keys
# that have gone quiet, not just trims their deque — a version of this
# exact mechanism that only trimmed and never dropped leaked memory forever
# and was fixed once already for the Telegram-update rate limiter.
_RATE_LIMITED_PREFIXES = ("/ics/", _MINIAPP_API_PREFIX)


class HttpRateLimiter:
    def __init__(self, max_requests: int = 30, window_seconds: float = 10.0) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        hits = self._hits[key]
        while hits and now - hits[0] > self.window_seconds:
            hits.popleft()
        if len(hits) >= self.max_requests:
            return False
        hits.append(now)
        return True

    def cleanup_expired(self) -> None:
        now = time.monotonic()
        stale_keys = []
        for key, hits in self._hits.items():
            while hits and now - hits[0] > self.window_seconds:
                hits.popleft()
            if not hits:
                stale_keys.append(key)
        for key in stale_keys:
            del self._hits[key]


HTTP_RATE_LIMITER_KEY: web.AppKey[HttpRateLimiter] = web.AppKey("http_rate_limiter", HttpRateLimiter)


def _rate_limit_key(request: web.Request) -> str:
    """3.1: request.remote is the raw TCP peer address — behind a reverse
    proxy (the normal deployment: see config.PUBLIC_BASE_URL's docstring),
    that's always the proxy itself, so every real visitor shares one rate
    limit key. Only trust the client-supplied X-Forwarded-For header when
    this deployment's own config says the proxy in front of it is trusted
    to set it correctly — otherwise any client could just claim to BE any
    IP and dodge the limit entirely, or frame another IP for it.

    A-15: the trusted proxy APPENDS the real peer address to whatever
    X-Forwarded-For chain the client already sent, per nginx/Caddy's
    normal `proxy_add_x_forwarded_for` behavior — a client sitting in
    front of that proxy fully controls every entry except the LAST one.
    Trusting the FIRST entry (this function's previous behavior) let any
    client defeat the rate limit outright by sending a fresh random
    X-Forwarded-For value on every request. Only the proxy's own,
    appended, last entry is actually trustworthy.
    """
    if request.app.get(TRUSTED_PROXY_KEY) and "X-Forwarded-For" in request.headers:
        chain = [part.strip() for part in request.headers["X-Forwarded-For"].split(",") if part.strip()]
        if chain:
            return chain[-1]
    return request.remote or "unknown"


@web.middleware
async def _http_rate_limit_middleware(request: web.Request, handler):
    if request.path.startswith(_RATE_LIMITED_PREFIXES):
        limiter: HttpRateLimiter = request.app[HTTP_RATE_LIMITER_KEY]
        key = _rate_limit_key(request)
        if not limiter.allow(key):
            return web.json_response({"error": "rate_limited"}, status=429)
    return await handler(request)


async def handle_healthz(request: web.Request) -> web.Response:
    return web.Response(text="ok")


async def handle_ics_feed(request: web.Request) -> web.Response:
    """GET /ics/{token}.ics — the token IS the auth: anyone holding a valid,
    non-revoked feed token can read that one user's calendar, same trust
    model as a Google/Apple Calendar "secret address" subscription link."""
    token = request.match_info.get("token", "")
    session_pool = request.app[SESSION_POOL_KEY]
    async with session_pool() as session:
        user_dao = UserDAO(session)
        user = await user_dao.get_by_ics_feed_token(token)
        if user is None or not web_open_to(user.id):
            return web.Response(status=404, text="Not found")

        reminder_dao = ReminderDAO(session)
        reminders = await reminder_dao.get_active_for_ics(user.id)
        ics_text = build_ics_calendar(user, reminders)

    return web.Response(
        text=ics_text,
        content_type="text/calendar",
        charset="utf-8",
        headers={"Content-Disposition": "inline; filename=porabot.ics"},
    )


# ---------------------------------------------------------------------------
# 4.6: Mini App — static frontend
# ---------------------------------------------------------------------------
# Hand-registered per file (not aiohttp's add_static) since there are only
# three and this keeps content-type + 404 behavior explicit and easy to
# test, no directory-traversal surface to think about.

_MINIAPP_STATIC_FILES = {
    "index.html": "text/html",
    "app.js": "application/javascript",
    "style.css": "text/css",
    "gym.html": "text/html",
    "gym.js": "application/javascript",
}


def _make_static_handler(filename: str, content_type: str):
    async def handler(request: web.Request) -> web.Response:
        path = _WEBAPP_DIR / filename
        try:
            body = path.read_text(encoding="utf-8")
        except OSError:
            return web.Response(status=404, text="Not found")
        return web.Response(text=body, content_type=content_type, charset="utf-8")

    return handler


# ---------------------------------------------------------------------------
# 4.6: Mini App — JSON API, authenticated via Telegram initData
# ---------------------------------------------------------------------------

async def _set_miniapp_cache_headers(request: web.Request, response: web.StreamResponse) -> None:
    if not request.path.startswith(_MINIAPP_API_PREFIX):
        return
    response.headers[hdrs.CACHE_CONTROL] = "no-store"
    vary_fields = {
        field.strip().lower()
        for value in response.headers.getall(hdrs.VARY, [])
        for field in value.split(",")
    }
    if "*" not in vary_fields and _MINIAPP_INIT_DATA_HEADER.lower() not in vary_fields:
        response.headers.add(hdrs.VARY, _MINIAPP_INIT_DATA_HEADER)


async def _authenticate_miniapp_request(request: web.Request, bot_token: str) -> Optional[int]:
    """Return the validated Telegram user id for this request, or None.

    initData travels in the X-Telegram-Init-Data header (this API's own
    contract, set by bot/webapp/app.js) — never trust a user id from the
    query string or a request body, only the id embedded in initData whose
    HMAC signature checks out against the bot's own token.
    """
    init_data = request.headers.get(_MINIAPP_INIT_DATA_HEADER, "")
    validated = validate_init_data(init_data, bot_token)
    if validated is None:
        return None
    return validated["user_id"]


_FORBIDDEN = {"error": "forbidden"}


async def handle_miniapp_profile(request: web.Request) -> web.Response:
    """Step 10 (2026-09-26 audit remediation): the Mini App's own language
    toggle used to have nothing to follow — it always rendered English
    regardless of the language the user actually set for the bot via
    /language. Returns the bot PROFILE's language (bot/database/models.py's
    User.language), not Telegram client's own locale from initData, which
    is a different, unrelated setting."""
    user_id = await _authenticate_miniapp_request(request, request.app[BOT_TOKEN_KEY])
    if user_id is None:
        return web.json_response({"error": "unauthorized"}, status=401)
    if not web_open_to(user_id):
        return web.json_response(_FORBIDDEN, status=403)

    session_pool = request.app[SESSION_POOL_KEY]
    async with session_pool() as session:
        user_dao = UserDAO(session)
        user = await user_dao.get_by_id(user_id)
        if user is None:
            return web.json_response({"error": "unknown user"}, status=404)

    return web.json_response({"language": user.language or DEFAULT_LANG})


async def handle_miniapp_scores(request: web.Request) -> web.Response:
    user_id = await _authenticate_miniapp_request(request, request.app[BOT_TOKEN_KEY])
    if user_id is None:
        return web.json_response({"error": "unauthorized"}, status=401)
    if not web_open_to(user_id):
        return web.json_response(_FORBIDDEN, status=403)

    session_pool = request.app[SESSION_POOL_KEY]
    async with session_pool() as session:
        reminder_dao = ReminderDAO(session)
        habit_event_dao = HabitEventDAO(session)
        habits = await reminder_dao.get_active_habits(user_id)
        # fix(3.2): one query for every habit's events instead of one query
        # per habit (was N+1 — 20 habits meant 20 round trips per request).
        events_by_reminder = await habit_event_dao.get_events_for_reminders([h.id for h in habits])
        habits_with_events = [(habit, events_by_reminder.get(habit.id, [])) for habit in habits]

    payload = build_scores_payload(habits_with_events, compute_habit_score)
    return web.json_response(payload)


async def handle_miniapp_heatmap(request: web.Request) -> web.Response:
    user_id = await _authenticate_miniapp_request(request, request.app[BOT_TOKEN_KEY])
    if user_id is None:
        return web.json_response({"error": "unauthorized"}, status=401)
    if not web_open_to(user_id):
        return web.json_response(_FORBIDDEN, status=403)

    try:
        days = int(request.query.get("days", str(_MINIAPP_HEATMAP_DEFAULT_DAYS)))
    except ValueError:
        days = _MINIAPP_HEATMAP_DEFAULT_DAYS
    days = max(1, min(days, _MINIAPP_HEATMAP_MAX_DAYS))

    session_pool = request.app[SESSION_POOL_KEY]
    async with session_pool() as session:
        user_dao = UserDAO(session)
        user = await user_dao.get_by_id(user_id)
        if user is None:
            return web.json_response({"error": "unknown user"}, status=404)
        try:
            tz = resolve_timezone(user.timezone)
        except Exception:
            tz = pytz.UTC
        today_local = datetime.now(tz).date()
        start_local = today_local - timedelta(days=days - 1)

        habit_event_dao = HabitEventDAO(session)
        events = await habit_event_dao.get_events_in_range(
            user_id, start_local.isoformat(), today_local.isoformat()
        )

    payload = build_heatmap_payload(events, start_local, today_local)
    return web.json_response(payload)


# ---------------------------------------------------------------------------
# The owner's gym screen: /api/miniapp/gym/*
# ---------------------------------------------------------------------------
# Same records as the walk through the program in the chat
# (bot/handlers/health_gym.py): both go through GymService, so the diary,
# "last time" and the weekly summary see one workout wherever it was typed.
# Every answer is the whole screen state (services/health_gym.screen_state).

_MAX_WEIGHT_KG = 1000.0
_MAX_REPS = 1000


class _BadRequest(Exception):
    pass


class _Gone(Exception):
    """The workout or exercise the screen names is no longer going on."""


def _int_field(body: dict, name: str, low: int, high: int) -> int:
    value = body.get(name)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise _BadRequest(name)
    return value


def _weight_field(body: dict) -> Optional[float]:
    """kg; negative is the counterweight of an assisted machine; null: none."""
    value = body.get("weight")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or abs(value) > _MAX_WEIGHT_KG:
        raise _BadRequest("weight")
    return round(float(value), 2) or None


async def _gym_request(request: web.Request, action):
    """Auth, owner check, one DB session; *action*(gym, body, l10n) does the
    work and may return a summary text for the chat."""
    user_id = await _authenticate_miniapp_request(request, request.app[BOT_TOKEN_KEY])
    if user_id is None:
        return web.json_response({"error": "unauthorized"}, status=401)
    if not is_health_owner(user_id):
        return web.json_response({"error": "not found"}, status=404)
    body: dict = {}
    if request.method == "POST":
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return web.json_response({"error": "bad request"}, status=400)

    summary = None
    async with request.app[SESSION_POOL_KEY]() as session:
        user = await UserDAO(session).get_by_id(user_id)
        if user is None:
            return web.json_response({"error": "unknown user"}, status=404)
        l10n = get_l10n(user.language)
        gym = GymService(HealthDiaryService(HealthDAO(session), user))
        try:
            summary = await action(gym, body, l10n)
        except _BadRequest as e:
            await session.rollback()
            return web.json_response({"error": "bad request", "field": str(e)}, status=400)
        except _Gone:
            await session.rollback()
            return web.json_response({"error": "gone"}, status=409)
        state = await screen_state(gym, l10n)
        await session.commit()

    bot = request.app.get(BOT_KEY)
    if summary and bot is not None:
        try:
            await bot.send_message(user_id, summary, reply_markup=home_only_keyboard(l10n), parse_mode=None)
        except Exception as e:  # the workout is saved either way
            logger.warning("Gym summary not sent: %s", e)
    return web.json_response({**state, "language": user.language or DEFAULT_LANG, "summary": summary})


async def _workout_item(gym: GymService, body: dict):
    """The going workout and its exercise named by item_id; _Gone if
    either is gone (finished in the chat, older than six hours)."""
    item_id = _int_field(body, "item_id", 1, 2**62)
    workout = await gym.active()
    item = next((i for i in workout.items if i.id == item_id), None) if workout else None
    if item is None:
        raise _Gone(item_id)
    return workout, item


async def handle_gym_state(request: web.Request) -> web.Response:
    async def action(gym, body, l10n):
        return None

    return await _gym_request(request, action)


async def handle_gym_start(request: web.Request) -> web.Response:
    async def action(gym, body, l10n):
        part_id = _int_field(body, "part_id", 1, 2**62)
        part = next((p for p in await gym.program() if p.id == part_id), None)
        if part is None:
            raise _Gone(part_id)
        active = await gym.active()
        # As in the chat: starting the part that is on keeps its records.
        if active is None or active.title != part.title:
            await gym.start(part)
        return None

    return await _gym_request(request, action)


async def handle_gym_set(request: web.Request) -> web.Response:
    async def action(gym, body, l10n):
        weight = _weight_field(body)
        reps = _int_field(body, "reps", 1, _MAX_REPS)
        workout, item = await _workout_item(gym, body)
        await gym.record_set(workout, item, weight, reps)
        return None

    return await _gym_request(request, action)


async def handle_gym_undo(request: web.Request) -> web.Response:
    async def action(gym, body, l10n):
        workout, item = await _workout_item(gym, body)
        await gym.drop_last_set(workout, item)
        return None

    return await _gym_request(request, action)


async def handle_gym_finish(request: web.Request) -> web.Response:
    async def action(gym, body, l10n):
        workout = await gym.active()
        if workout is None:
            raise _Gone("workout")
        await gym.finish(workout)
        return gym.overview_text(workout, l10n, finished=True)

    return await _gym_request(request, action)


def create_app(
    session_pool, bot_token: str = "", trusted_proxy: bool = False, bot: Optional[Bot] = None
) -> web.Application:
    """Build the shared aiohttp Application. *session_pool* is the same
    async_sessionmaker bot/__main__.py hands to DatabaseMiddleware — routes
    open their own short-lived session per request, same pattern as
    background jobs (see bot/services/*.py). *bot_token* signs/validates
    Mini App initData (4.6) — optional so 4.4-only callers (and tests that
    don't touch the Mini App routes) don't need to supply one.
    *trusted_proxy* — see _rate_limit_key's docstring; defaults to False,
    same "off unless a human explicitly configured it" spirit as
    config.WEB_SERVER_ENABLED itself."""
    app = web.Application(middlewares=[_http_rate_limit_middleware])
    app.on_response_prepare.append(_set_miniapp_cache_headers)
    app[SESSION_POOL_KEY] = session_pool
    app[BOT_TOKEN_KEY] = bot_token
    app[TRUSTED_PROXY_KEY] = trusted_proxy
    app[BOT_KEY] = bot
    app[HTTP_RATE_LIMITER_KEY] = HttpRateLimiter()
    app.router.add_get("/healthz", handle_healthz)
    app.router.add_get("/ics/{token}.ics", handle_ics_feed)

    for filename, content_type in _MINIAPP_STATIC_FILES.items():
        route = "/miniapp" if filename == "index.html" else f"/miniapp/{filename}"
        app.router.add_get(route, _make_static_handler(filename, content_type))
    app.router.add_get("/miniapp/", _make_static_handler("index.html", "text/html"))
    app.router.add_get("/miniapp/gym", _make_static_handler("gym.html", "text/html"))

    app.router.add_get("/api/miniapp/profile", handle_miniapp_profile)
    app.router.add_get("/api/miniapp/scores", handle_miniapp_scores)
    app.router.add_get("/api/miniapp/heatmap", handle_miniapp_heatmap)
    app.router.add_get("/api/miniapp/gym", handle_gym_state)
    app.router.add_post("/api/miniapp/gym/start", handle_gym_start)
    app.router.add_post("/api/miniapp/gym/set", handle_gym_set)
    app.router.add_post("/api/miniapp/gym/undo", handle_gym_undo)
    app.router.add_post("/api/miniapp/gym/finish", handle_gym_finish)
    return app


async def start_web_server(app: web.Application, host: str, port: int) -> web.AppRunner:
    """Start serving *app* and return the AppRunner so the caller can
    `await runner.cleanup()` on shutdown."""
    runner = web.AppRunner(app, access_log_class=_CalendarAccessLogger)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    logger.info("Web server listening on %s:%d", host, port)
    return runner
