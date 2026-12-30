"""Runs the whole bot (bot.__main__.main) against an in-process stand-in for Telegram.

Nothing leaves the machine: every Bot API call is answered here and recorded, so a
conversation can be replayed for the README demo or for a check before a release.

    async with Telegram(workdir) as tg:
        await tg.say("in 15 minutes check the oven")
        await tg.tap("Done")
        tg.chat  # what the user sees now, oldest first
"""

import asyncio
import json
import os
import time
from datetime import datetime, timezone
from typing import Any

from aiogram.client.session.base import BaseSession
from aiogram.methods import TelegramMethod
from aiogram.types import Update

USER = {"id": 1001, "is_bot": False, "first_name": "Alex", "language_code": "en"}
BOT = {"id": 42, "is_bot": True, "first_name": "Porabot", "username": "porabot_demo_bot"}
CHAT = {"id": USER["id"], "type": "private", "first_name": "Alex"}


class _Session(BaseSession):
    def __init__(self, tg: "Telegram") -> None:
        super().__init__()
        self.tg = tg

    async def close(self) -> None:
        pass

    async def stream_content(self, *args: Any, **kwargs: Any):  # pragma: no cover
        raise NotImplementedError
        yield b""

    async def make_request(self, bot: Any, method: TelegramMethod[Any], timeout: Any = None) -> Any:
        name = method.__api_method__
        data = {k: v for k, v in method.model_dump(exclude_none=True, warnings=False).items() if "Default" not in type(v).__name__}
        result = await self.tg.answer(name, data)
        response = self.check_response(bot, method, 200, json.dumps({"ok": True, "result": result}, default=str))
        return response.result


class Telegram:
    def __init__(self, workdir: str, admin: bool = False) -> None:
        self.workdir, self.admin = workdir, admin
        self.chat: list[dict] = []
        self.calls: list[tuple[str, dict]] = []
        self.toasts: list[str] = []
        self.updates: asyncio.Queue = asyncio.Queue()
        self.last_id = 0
        self.pinned: int | None = None
        self.user = dict(USER)

    # --- Bot API side ---
    async def answer(self, name: str, data: dict) -> Any:
        if name == "getUpdates":
            try:
                return [await asyncio.wait_for(self.updates.get(), 0.5)]
            except asyncio.TimeoutError:
                return []
        self.calls.append((name, data))
        if name == "getMe":
            return BOT
        if name.startswith("send") and name != "sendChatAction":
            return self._add(BOT, data, name)
        if name.startswith("editMessage"):
            m = next((m for m in self.chat if m["message_id"] == data.get("message_id")), None)
            if m is None:
                return True
            for key in ("text", "caption"):
                if key in data:
                    m[key] = data[key]
            if "reply_markup" in data or name != "editMessageCaption":
                m["reply_markup"] = data.get("reply_markup")
            m["edited"] = True
            return self._message(m)
        if name in ("deleteMessage", "deleteMessages"):
            gone = data.get("message_ids") or [data.get("message_id")]
            self.chat = [m for m in self.chat if m["message_id"] not in gone]
        elif name == "answerCallbackQuery" and data.get("text"):
            self.toasts.append(data["text"])
        elif name == "pinChatMessage":
            self.pinned = data["message_id"]
        return True

    def _add(self, sender: dict, data: dict, kind: str = "sendMessage") -> dict:
        self.last_id += 1
        m = {"message_id": self.last_id, "from": sender, "kind": kind, "at": time.time(), **{
            k: data[k] for k in ("text", "caption", "reply_markup") if k in data}}
        self.chat.append(m)
        return self._message(m)

    def _message(self, m: dict) -> dict:
        out = {"message_id": m["message_id"], "date": int(m["at"]), "chat": CHAT, "from": m["from"]}
        for key in ("text", "caption"):
            if key in m:
                out[key] = m[key]
        if "inline_keyboard" in (m.get("reply_markup") or {}):
            out["reply_markup"] = m["reply_markup"]
        for kind in ("photo", "document"):
            if m["kind"] == f"send{kind.title()}":
                item = {"file_id": kind, "file_unique_id": kind, "width": 1, "height": 1}
                out[kind] = [item] if kind == "photo" else item
        return out

    # --- user side ---
    async def _push(self, **update: Any) -> None:
        self.last_update = getattr(self, "last_update", 0) + 1
        update = {"update_id": self.last_update, **update}
        Update.model_validate(update)
        await self.updates.put(update)

    async def _settle(self) -> None:
        """Wait until the bot has been quiet for a moment."""
        await asyncio.sleep(0.4)
        seen = -1
        while seen != len(self.calls):
            seen = len(self.calls)
            await asyncio.sleep(0.7)

    async def say(self, text: str, **extra: Any) -> None:
        body = self._add(self.user, {"text": text})
        entities = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}] if text.startswith("/") else []
        await self._push(message={**body, "entities": entities, **extra})
        await self._settle()

    async def send_photo(self, caption: str) -> None:
        body = self._add(self.user, {"caption": caption}, "sendPhoto")
        await self._push(message=body)
        await self._settle()

    def buttons(self, m: dict | None = None) -> list[dict]:
        found = [m] if m else reversed(self.chat)
        return [b for x in found for row in (x.get("reply_markup") or {}).get("inline_keyboard", []) for b in row]

    async def tap(self, label: str) -> None:
        for m in reversed(self.chat):
            for b in self.buttons(m):
                if label.lower() in b["text"].lower() and b.get("callback_data"):
                    assert len(b["callback_data"].encode()) <= 64, b
                    await self._push(callback_query={
                        "id": str(time.time()), "from": self.user, "chat_instance": "1", "data": b["callback_data"],
                        "message": self._message(m)})
                    await self._settle()
                    return
        raise LookupError(f"no button {label!r}; have {[b['text'] for b in self.buttons()]}")

    async def wait_for(self, text: str, seconds: float = 90) -> dict:
        end = time.time() + seconds
        while time.time() < end:
            for m in reversed(self.chat):
                if m["from"] is BOT and text in (m.get("text") or m.get("caption") or ""):
                    return m
            await asyncio.sleep(0.3)
        raise TimeoutError(text)

    # --- lifecycle ---
    async def __aenter__(self) -> "Telegram":
        os.makedirs(self.workdir, exist_ok=True)
        os.environ.update({
            "BOT_TOKEN": "42:DEMO-NOT-A-TOKEN", "ADMIN_ID": str(USER["id"] if self.admin else 7), "TZ": "UTC",
            "DATABASE_URL": f"sqlite+aiosqlite:///{self.workdir}/porabot.db",
            "SCHEDULER_DB_URL": f"sqlite:///{self.workdir}/jobs.sqlite", "HEARTBEAT_FILE": f"{self.workdir}/heartbeat"})
        import bot.__main__ as app

        real = app.Bot
        app.Bot = lambda *a, **kw: real(*a, **kw, session=_Session(self))
        self.task = asyncio.create_task(app.main())
        await asyncio.sleep(1.5)
        if self.task.done():
            self.task.result()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        import signal

        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(self.task, 40)


def now() -> datetime:
    return datetime.now(timezone.utc)
