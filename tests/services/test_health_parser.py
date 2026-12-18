"""Rules that turn a diary phrase into a record. No DB, no Telegram."""

from datetime import datetime

import pytest

from bot.services.health_parser import RuleHealthParser, is_undo, parse_clock_input

NOW = datetime(2026, 12, 18, 15, 30)


async def one(text: str, now: datetime = NOW):
    parsed = await RuleHealthParser().parse(text, now)
    assert len(parsed) == 1, parsed
    return parsed[0]


def groups(entry):
    return [(g.weight, g.sets, g.reps) for g in entry.sets]


@pytest.mark.parametrize(
    "text, title, expected",
    [
        ("жим 60 3х8", "жим", [(60, 3, 8)]),  # Cyrillic х
        ("жим 60 3x8", "жим", [(60, 3, 8)]),
        ("Жим лёжа 62,5 4×10", "Жим лёжа", [(62.5, 4, 10)]),
        ("жим 60кг 3 подхода по 8 раз", "жим", [(60, 3, 8)]),
        ("жим 3х8 по 60", "жим", [(60, 3, 8)]),
        ("жим 60, 3х8", "жим", [(60, 3, 8)]),
        ("жим 60х3х8", "жим", [(60, 3, 8)]),
        ("жим 60х8 70х6 80х4", "жим", [(60, 1, 8), (70, 1, 6), (80, 1, 4)]),
        ("жим 60 8/8/6", "жим", [(60, 1, 8), (60, 1, 8), (60, 1, 6)]),
        ("жим на наклонной 20 3х12", "жим на наклонной", [(20, 3, 12)]),
        ("подтягивания 3х10", "подтягивания", [(None, 3, 10)]),
        ("отжимания 30", "отжимания", [(None, 1, 30)]),
        ("становая 100", "становая", [(100, None, None)]),
        ("махи гирей 16 кг 5х20", "махи гирей", [(16, 5, 20)]),
    ],
)
async def test_workout(text, title, expected) -> None:
    entry = await one(text)
    assert (entry.kind, entry.title, groups(entry)) == ("workout", title, expected)


async def test_several_exercises_and_a_remark() -> None:
    parsed = await RuleHealthParser().parse("жим 60 3х8, присед 80 5х5, тяжело", NOW)
    assert [(p.title, groups(p)) for p in parsed] == [("жим", [(60, 3, 8)]), ("присед", [(80, 5, 5)])]
    assert parsed[1].raw == "присед 80 5х5, тяжело"  # nothing typed is dropped


async def test_workout_time() -> None:
    entry = await one("тяга 45 3х12 в 14:30")
    assert entry.at == datetime(2026, 12, 18, 14, 30)
    assert groups(entry) == [(45, 3, 12)]


@pytest.mark.parametrize(
    "text, glasses",
    [("вода", 1), ("стакан воды", 1), ("выпил 2 стакана воды", 2), ("вода 3", 3), ("500 мл воды", 2), ("вода 0,5 л", 2)],
)
async def test_water(text, glasses) -> None:
    entry = await one(text)
    assert (entry.kind, entry.glasses) == ("water", glasses)


@pytest.mark.parametrize(
    "text, title, seconds",
    [
        ("прогулка 40 мин", "прогулка", 2400), ("йога 1 час", "йога", 3600), ("гулял полчаса", "гулял", 1800),
        ("бег 5 км 30 мин", "бег 5 км", 1800), ("велосипед 1ч 20м", "велосипед", 4800), ("прогулка", "прогулка", None),
        ("бег с 12:00 до 13:15", "бег", 4500),
    ],
)
async def test_activity(text, title, seconds) -> None:
    entry = await one(text)
    assert (entry.kind, entry.title, entry.duration_sec) == ("activity", title, seconds)


@pytest.mark.parametrize(
    "text, title, at",
    [
        ("гречка с курицей", "гречка с курицей", None),
        ("завтрак: овсянка и кофе", "завтрак: овсянка и кофе", None),  # "завтра" inside "завтрак"
        ("обед в 14:00 борщ", "обед борщ", datetime(2026, 12, 18, 14, 0)),
        ("вчера на ужин рыба", "на ужин рыба", datetime(2026, 12, 17, 20, 0)),
        ("2 яйца, хлеб, кофе", "2 яйца, хлеб, кофе", None),
        ("стакан кефира", "стакан кефира", None),
    ],
)
async def test_food(text, title, at) -> None:
    entry = await one(text)
    assert (entry.kind, entry.title, entry.at) == ("food", title, at)


