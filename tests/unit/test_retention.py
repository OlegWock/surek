"""Which past backups are kept."""

from datetime import datetime, timedelta

from surek.backup.retention import RetentionPolicy, RunRef, select_runs_to_keep

NOW = datetime(2026, 12, 19, 2, 0)


def nightly(days: int, failed: set[int] | None = None) -> list[RunRef]:
    """One run per night for the last `days` nights; `failed` holds ages in days."""
    return [
        RunRef(f"d{age}", NOW - timedelta(days=age), ok=age not in (failed or set()))
        for age in range(days)
    ]


def test_nightly_backups_thin_out_with_age() -> None:
    policy = RetentionPolicy(last=1, daily=7, weekly=4, monthly=6)
    keep = select_runs_to_keep(nightly(400), policy)

    # NOW is a Saturday. Kept: the last 7 days, the last day of each of the 4 most
    # recent weeks (ages 0, 6, 13, 20) and of the 6 most recent months.
    assert sorted(int(run[1:]) for run in keep) == [0, 1, 2, 3, 4, 5, 6, 13, 19, 20, 49, 80, 110, 141]


def test_several_backups_on_one_day_do_not_replace_each_other() -> None:
    runs = [RunRef(f"r{hour}", NOW.replace(hour=hour), ok=True) for hour in (9, 10, 11, 12)]

    keep = select_runs_to_keep(runs, RetentionPolicy(last=3, daily=7, weekly=0, monthly=0))

    assert keep == {"r10", "r11", "r12"}


def test_failed_runs_do_not_take_a_slot() -> None:
    keep = select_runs_to_keep(
        nightly(5, failed={1, 2}), RetentionPolicy(last=1, daily=2, weekly=0, monthly=0)
    )

    assert keep == {"d0", "d3"}


def test_failed_runs_newer_than_the_last_good_one_are_kept() -> None:
    keep = select_runs_to_keep(
        nightly(5, failed={0, 1, 3}), RetentionPolicy(last=1, daily=1, weekly=0, monthly=0)
    )

    assert keep == {"d0", "d1", "d2"}


def test_nothing_is_dropped_while_no_backup_has_succeeded() -> None:
    runs = nightly(4, failed={0, 1, 2, 3})
    assert select_runs_to_keep(runs, RetentionPolicy()) == {r.run_id for r in runs}
