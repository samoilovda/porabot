"""Regression tests for parser numeric date rollover when the date is today
but the specified clock time has already passed (no explicit year)."""

from datetime import datetime
from unittest.mock import patch

import pytz

from bot.services import parser as parser_mod
from bot.services.parser import InputParser


class _FixedDatetime(datetime):
    _fixed_now: datetime = datetime(2026, 12, 5, 19, 15, tzinfo=pytz.timezone("Europe/Moscow"))

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return cls._fixed_now.replace(tzinfo=None)
        return cls._fixed_now.astimezone(tz)


def test_numeric_date_today_past_clock_rolls_to_next_year() -> None:
    """When today is 05.12 19:15 MSK, 'встреча 05.12 в 10:00' (no explicit year)
    must roll forward to 05.12.2027 10:00 instead of returning a past time."""
    tz = pytz.timezone("Europe/Moscow")
    _FixedDatetime._fixed_now = tz.localize(datetime(2026, 12, 5, 19, 15))
    with patch.object(parser_mod, "datetime", _FixedDatetime):
        result = InputParser()._parse_sync("встреча 05.12 в 10:00", "Europe/Moscow", "ru")

    dt = result.parsed_datetime.astimezone(tz)
    assert (dt.year, dt.month, dt.day, dt.hour, dt.minute) == (2027, 12, 5, 10, 0)
    assert result.clean_text == "встреча"
    assert not result.date_only


def test_numeric_date_today_future_clock_stays_this_year() -> None:
    """When today is 05.12 08:00 MSK, 'встреча 05.12 в 10:00' stays on 05.12.2026."""
    tz = pytz.timezone("Europe/Moscow")
    _FixedDatetime._fixed_now = tz.localize(datetime(2026, 12, 5, 8, 0))
    with patch.object(parser_mod, "datetime", _FixedDatetime):
        result = InputParser()._parse_sync("встреча 05.12 в 10:00", "Europe/Moscow", "ru")

    dt = result.parsed_datetime.astimezone(tz)
    assert (dt.year, dt.month, dt.day, dt.hour, dt.minute) == (2026, 12, 5, 10, 0)


def test_numeric_date_explicit_year_not_rolled_forward() -> None:
    """An explicit year ('05.12.2026 в 10:00') must not be silently moved to 2027."""
    tz = pytz.timezone("Europe/Moscow")
    _FixedDatetime._fixed_now = tz.localize(datetime(2026, 12, 5, 19, 15))
    with patch.object(parser_mod, "datetime", _FixedDatetime):
        result = InputParser()._parse_sync("встреча 05.12.2026 в 10:00", "Europe/Moscow", "ru")

    dt = result.parsed_datetime.astimezone(tz)
    assert (dt.year, dt.month, dt.day, dt.hour, dt.minute) == (2026, 12, 5, 10, 0)
