"""Voice notes go only to a speech service on the bot's own server."""

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from bot.config import config
from bot.handlers.health import transcript_lines
from bot.services import speech


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8765/v1/audio/transcriptions", "http://localhost:8765/x", "http://172.19.0.1:8765/x",
    "http://10.0.0.5/x", "http://stt:8765/v1/audio/transcriptions", "http://[::1]:8765/x",
])
def test_local_hosts_are_allowed(url) -> None:
    assert speech.is_local_url(url)


@pytest.mark.parametrize("url", [
    "https://api.openai.com/v1/audio/transcriptions", "http://8.8.8.8/x", "https://stt.example.com/x",
    "ftp://127.0.0.1/x", "", "not a url", "http://localhost.evil.com/x",
])
def test_cloud_and_odd_hosts_are_refused(url) -> None:
    assert not speech.is_local_url(url)


async def test_refuses_a_cloud_url_without_sending(monkeypatch) -> None:
    monkeypatch.setattr(config, "STT_URL", "https://api.openai.com/v1/audio/transcriptions")
    assert not speech.is_configured()
    with pytest.raises(speech.SpeechError):
        await speech.transcribe(b"x", "voice.ogg")


async def test_transcribe_posts_audio_with_token(monkeypatch) -> None:
    seen = {}

    async def handler(request: web.Request) -> web.Response:
        form = await request.post()
        seen.update(auth=request.headers.get("Authorization"), language=form.get("language"),
                    audio=form["file"].file.read(), model=form.get("model"))
        return web.json_response({"text": " съел   гречку \n"})

    app = web.Application()
    app.router.add_post("/v1/audio/transcriptions", handler)
    async with TestServer(app, host="127.0.0.1") as server:
        monkeypatch.setattr(config, "STT_URL", str(server.make_url("/v1/audio/transcriptions")))
        monkeypatch.setattr(config, "STT_TOKEN", "test-token")
        monkeypatch.setattr(config, "STT_MODEL", "")
        assert await speech.transcribe(b"OggS", "voice.ogg", "ru") == "съел гречку"
        assert seen == {"auth": "Bearer test-token", "language": "ru", "audio": b"OggS", "model": None}

        monkeypatch.setattr(config, "STT_URL", str(server.make_url("/missing")))
        with pytest.raises(speech.SpeechError):
            await speech.transcribe(b"OggS", "voice.ogg")


def test_sentences_become_lines() -> None:
    assert transcript_lines("Съел гречку с курицей. Выпил стакан воды!") == "Съел гречку с курицей\nВыпил стакан воды"
    assert transcript_lines("обед в 13.30 суп") == "обед в 13.30 суп"
