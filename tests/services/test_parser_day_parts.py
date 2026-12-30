"""A part of the day together with a clock time, in the four languages.

Found by driving the whole bot before 1.0.0: "завтра утром в 8 бег" was saved
for today 09:00 as "завтрав 8:00 бег", "call mom tonight at 9" for 9 in the
morning, and English parts of the day without a clock time were not read at all."""

from datetime import datetime, timedelta

import pytest
import pytz

pytest.importorskip("natasha")
from bot.services.parser import InputParser

TZ = "Europe/Moscow"
P = InputParser()


def parse(text, language="en"):
    r = P._parse_sync(text, TZ, language)
    assert r.parsed_datetime is not None, text
    return r, r.parsed_datetime.astimezone(pytz.timezone(TZ))


@pytest.mark.parametrize(
    "language, text, hour, minute, clean",
    [
        ("ru", "вечером в 9 позвонить", 21, 0, "позвонить"),
        ("ru", "позвонить сегодня вечером в 9", 21, 0, "позвонить"),
        ("ru", "ночью в 2 проверить сервер", 2, 0, "проверить сервер"),
        ("ru", "вечером принять лекарство", 19, 0, "принять лекарство"),
        ("ru", "в 9 вечера позвонить", 21, 0, "позвонить"),
        ("en", "call mom tonight at 9", 21, 0, "call mom"),
        ("en", "call mom tonight at 9:30", 21, 30, "call mom"),
        ("en", "call mom at 9pm tonight", 21, 0, "call mom"),
        ("en", "at 9 in the evening call", 21, 0, "call"),
        ("en", "take pills tonight", 19, 0, "take pills"),
        ("en", "this afternoon call the bank", 14, 0, "call the bank"),
        ("es", "esta noche a las 9 llamar", 21, 0, "llamar"),
        ("es", "esta noche tomar pastillas", 19, 0, "tomar pastillas"),
        ("pt", "hoje à noite às 9 ligar", 21, 0, "ligar"),
        ("pt", "esta noite ligar", 19, 0, "ligar"),
    ],
)
def test_part_of_day_sets_the_hour(language, text, hour, minute, clean) -> None:
    r, at = parse(text, language)
    assert (at.hour, at.minute, r.clean_text) == (hour, minute, clean)


@pytest.mark.parametrize(
    "language, text, hour, minute, clean",
    [
        ("ru", "завтра утром в 8 бег", 8, 0, "бег"),
        ("ru", "завтра днём в 3 созвон", 15, 0, "созвон"),
        ("en", "tomorrow evening call mom", 19, 0, "call mom"),
        ("en", "tomorrow at 8 in the morning run", 8, 0, "run"),
        ("es", "mañana por la noche a las 9 llamar", 21, 0, "llamar"),
        ("pt", "amanhã de manhã às 8 correr", 8, 0, "correr"),
    ],
)
def test_part_of_day_keeps_tomorrow(language, text, hour, minute, clean) -> None:
    r, at = parse(text, language)
    tomorrow = (datetime.now(pytz.timezone(TZ)) + timedelta(days=1)).date()
    assert (at.date(), at.hour, at.minute, r.clean_text) == (tomorrow, hour, minute, clean)


@pytest.mark.parametrize(
    "language, text, hour, rrule, clean",
    [
        ("ru", "каждый вечер в 9 растяжка", 21, "FREQ=DAILY", "растяжка"),
        ("ru", "каждое утро бег", 9, "FREQ=DAILY", "бег"),
        ("en", "every evening at 9 stretch", 21, "FREQ=DAILY", "stretch"),
        ("en", "every Friday evening board games", 19, "FREQ=WEEKLY;BYDAY=FR", "board games"),
        ("es", "cada mañana a las 7 correr", 7, "FREQ=DAILY", "correr"),
        ("pt", "toda manhã às 7 correr", 7, "FREQ=DAILY", "correr"),
    ],
)
def test_part_of_day_in_a_repeat(language, text, hour, rrule, clean) -> None:
    r, at = parse(text, language)
    assert (at.hour, r.rrule_string, r.clean_text) == (hour, rrule, clean)


@pytest.mark.parametrize(
    "language, text, hour, clean",
    [
        ("en", "write a good morning message tomorrow at 10", 10, "write a good morning message"),
        ("en", "buy an evening dress tomorrow at 10", 10, "buy an evening dress"),
        ("ru", "купить утром хлеб в 2 магазинах", 9, None),
    ],
)
def test_words_of_the_task_are_not_a_time(language, text, hour, clean) -> None:
    r, at = parse(text, language)
    assert at.hour == hour and clean in (None, r.clean_text)


def test_no_commas_left_from_cut_out_phrases() -> None:
    assert parse("call mom tomorrow at 10, remind me 15 min before")[0].clean_text == "call mom"
    assert parse("позвонить маме, напомни за 15 минут, завтра в 10", "ru")[0].clean_text == "позвонить маме"
    assert parse("buy milk, eggs, tomorrow at 10")[0].clean_text == "buy milk, eggs"
