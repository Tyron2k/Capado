"""A deterministic preflight estimate for handover's optional conflict evidence."""

from datetime import date

from app.models.resource import ResourceType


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
