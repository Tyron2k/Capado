"""Opt-in synthetic benchmark: uv run python -m tests.benchmark_baseline_capacity."""

import asyncio
from datetime import date, datetime, time, timedelta
from statistics import median
from time import perf_counter
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.assignment import Assignment
from app.models.calendar import InfrastructureAvailabilityWindow, WorkWeekProfile
from app.models.resource import InfrastructureResource, PersonalResource, ResourceType
from app.services.baseline_capacity_budget import (
    TransitionMinuteBudget,
    estimate_booking_work,
    estimate_machine_calendar_work,
)
from app.services.baseline_service import (
    MAX_CAPACITY_BOOKING_WORK,
    MAX_CAPACITY_CALENDAR_WORK,
)
from app.services.conflict_service import ConflictService
from app.services.time_zone import planning_zone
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

    await machines()


async def machines() -> None:
    """Compare 7 machines with a daily window across a 99-day autumn plan."""
    zone = planning_zone()
    start = date(2026, 8, 1)
    days = [start + timedelta(days=index) for index in range(99)]
    resources = {
        UUID(int=index): InfrastructureResource(
            id=UUID(int=index), name=f"Synthetic machine {index}", group_id=UUID(int=1)
        )
        for index in range(1, 8)
    }
    windows = {
        rid: [
            InfrastructureAvailabilityWindow(
                resource_id=rid, weekday=weekday, start_time=time(8), end_time=time(16)
            )
            for weekday in range(7)
        ]
        for rid in resources
    }
    bookings = {
        rid: [
            Assignment(
                resource_id=rid,
                resource_type=ResourceType.infrastructure,
                work_package_id=UUID(int=2),
                start_at=datetime.combine(day, time(9), tzinfo=zone),
                end_at=datetime.combine(day, time(14), tzinfo=zone),
            )
            for day in days
        ]
        for rid in resources
    }
    booking_spans = [(day, day) for day in days]
    working = WorkingTimeService.from_data(windows=windows)
    async with AsyncSession() as session:
        engine = ConflictService.from_data(
            session=session,
            working_time=working,
            resources=dict(resources),
            assignments=bookings,
        )
        engine_samples: list[float] = []
        estimate_samples: list[float] = []
        for _ in range(5):
            before = perf_counter()
            transitions = TransitionMinuteBudget.build(days[0], days[-1], zone)
            booking_work = len(resources) * estimate_booking_work(
                booking_spans, ResourceType.infrastructure
            )
            calendar_work = sum(
                estimate_machine_calendar_work(
                    booking_spans, len(schedule), transitions
                )
                for schedule in windows.values()
            )
            estimate_samples.append(1000 * (perf_counter() - before))
            before = perf_counter()
            for rid in resources:
                await engine.calculate_periods(rid)
            engine_samples.append(1000 * (perf_counter() - before))
        admitted = (
            booking_work <= MAX_CAPACITY_BOOKING_WORK
            and calendar_work <= MAX_CAPACITY_CALENDAR_WORK
        )
        print(
            f"{len(resources)} machines × {len(days)} days; {booking_work:,} booking / "
            f"{calendar_work:,} calendar units; {'admit' if admitted else 'unknown'}; "
            f"preflight {median(estimate_samples):.3f} ms; engine {median(engine_samples):.1f} ms"
        )


if __name__ == "__main__":
    asyncio.run(main())
