"""A deterministic preflight estimate for handover's optional conflict evidence."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from app.models.resource import ResourceType
from app.services.time_zone import local_day_bounds


def estimate_booking_work(
    spans: list[tuple[date, date]], resource_type: ResourceType
) -> int:
    """Upper bound on the dominant booking-loop work for one resource.

    For personnel, each distinct boundary span can scan every booking, and
    conflict-day grouping/aggregation can consume each active ID multiple times.
    For machines, each timestamp span can sort all active IDs and each booked
    day can require an availability check. Calendar lookups are charged separately.
    """
    if not spans:
        return 0
    count = len(spans)
    if resource_type == ResourceType.personal:
        boundaries = {
            point
            for start, end in spans
            for point in (start.toordinal(), end.toordinal() + 1)
        }
        days = max(boundaries) - min(boundaries)
        return count * (len(boundaries) - 1 + 3 * days)
    booked_days = sum((end - start).days + 1 for start, end in spans)
    return 2 * count * count * count.bit_length() + booked_days


@dataclass(frozen=True)
class TransitionMinuteBudget:
    """Prefix index for dates that trigger the engine's minute-by-minute path."""

    days: list[date]
    prefix_minutes: list[int]

    @classmethod
    def build(cls, start: date, end: date, zone: ZoneInfo) -> "TransitionMinuteBudget":
        """Inspect the same (preflight-bounded) local dates and UTC day lengths."""
        days: list[date] = []
        prefix = [0]
        day = start
        while day <= end:
            lower, upper = local_day_bounds(day, zone)
            elapsed = upper - lower
            if elapsed != timedelta(days=1):
                days.append(day)
                prefix.append(prefix[-1] + int(elapsed.total_seconds() // 60))
            day += timedelta(days=1)
        return cls(days, prefix)

    def minutes_between(self, start: date, end: date) -> int:
        """Bound the minute path for an inclusive booking date span."""
        return (
            self.prefix_minutes[bisect_right(self.days, end)]
            - self.prefix_minutes[bisect_left(self.days, start)]
        )


def estimate_machine_calendar_work(
    spans: list[tuple[date, date]],
    windows: int,
    transition_minutes: TransitionMinuteBudget,
) -> int:
    """Charge all window scans, and minute scans only on actual transition dates."""
    if not windows:
        return 0
    # Current and previous weekday can each contribute every row to the span set.
    candidates = 2 * windows
    per_day = candidates * (4 + candidates.bit_length())
    return sum(
        ((end - start).days + 1) * per_day
        + transition_minutes.minutes_between(start, end) * (1 + candidates)
        for start, end in spans
    )
