"""Minimal cron expression matching for the backup schedule."""

from datetime import datetime, timedelta

# (lowest value, highest value) of each field: minute, hour, day, month, weekday
_FIELD_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def _parse_field(field: str, low: int, high: int) -> set[int]:
    values: set[int] = set()
    for part in field.split(","):
        base, _, step_text = part.partition("/")
        step = int(step_text) if step_text else 1
        if step < 1:
            raise ValueError("step must be at least 1")
        if base == "*":
            start, end = low, high
        elif "-" in base:
            start_text, end_text = base.split("-", 1)
            start, end = int(start_text), int(end_text)
        else:
            start = int(base)
            # "5/15" means every 15th value starting at 5
            end = high if step_text else start
        if start < low or end > high or start > end:
            raise ValueError(f"value out of range {low}-{high}")
        values.update(range(start, end + 1, step))
    return values


class CronSchedule:
    """A 5-field cron expression: minute, hour, day of month, month, day of week."""

    def __init__(self, expression: str) -> None:
        fields = expression.split()
        if len(fields) != 5:
            raise ValueError(f"cron expression must have 5 fields, got '{expression}'")
        try:
            parsed = [
                _parse_field(f, low, high)
                for f, (low, high) in zip(fields, _FIELD_RANGES, strict=True)
            ]
        except ValueError as e:
            raise ValueError(f"invalid cron expression '{expression}': {e}") from e

        self.expression = expression
        self.minutes, self.hours, self.days, self.months, weekdays = parsed
        # Cron accepts both 0 and 7 for Sunday
        self.weekdays = {d % 7 for d in weekdays}
        self._day_restricted = fields[2] != "*"
        self._weekday_restricted = fields[4] != "*"

    def matches(self, moment: datetime) -> bool:
        """Whether the schedule fires in the minute containing `moment`."""
        if moment.minute not in self.minutes or moment.hour not in self.hours:
            return False
        if moment.month not in self.months:
            return False

        day_ok = moment.day in self.days
        # datetime counts Monday as 0, cron counts Sunday as 0
        weekday_ok = (moment.weekday() + 1) % 7 in self.weekdays

        # Standard cron rule: when both day fields are restricted, either may match.
        if self._day_restricted and self._weekday_restricted:
            return day_ok or weekday_ok
        return day_ok and weekday_ok

    def next_after(self, moment: datetime) -> datetime:
        """First minute strictly after `moment` at which the schedule fires."""
        candidate = moment.replace(second=0, microsecond=0) + timedelta(minutes=1)
        # Four years covers every expression that can fire at all, e.g. 29 February.
        for _ in range(4 * 366 * 24 * 60):
            if self.matches(candidate):
                return candidate
            candidate += timedelta(minutes=1)
        raise ValueError(f"cron expression '{self.expression}' never fires")
