from datetime import datetime, timedelta

import pytest

from bot.utils.time_ext import next_occurrence_utc, occurrences_between_utc, previous_occurrence_utc


@pytest.mark.parametrize(
    ("rule", "anchor", "expected"),
    [
        pytest.param(
            "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;COUNT=3",
            datetime(2028, 1, 7, 9),
            [datetime(2028, 1, 7, 9), datetime(2028, 1, 10, 9), datetime(2028, 1, 11, 9)],
            id="weekdays-count-across-weekend",
        ),
        pytest.param(
            "FREQ=MONTHLY;BYMONTHDAY=31;COUNT=3",
            datetime(2028, 1, 31, 9),
            [datetime(2028, 1, 31, 9), datetime(2028, 3, 31, 9), datetime(2028, 5, 31, 9)],
            id="31st-skips-short-months",
        ),
        pytest.param(
            "FREQ=MONTHLY;BYMONTHDAY=-1;UNTIL=20280331T090000",
            datetime(2028, 1, 31, 9),
            [datetime(2028, 1, 31, 9), datetime(2028, 2, 29, 9), datetime(2028, 3, 31, 9)],
            id="last-day-includes-february-and-until",
        ),
        pytest.param(
            "FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1;COUNT=3",
            datetime(2028, 7, 31, 9),
            [datetime(2028, 7, 31, 9), datetime(2028, 8, 31, 9), datetime(2028, 9, 29, 9)],
            id="last-weekday-avoids-weekend",
        ),
        pytest.param(
            "FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=29;COUNT=3",
            datetime(2096, 2, 29, 9),
            [datetime(2096, 2, 29, 9), datetime(2104, 2, 29, 9), datetime(2108, 2, 29, 9)],
            id="leap-day-skips-non-leap-century",
        ),
    ],
)
def test_rrule_finite_occurrences(rule, anchor, expected) -> None:
    assert occurrences_between_utc(rule, anchor, "UTC", expected[0], expected[-1]) == expected
    after = anchor - timedelta(seconds=1)
    for occurrence in expected:
        assert next_occurrence_utc(rule, anchor, "UTC", after) == occurrence
        after = occurrence
    assert next_occurrence_utc(rule, anchor, "UTC", expected[-1]) is None
    assert previous_occurrence_utc(rule, anchor, "UTC", expected[-1]) == expected[-2]


@pytest.mark.xfail(
    strict=True, raises=AssertionError,
    reason="RRULE lookup drops the UTC offset before comparison, skipping the second 02:30 during fall-back",
)
def test_next_occurrence_respects_utc_order_during_fall_back() -> None:
    # Berlin's first 02:45 (CEST) is before its second 02:30 (CET).
    assert next_occurrence_utc(
        "FREQ=DAILY", datetime(2026, 10, 24, 0, 30), "Europe/Berlin", datetime(2026, 10, 25, 0, 45)
    ) == datetime(2026, 10, 25, 1, 30)
