"""Who may use the health diary: the bot's owner (ADMIN_ID) and nobody else."""

from typing import Optional

from bot.config import config


def is_health_owner(user_id: Optional[int]) -> bool:
    """ADMIN_ID=0 means "not configured" — then the diary exists for no one."""
    return bool(config.ADMIN_ID) and user_id == config.ADMIN_ID
