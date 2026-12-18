"""Speech to text for the owner's voice notes, on the bot's own server only.

Voice notes about health are personal data: they may go to a speech-to-text
service on this machine or its private network, never to a cloud API. The
host check below is the guard; it does not trust configuration alone.
"""

import ipaddress
import logging
import socket
from typing import Optional
from urllib.parse import urlsplit

import aiohttp

from bot.config import config

logger = logging.getLogger(__name__)

MAX_VOICE_SEC = 180
_TIMEOUT = aiohttp.ClientTimeout(total=120)


class SpeechError(Exception):
    pass


def is_local_url(url: str) -> bool:
    """Loopback, a private or link-local address, `localhost` or a bare
    container name (no dot). Anything that could be a public host is not."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").rstrip(".")
    if parts.scheme not in ("http", "https") or not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host and ":" not in host
    return address.is_loopback or address.is_private or address.is_link_local


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _resolves_local(host: str) -> bool:
    """A container name must also resolve to a private address."""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    addresses = {ipaddress.ip_address(info[4][0]) for info in infos}
    return bool(addresses) and all(a.is_loopback or a.is_private or a.is_link_local for a in addresses)


def is_configured() -> bool:
    return bool(config.STT_URL) and is_local_url(config.STT_URL)


async def transcribe(audio: bytes, filename: str, language: Optional[str] = None) -> str:
    url = config.STT_URL
    if not is_local_url(url):
        raise SpeechError("speech-to-text is not configured with a local endpoint")
    host = urlsplit(url).hostname or ""
    if not _is_ip(host) and host != "localhost" and not _resolves_local(host):
        raise SpeechError("speech-to-text host does not resolve to a local address")
    form = aiohttp.FormData()
    form.add_field("file", audio, filename=filename, content_type="application/octet-stream")
    if config.STT_MODEL:
        form.add_field("model", config.STT_MODEL)
    if language:
        form.add_field("language", language)
    headers = {"Authorization": f"Bearer {config.STT_TOKEN}"} if config.STT_TOKEN else {}
    try:
        async with aiohttp.ClientSession(timeout=_TIMEOUT) as session:
            async with session.post(url, data=form, headers=headers) as response:
                if response.status != 200:
                    raise SpeechError(f"speech-to-text answered {response.status}")
                payload = await response.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise SpeechError(f"speech-to-text unreachable: {type(exc).__name__}") from exc
    text = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(text, str):
        raise SpeechError("speech-to-text returned no text")
    return " ".join(text.split())
