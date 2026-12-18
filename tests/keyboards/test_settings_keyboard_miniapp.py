"""4.6: the "Open progress view" web_app button only appears once
MINI_APP_URL is configured — see bot/config.py's docstring on why it's
empty by default (no public HTTPS URL to point it at yet)."""

import pytest

from bot.keyboards import inline as inline_module
from bot.lexicon.ru import RU


def test_mini_app_button_absent_when_url_unset(monkeypatch) -> None:
    monkeypatch.setattr(inline_module.config, "MINI_APP_URL", "")
    markup = inline_module.get_data_group_keyboard(RU)
    texts = [b.text for row in markup.inline_keyboard for b in row]
    assert RU["btn_open_mini_app"] not in texts


def test_mini_app_button_present_when_url_set(monkeypatch) -> None:
    monkeypatch.setattr(inline_module.config, "MINI_APP_URL", "https://example.com/miniapp")
    markup = inline_module.get_data_group_keyboard(RU)
    buttons = [b for row in markup.inline_keyboard for b in row]
    mini_app_buttons = [b for b in buttons if b.text == RU["btn_open_mini_app"]]
    assert len(mini_app_buttons) == 1
    assert mini_app_buttons[0].web_app.url == "https://example.com/miniapp"


@pytest.fixture(autouse=True)
def _web_open_to_everyone(monkeypatch):
    """These checks are about the feature itself; MINI_APP_OWNER_ONLY (on by
    default) is covered in test_gym_miniapp.py."""
    from bot.config import config

    monkeypatch.setattr(config, "MINI_APP_OWNER_ONLY", False)
