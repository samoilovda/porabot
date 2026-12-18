"""The diary through the REAL dispatcher: all routers, the database and
diary-mode middlewares, and the durable FSM storage on one SQLite file (so a
write lock held across an FSM write would show up as a timeout here)."""

import asyncio
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.base import StorageKey
from aiogram.types import CallbackQuery, Chat, Message, Update, Voice
from aiogram.types import User as TgUser
from sqlalchemy import select

import bot.handlers as handlers_pkg
import bot.handlers.reminders_wizard as reminders_wizard
import bot.services.speech as speech
from bot.__main__ import _set_bot_commands
from bot.config import config
from bot.database.engine import create_engine, create_session_maker, init_db
from bot.database.models import HealthEntry, Reminder, User
from bot.handlers.habits import HabitState
from bot.keyboards.inline import get_task_done_keyboard
from bot.lexicon import get_l10n
from bot.middlewares.database import DatabaseMiddleware
from bot.middlewares.health_mode import IDLE_TIMEOUT_SECONDS, LAST_USED_KEY, HealthModeMiddleware
from bot.services.fsm_storage import SQLAlchemyFSMStorage
from bot.services.parser import InputParser
from bot.states.health import HealthDiary

OWNER, STRANGER = 777, 888
L10N = get_l10n("ru")
DIARY = L10N["btn_health"]


class App:
    def __init__(self, pool, dispatcher, bot) -> None:
        self.pool, self.dp, self.bot = pool, dispatcher, bot
        self.sent: list = []
        self._ids = 100

    async def _api(self, method, *_, **__):
        self.sent.append(method)
        if type(method).__name__ in ("SendMessage", "EditMessageText"):
            self._ids += 1
            sent = Message(message_id=self._ids, date=datetime.now(timezone.utc), chat=Chat(id=1, type="private"))
            return sent.as_(self.bot)
        return True

    async def _feed(self, update: Update) -> list:
        self.sent = []
        with patch.object(Bot, "__call__", AsyncMock(side_effect=self._api)):
            await asyncio.wait_for(self.dp.feed_update(self.bot, update), timeout=8)
        return self.sent

    def _message(self, user_id: int, **kwargs) -> Message:
        return Message(
            message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=user_id, type="private"),
            from_user=TgUser(id=user_id, is_bot=False, first_name="T"), **kwargs,
        )

    async def text(self, text: str, user_id: int = OWNER, **kwargs) -> str:
        await self._feed(Update(update_id=1, message=self._message(user_id, text=text, **kwargs)))
        return self.out()

    async def voice(self, user_id: int = OWNER, duration: int = 4) -> str:
        voice = Voice(file_id="f", file_unique_id="u", duration=duration)
        await self._feed(Update(update_id=1, message=self._message(user_id, voice=voice)))
        return self.out()

    async def tap(self, data: str, user_id: int = OWNER) -> str:
        await self._feed(Update(update_id=1, callback_query=CallbackQuery(
            id="1", from_user=TgUser(id=user_id, is_bot=False, first_name="T"), chat_instance="1", data=data,
            message=self._message(user_id, text="x"),
        )))
        return self.out()

    def out(self) -> str:
        return "\n".join(m.text for m in self.sent if getattr(m, "text", None))

    def buttons(self) -> dict[str, str]:
        """callback_data -> label of the last message that had an inline keyboard."""
        for method in reversed(self.sent):
            markup = getattr(method, "reply_markup", None)
            if getattr(markup, "inline_keyboard", None):
                return {b.callback_data: b.text for row in markup.inline_keyboard for b in row}
        return {}

    def key(self, user_id: int = OWNER) -> StorageKey:
        return StorageKey(bot_id=self.bot.id, chat_id=user_id, user_id=user_id)

    async def state(self, user_id: int = OWNER):
        return await self.dp.storage.get_state(self.key(user_id))

    async def rows(self, model=HealthEntry) -> list:
        async with self.pool() as session:
            return list((await session.execute(select(model).order_by(model.id))).scalars())


