"""Records the README demo: a real conversation with the bot, without Telegram.

    .venv/bin/python scripts/demo/record.py /tmp/demo.json
    node scripts/demo/render.cjs /tmp/demo.json docs/demo.gif

Takes about a minute and a half: one of the reminders really fires."""

import asyncio
import copy
import json
import logging
import os
import sys
import tempfile
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[2]), str(Path(__file__).resolve().parent)]
from fake_telegram import BOT, Telegram  # noqa: E402

frames: list[dict] = []


def snap(tg: Telegram, hold: float, typing: str = "", tap: str = "") -> None:
    chat = [{
        "id": m["message_id"], "bot": m["from"] is BOT, "text": m.get("text") or m.get("caption") or "",
        "buttons": [[b["text"] for b in row] for row in (m.get("reply_markup") or {}).get("inline_keyboard", [])],
    } for m in tg.chat]
    frames.append({"chat": copy.deepcopy(chat), "hold": hold, "typing": typing, "tap": tap})


async def say(tg: Telegram, text: str, hold: float = 1.9) -> None:
    for n in range(3, len(text) + 3, 3):
        snap(tg, 0.07, typing=text[:n])
    await tg.say(text)
    snap(tg, hold)


async def tap(tg: Telegram, label: str, hold: float = 1.8) -> None:
    snap(tg, 0.5, tap=label)
    await tg.tap(label)
    snap(tg, hold)


async def main(out: str) -> None:
    os.environ["PORABOT_DEMO"] = "1"
    async with Telegram(tempfile.mkdtemp()) as tg:
        await tg.say("/start")
        await tg.tap("English")
        await tg.say("in 1 minute check the oven")
        for label in ("Reminders only", "Hide"):
            try:
                await tg.tap(label)
            except LookupError:
                pass
        tg.chat.clear()
        snap(tg, 0.6)
        await say(tg, "tomorrow evening call mom")
        await say(tg, "каждый понедельник в 9 планёрка")
        await say(tg, "water the ficus every 14 days after completion at 10", 2.2)
        await tg.wait_for("🔔 check the oven")
        snap(tg, 1.4)
        await tap(tg, "Done", 2.6)
    Path(out).write_text(json.dumps(frames, ensure_ascii=False))
    print(len(frames), "frames,", round(sum(f["hold"] for f in frames), 1), "s")


if __name__ == "__main__":
    logging.basicConfig(level=logging.ERROR)
    logging.disable(logging.WARNING)
    asyncio.run(main(sys.argv[1]))
