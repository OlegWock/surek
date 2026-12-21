"""The cron schedule used by the backup scheduler."""

from datetime import datetime

import pytest

from surek.backup.cron import CronSchedule


@pytest.mark.parametrize(
    ("expression", "after", "expected"),
    [
        ("0 2 * * *", "2026-12-19 01:00", "2026-12-19 02:00"),
        ("0 2 * * *", "2026-12-19 02:00", "2026-12-20 02:00"),
        ("0 2 * * *", "2026-12-31 03:00", "2027-01-01 02:00"),
        ("*/15 * * * *", "2026-12-19 10:07", "2026-12-19 10:15"),
        ("5/20 * * * *", "2026-12-19 10:26", "2026-12-19 10:45"),
        ("30 4 1 * *", "2026-12-19 00:00", "2027-01-01 04:30"),
        # 2026-12-19 is a Saturday
        ("0 3 * * 1-5", "2026-12-19 00:00", "2026-12-21 03:00"),
        ("0 3 * * 0", "2026-12-19 00:00", "2026-12-20 03:00"),
        ("0 3 * * 7", "2026-12-19 00:00", "2026-12-20 03:00"),
        ("0 0 29 2 *", "2026-12-19 00:00", "2028-02-29 00:00"),
        ("0 1,13 * * *", "2026-12-19 02:00", "2026-12-19 13:00"),
    ],
)
def test_next_run(expression: str, after: str, expected: str) -> None:
    moment = datetime.strptime(after, "%Y-%m-%d %H:%M")
    assert CronSchedule(expression).next_after(moment) == datetime.strptime(
        expected, "%Y-%m-%d %H:%M"
    )


def test_day_of_month_and_day_of_week_combine_with_or() -> None:
    # Standard cron: with both restricted, either one matching is enough
    schedule = CronSchedule("0 0 1 * 1")
    assert schedule.matches(datetime(2026, 12, 1))  # the 1st, a Tuesday
    assert schedule.matches(datetime(2026, 12, 7))  # a Monday
    assert not schedule.matches(datetime(2026, 12, 8))


@pytest.mark.parametrize(
    "expression", ["", "* * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "*/0 * * * *", "a * * * *", "5-1 * * * *"]
)
def test_invalid_expressions_are_rejected(expression: str) -> None:
    with pytest.raises(ValueError):
        CronSchedule(expression)