@pytest.fixture
async def app(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_ID", OWNER)
    # Some tests replace the shared parser's parse() with a mock for good.
    monkeypatch.setattr(reminders_wizard, "parser", InputParser())
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/porabot.db")
    await init_db(engine)
    pool = create_session_maker(engine)
    async with pool() as session:
        session.add_all(User(id=i, timezone="Europe/Moscow", language="ru") for i in (OWNER, STRANGER))
        await session.commit()
    dp = Dispatcher(storage=SQLAlchemyFSMStorage(pool))
    dp.update.middleware(DatabaseMiddleware(session_pool=pool))
    dp.update.middleware(HealthModeMiddleware())
    # Routers are module-level singletons that remember their one parent.
    parents = [(r, r._parent_router) for r in handlers_pkg.all_routers]
    for router, _ in parents:
        router._parent_router = None
        dp.include_router(router)
    dp.workflow_data["scheduler_service"] = MagicMock()
    telegram = Bot(token="123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
    yield App(pool, dp, telegram)
    for router, parent in parents:
        router._parent_router = parent
    await telegram.session.close()
    await engine.dispose()


# --- access ----------------------------------------------------------------

@pytest.mark.parametrize("text", [DIARY, "/health", "/health жим 60 3х8", "жим 60 3х8", "лёг в 23:30"])
async def test_strangers_get_the_same_bot_as_before(app, monkeypatch, text) -> None:
    """Same replies as with the diary router removed altogether."""
    answer = await app.text(text, STRANGER)
    state = await app.state(STRANGER)
    assert await app.rows() == []
    assert not (state or "").startswith("HealthDiary")
    await app.dp.storage.set_state(app.key(STRANGER), None)
    await app.dp.storage.set_data(app.key(STRANGER), {})

    health = next(r for r in app.dp.sub_routers if r.name == "health")
    monkeypatch.setattr(health.message, "handlers", [])
    assert await app.text(text, STRANGER) == answer
    assert await app.state(STRANGER) == state


async def test_stranger_cannot_use_diary_buttons_or_a_forged_state(app) -> None:
    await app.text("/health гречка")
    [entry] = await app.rows()
    for data in ("hd:home", "hd:water", "hd:bed", "hd:day", f"hd:delok:{entry.id}", f"hd:e:{entry.id}"):
        assert await app.tap(data, STRANGER) == L10N["context_expired"]
    await app.dp.storage.set_state(app.key(STRANGER), HealthDiary.active)
    await app.text("гречка", STRANGER)
    assert len(await app.rows()) == 1
    assert not (await app.state(STRANGER) or "").startswith("HealthDiary")


async def test_no_owner_configured_means_no_diary(app, monkeypatch) -> None:
    monkeypatch.setattr(config, "ADMIN_ID", 0)
    await app.text(DIARY)
    await app.tap("hd:water")
    assert await app.rows() == [] and not (await app.state() or "").startswith("HealthDiary")


async def test_menu_button_and_command_are_shown_to_the_owner_only(app) -> None:
    def menu() -> list[str]:
        return [b.text for m in app.sent if getattr(m, "reply_markup", None) for row in m.reply_markup.keyboard for b in row]

    await app.text("/start", STRANGER)
    assert DIARY not in menu()
    await app.text("/start")
    assert DIARY in menu()

    calls = []

    class FakeBot:
        async def set_my_commands(self, commands, language_code=None, scope=None):
            calls.append((scope and scope.chat_id, [c.command for c in commands]))

    await _set_bot_commands(FakeBot())
    assert [chat for chat, commands in calls if "health" in commands] == [OWNER]


# --- the diary and ordinary reminders --------------------------------------

async def test_outside_the_mode_phrases_still_become_reminders(app) -> None:
    await app.text("завтра в 10 обед с Машей")
    [reminder] = await app.rows(Reminder)
    assert "обед с Машей" in reminder.reminder_text
    assert await app.rows() == []


async def test_mode_records_phrases_until_a_menu_button(app) -> None:
    assert L10N["health_mode_on"] in await app.text(DIARY)
    await app.text("гречка с курицей")
    assert len(app.sent) == 1  # one phrase, one message
    await app.text("прогулка 40 мин")
    assert [e.kind for e in await app.rows()] == ["food", "activity"]
    assert L10N["action_closed"] not in await app.text(L10N["btn_my_tasks"])
    assert await app.state() is None
    await app.text("завтра в 10 гречка с курицей")
    assert len(await app.rows()) == 2 and len(await app.rows(Reminder)) == 1


async def test_mode_expires_after_a_quiet_spell(app) -> None:
    await app.text(DIARY)
    await app.dp.storage.set_data(app.key(), {LAST_USED_KEY: time.time() - IDLE_TIMEOUT_SECONDS - 1})
    await app.text("завтра в 15 обед с Машей")
    assert await app.rows() == [] and len(await app.rows(Reminder)) == 1


async def test_activity_keeps_the_mode_open(app) -> None:
    await app.text(DIARY)
    await app.dp.storage.set_data(app.key(), {LAST_USED_KEY: time.time() - IDLE_TIMEOUT_SECONDS + 60})
    await app.text("гречка")
    assert time.time() - (await app.dp.storage.get_data(app.key()))[LAST_USED_KEY] < 60


async def test_plan_typed_in_the_mode_becomes_a_reminder_in_one_tap(app) -> None:
    await app.text(DIARY)
    answer = await app.text("завтра в 10 позвонить маме")
    assert L10N["health_ask_kind_task"] in answer
    [entry] = await app.rows()
    assert await app.rows(Reminder) == []
    assert next(iter(app.buttons())) == f"hd:rem:{entry.id}"  # offered first
    await app.tap(f"hd:rem:{entry.id}")
    [reminder] = await app.rows(Reminder)
    assert reminder.reminder_text == "позвонить маме"
    assert await app.rows() == []


async def test_quick_reply_to_a_fired_reminder_works_in_the_mode(app) -> None:
    async with app.pool() as session:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        session.add(Reminder(id=5, user_id=OWNER, reminder_text="таблетка", execution_time=now - timedelta(minutes=1)))
        user = await session.get(User, OWNER)
        user.last_reminder_message_id, user.last_reminder_sent_at = 50, now
        user.last_reminder_done_data = get_task_done_keyboard(5, L10N).inline_keyboard[0][0].callback_data
        await session.commit()
    await app.text(DIARY)
    await app.text("+")
    [reminder] = await app.rows(Reminder)
    assert reminder.status == "completed" and await app.rows() == []


async def test_command_with_a_phrase_leaves_another_flow_alone(app) -> None:
    await app.dp.storage.set_state(app.key(), HabitState.waiting_for_time)
    assert "60 кг 3×8" in await app.text("/health жим 60 3х8")
    assert await app.state() == HabitState.waiting_for_time.state


# --- everyday use ----------------------------------------------------------

async def test_water_is_one_tap_and_no_new_message(app) -> None:
    await app.tap("hd:water")
    assert "💧 2 стакана" in await app.tap("hd:water")
    assert [type(m).__name__ for m in app.sent] == ["EditMessageText", "AnswerCallbackQuery"]


async def test_sleep_buttons_then_fix_the_time(app) -> None:
    await app.text(DIARY)
    await app.tap("hd:bed")
    [entry] = await app.rows()
    assert entry.kind == "sleep" and entry.ended_at is None
    await app.tap(f"hd:sh:{entry.id}:s:60")
    await app.tap("hd:up")
    [entry] = await app.rows()
    assert 3590 <= entry.duration_sec <= 3610
    await app.tap(f"hd:tm:{entry.id}:s")
    assert await app.state() == HealthDiary.editing_time.state
    assert await app.text("не знаю") == L10N["health_bad_time"]
    bed = datetime.now(timezone.utc) + timedelta(hours=3) - timedelta(hours=8)
    await app.text(f"{bed:%H:%M}")
    [entry] = await app.rows()
    assert 7.9 * 3600 < entry.duration_sec < 8.1 * 3600
    assert await app.state() == HealthDiary.active.state


async def test_unknown_phrase_is_saved_before_asking(app) -> None:
    await app.text(DIARY)
    assert L10N["health_ask_kind"] in await app.text("толстолобик")
    [entry] = await app.rows()
    assert (entry.kind, entry.raw_text) == ("unsorted", "толстолобик")
    await app.tap(f"hd:k:{entry.id}:food")
    await app.tap(f"hd:por:{entry.id}:l")
    [entry] = await app.rows()
    assert (entry.kind, entry.title, entry.portion) == ("food", "толстолобик", "l")


async def test_edit_delete_and_undo(app) -> None:
    await app.text(DIARY)
    await app.text("жим 60 3х8")
    [entry] = await app.rows()
    await app.tap(f"hd:tx:{entry.id}")
    assert "65 кг 3×8" in await app.text("жим 65 3х8")
    await app.tap(f"hd:del:{entry.id}")
    assert len(await app.rows()) == 1  # asks first
    await app.tap(f"hd:delok:{entry.id}")
    assert await app.rows() == []
    await app.tap("hd:water")
    await app.text("отмена")
    assert await app.rows() == []
    assert L10N["health_nothing_to_undo"] in await app.tap("hd:undolast")


async def test_bare_exercise_name_shows_last_time_without_a_record(app) -> None:
    await app.text("/health жим 60 3х8")
    await app.text(DIARY)
    assert "60 кг 3×8" in await app.text("жим")
    assert len(await app.rows()) == 1


async def test_several_records_in_one_message_get_one_reply(app) -> None:
    await app.text(DIARY)
    await app.text("жим 60 3х8, присед 80 5х5\nтолстолобик")
    assert len(app.sent) == 1
    ids = [e.id for e in await app.rows()]
    assert len(ids) == 3 and f"hd:ty:{ids[2]}" in app.buttons()


async def test_reminders_go_through_the_habit_flow(app) -> None:
    await app.text(DIARY)
    await app.tap("hd:habit:sleep")
    assert await app.state() == HabitState.waiting_for_time.state
    await app.text("23:00")
    [habit] = await app.rows(Reminder)
    assert (habit.reminder_text, habit.is_habit, habit.is_nagging) == (L10N["health_habit_sleep"], True, False)
    assert await app.rows() == []


@pytest.mark.parametrize("data", [
    "hd:home", "hd:write", "hd:close", "hd:day", "hd:day:2026-01-05", "hd:week", "hd:week:2026-01-05", "hd:ex",
    "hd:habits", "hd:list:2026-01-05:0", "hd:list:2026-01-05:99", "hd:day:garbage", "hd:day:9999-12-31", "hd:list:2026-01-05:x",
    "hd:e:999", "hd:e:x", "hd:k:1:nope", "hd:por:1:zz", "hd:sh:1:s:9999", "hd:tm:1", "hd:ty:1", "hd:habit:nope", "hd:e:1",
    "hd:gym", "hd:food", "hd:g:go", "hd:g:list", "hd:g:fin", "hd:g:skip:9", "hd:g:start:9", "hd:f:0:999", "hd:f:1:1",
    "hd:ed:food", "hd:ed:new", "hd:ed:999", "hd:sum", "hd:sum:2026-01-05", "hd:sum:garbage",
])
async def test_every_button_answers(app, data) -> None:
    await app.text("/health _*гречка* [x")  # Markdown characters must not matter
    await app.tap(data)
    assert "AnswerCallbackQuery" in [type(m).__name__ for m in app.sent]
    assert all(m.parse_mode is None for m in app.sent if type(m).__name__ == "EditMessageText")


async def test_clear_all_warns_about_the_diary_and_deletes_it(app) -> None:
    assert L10N["health_clear_all_note"] not in await app.tap("settings_clear_all")
    await app.text("/health гречка")
    assert L10N["health_clear_all_note"] in await app.tap("settings_clear_all")
    await app.tap("settings_clear_all_confirm")
    assert await app.rows() == []


async def test_export_button_includes_the_diary(app) -> None:
    await app.text("/health гречка")
    await app.tap("settings_export_data")
    [document] = [m.document for m in app.sent if type(m).__name__ == "SendDocument"]
    assert '"raw_text": "гречка"' in document.data.decode()


# --- voice notes -------------------------------------------------------------

@pytest.fixture
def stt(monkeypatch):
    """A local speech service that "hears" whatever the test sets."""
    monkeypatch.setattr(config, "STT_URL", "http://127.0.0.1:8765/v1/audio/transcriptions")
    monkeypatch.setattr(Bot, "download", AsyncMock())
    heard = AsyncMock(return_value="Съел гречку с курицей и салат.")
    monkeypatch.setattr(speech, "transcribe", heard)
    return heard


async def test_voice_note_becomes_a_meal_to_confirm(app, stt) -> None:
    answer = await app.voice()
    [entry] = await app.rows()
    assert (entry.kind, entry.title) == ("food", "Съел гречку с курицей и салат")
    assert "гречку с курицей и салат" in answer
    buttons = app.buttons()
    assert buttons[f"hd:ok:{entry.id}"] == L10N["health_btn_right"]
    assert buttons[f"hd:e:{entry.id}"] == L10N["health_btn_fix"]
    assert buttons[f"hd:undo:{entry.id}"] == L10N["health_btn_cancel"]
    assert await app.state() is None  # a voice note does not switch the mode on
    assert L10N["health_confirmed"] in await app.tap(f"hd:ok:{entry.id}")
    assert len(await app.rows()) == 1


async def test_voice_note_cancel_removes_the_meal(app, stt) -> None:
    stt.return_value = "Вчера вечером съел пиццу"
    await app.voice()
    [entry] = await app.rows()
    assert entry.kind == "food"
    await app.tap(f"hd:undo:{entry.id}")
    assert await app.rows() == []


async def test_typed_meal_gets_the_same_buttons(app) -> None:
    await app.text(DIARY)
    await app.text("в обед гречка с курицей")
    [entry] = await app.rows()
    assert {f"hd:ok:{entry.id}", f"hd:e:{entry.id}", f"hd:undo:{entry.id}"} <= set(app.buttons())


async def test_voice_note_without_a_local_service(app, monkeypatch) -> None:
    monkeypatch.setattr(config, "STT_URL", "")
    assert L10N["health_voice_off"] in await app.voice()
    assert await app.rows() == []


async def test_voice_note_failure_and_silence(app, stt) -> None:
    stt.side_effect = speech.SpeechError("down")
    assert L10N["health_voice_failed"] in await app.voice()
    stt.side_effect, stt.return_value = None, "  "
    assert L10N["health_voice_empty"] in await app.voice()
    assert L10N["health_voice_too_long"] in await app.voice(duration=speech.MAX_VOICE_SEC + 1)
    assert await app.rows() == []


async def test_strangers_voice_is_not_recognised(app, stt) -> None:
    assert L10N["health_voice_listening"] not in await app.voice(STRANGER)
    stt.assert_not_awaited()