async def test_last_evening_written_after_midnight() -> None:
    entry = await one("ужин в 20:00", datetime(2026, 12, 18, 0, 30))
    assert (entry.kind, entry.at) == ("food", datetime(2026, 12, 17, 20, 0))


@pytest.mark.parametrize(
    "text, action, at",
    [
        ("лёг", "start", None), ("легла спать", "start", None), ("встал", "end", None),
        ("лёг в 23:30", "start", datetime(2026, 12, 17, 23, 30)),
        ("вчера лёг в час ночи", "start", datetime(2026, 12, 18, 1, 0)),
        ("встал в 7:10", "end", datetime(2026, 12, 18, 7, 10)),
        ("проснулась в 8 утра", "end", datetime(2026, 12, 18, 8, 0)),
    ],
)
async def test_sleep_marks(text, action, at) -> None:
    entry = await one(text)
    assert (entry.kind, entry.sleep, entry.at) == ("sleep", action, at)


@pytest.mark.parametrize(
    "text", ["спал с 23 до 7", "сон 23:00-7:00", "лёг в 23, встал в 7", "вчера спал с 23 до 7"]
)
async def test_sleep_span_crosses_midnight(text) -> None:
    entry = await one(text)
    assert entry.sleep == "span"
    assert (entry.start, entry.end) == (datetime(2026, 12, 17, 23, 0), datetime(2026, 12, 18, 7, 0))


async def test_daytime_sleep() -> None:
    entry = await one("спал с 13:00 до 14:20")
    assert (entry.start, entry.end) == (datetime(2026, 12, 18, 13, 0), datetime(2026, 12, 18, 14, 20))


@pytest.mark.parametrize(
    "text",
    [
        "позвонить маме в 18", "купить молоко", "обед с Машей завтра в 15", "через 20 минут суп", "ужин в 20:00",
        "напомни выпить воды", "созвон 40 мин", "каждый день прогулка 30 мин",
    ],
)
async def test_plans_are_not_guessed_into_the_diary(text) -> None:
    entry = await one(text)
    assert (entry.kind, entry.looks_like_task, entry.raw) == ("unsorted", True, text)


@pytest.mark.parametrize("text", ["болит голова", "сел в автобус", "встал на весы", "спал плохо", "42"])
async def test_unknown_phrase_is_kept(text) -> None:
    entry = await one(text)
    assert (entry.kind, entry.looks_like_task, entry.raw) == ("unsorted", False, text)


@pytest.mark.parametrize("kind", ["food", "water", "sleep", "workout", "activity", "note"])
@pytest.mark.parametrize("text", ["что-то своё", "в 23:59 непонятно", "42", "23:30"])
async def test_picked_type_always_yields_a_record(kind, text) -> None:
    entry = await RuleHealthParser().parse_as(kind, text, NOW)
    assert (entry.kind, entry.raw) == (kind, text)


async def test_each_line_is_its_own_record() -> None:
    parsed = await RuleHealthParser().parse("жим 60 3х8\n\nвода\nгречка", NOW)
    assert [p.kind for p in parsed] == ["workout", "water", "food"]


@pytest.mark.parametrize(
    "text, expected",
    [("23:30", (23, 30, None)), ("7", (7, 0, None)), ("в 23.30", (23, 30, None)), ("вчера 14:30", (14, 30, -1)),
     ("25:00", None), ("потом", None)],
)
def test_clock_input(text, expected) -> None:
    clock = parse_clock_input(text)
    assert (clock and (clock.hour, clock.minute, clock.day_offset)) == expected


def test_undo_words() -> None:
    assert is_undo("Отмена") and is_undo("удали последнюю запись") and not is_undo("отменить встречу")


@pytest.mark.parametrize(
    "text, at",
    [
        ("в обед съел гречку с курицей", datetime(2026, 12, 18, 14, 0)),
        ("на завтрак овсянка", datetime(2026, 12, 18, 9, 0)),
        ("на ужин салат", None),  # said before dinner time: eaten now
        ("вчера вечером съел гречку с курицей и салат", datetime(2026, 12, 17, 20, 0)),
        ("вчера в обед суп", datetime(2026, 12, 17, 14, 0)),
        ("съел то, что осталось", None),
    ],
)
async def test_meal_time_words(text, at) -> None:
    entry = await one(text)
    assert (entry.kind, entry.at) == ("food", at)
