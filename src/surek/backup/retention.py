"""Choosing which past backups of a stack to keep."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class RunRef:
    """One backup of a stack, as far as retention is concerned."""

    run_id: str
    time: datetime
    ok: bool


@dataclass(frozen=True)
class RetentionPolicy:
    """How many backups to keep: the most recent ones, then one per day, week and month."""

    last: int = 3
    daily: int = 7
    weekly: int = 8
    monthly: int = 24


def _keep_latest_per_bucket(
    runs: list[RunRef], count: int, bucket: Callable[[datetime], object]
) -> set[str]:
    """Keep the newest run of each of the `count` most recent buckets that have one."""
    kept: set[str] = set()
    seen: set[object] = set()
    for run in runs:
        if len(seen) >= count:
            break
        key = bucket(run.time)
        if key not in seen:
            seen.add(key)
            kept.add(run.run_id)
    return kept


def select_runs_to_keep(runs: list[RunRef], policy: RetentionPolicy) -> set[str]:
    """Pick the runs to keep; every other run can be removed.

    Successful runs fill the daily, weekly and monthly slots, and the most recent
    few are kept regardless so that several backups taken on one day do not replace
    each other. A failed run can still
    hold good copies of some volumes, so it is kept for as long as no successful run
    is newer than it.
    """
    ordered = sorted(runs, key=lambda r: r.time, reverse=True)
    ok_runs = [r for r in ordered if r.ok]

    keep: set[str] = {r.run_id for r in ok_runs[: policy.last]}
    keep |= _keep_latest_per_bucket(ok_runs, policy.daily, lambda t: t.date())
    keep |= _keep_latest_per_bucket(ok_runs, policy.weekly, lambda t: t.isocalendar()[:2])
    keep |= _keep_latest_per_bucket(ok_runs, policy.monthly, lambda t: (t.year, t.month))

    if ok_runs:
        # The newest successful run is the one a restore defaults to
        keep.add(ok_runs[0].run_id)
        newest_ok = ok_runs[0].time
        keep |= {r.run_id for r in ordered if not r.ok and r.time > newest_ok}
    else:
        keep |= {r.run_id for r in ordered}

    return keep
