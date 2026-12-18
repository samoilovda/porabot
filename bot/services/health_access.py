"""Who may use the health diary (the bot's owner, ADMIN_ID, and nobody else)
and the web side (the Mini App and the .ics feed)."""

from typing import Optional

from bot.config import config


def is_health_owner(user_id: Optional[int]) -> bool:
    """ADMIN_ID=0 means "not configured" — then the diary exists for no one."""
    return bool(config.ADMIN_ID) and user_id == config.ADMIN_ID


def web_open_to(user_id: Optional[int]) -> bool:
    """Mini App buttons, the .ics feed and the Mini App API: everyone, or
    only the owner while MINI_APP_OWNER_ONLY is on (the default)."""
    return not config.MINI_APP_OWNER_ONLY or is_health_owner(user_id)


def mini_app_url(user_id: Optional[int]) -> str:
    """The Mini App address for this user's button; empty: no button."""
    return config.MINI_APP_URL if config.MINI_APP_URL and web_open_to(user_id) else ""


def gym_screen_url(user_id: Optional[int]) -> str:
    """The gym screen, next to the Mini App: <MINI_APP_URL>/gym. Owner only."""
    if not (config.MINI_APP_URL and is_health_owner(user_id)):
        return ""
    base, _, query = config.MINI_APP_URL.partition("?")
    return base.rstrip("/") + "/gym" + (f"?{query}" if query else "")
