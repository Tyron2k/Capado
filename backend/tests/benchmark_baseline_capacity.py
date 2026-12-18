"""Opt-in synthetic benchmark: uv run python -m tests.benchmark_baseline_capacity."""

import asyncio
from datetime import date, timedelta
from statistics import median
from time import perf_counter
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.assignment import Assignment
from app.models.calendar import WorkWeekProfile
from app.models.resource import PersonalResource, ResourceType
from app.services.baseline_capacity_budget import estimate_booking_work
from app.services.baseline_service import MAX_CAPACITY_BOOKING_WORK
from app.services.conflict_service import ConflictService
from app.services.working_time_service import WorkingTimeService


async def main() -> None:
    """Compare preflight cost with the same conflict engine run on dense inputs."""
    start = date(2026, 6, 1)
    person = PersonalResource(name="Synthetic planner", group_id=UUID(int=1))
    for count in (100, 475, 1500):
        spans = [
            (start + timedelta(days=index), start + timedelta(days=index + count))
            for index in range(count)
        ]
        rows = [
            Assignment(
                resource_id=person.id,
                resource_type=ResourceType.personal,
                work_package_id=UUID(int=2),
                start_date=first,
                end_date=last,
                allocation_percent=100.0,
            )
            for first, last in spans
        ]
        working = WorkingTimeService.from_data(
            default_profile=WorkWeekProfile(name="Synthetic week", is_default=True)
        )
        async with AsyncSession() as session:
            engine = ConflictService.from_data(
                session=session,
                working_time=working,
                resources={person.id: person},
                assignments={person.id: rows},
            )
            engine_samples: list[float] = []
            estimate_samples: list[float] = []
            for _ in range(5):
                before = perf_counter()
                work = estimate_booking_work(spans, ResourceType.personal)
                estimate_samples.append(1000 * (perf_counter() - before))
                # Measure the unrestricted engine once per sample even above the
                # cutoff, exclusively to show the cost that production avoids.
                before = perf_counter()
                await engine.calculate_periods(person.id)
                engine_samples.append(1000 * (perf_counter() - before))
            decision = "admit" if work <= MAX_CAPACITY_BOOKING_WORK else "unknown"
            print(
                f"{count:>4} bookings; {work:>10,} work units; {decision:<7}; "
                f"preflight {median(estimate_samples):.3f} ms; "
                f"engine {median(engine_samples):.1f} ms"
            )


if __name__ == "__main__":
    asyncio.run(main())
