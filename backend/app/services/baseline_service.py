"""BaselineService: freeze the plan and compare the live plan against it.

The diff is the deliverable, not the snapshot (ADR-007). It is a module-level pure
function over dictionaries so it can be tested without a database, matching how the
rest of this project tests services.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import BusinessRuleError, NotFoundError
from app.models.assignment import Assignment
from app.models.base import column_values
from app.models.baseline import BASELINE_ENTITY_TYPES, Baseline, BaselineEntry
from app.models.project import Project, WorkPackage
from app.models.resource import InfrastructureResource, PersonalResource, ResourceType
from app.services.baseline_capacity_budget import (
    TransitionMinuteBudget,
    estimate_booking_work,
    estimate_machine_calendar_work,
)
from app.services.baseline_handover import (
    CAPACITY_EVIDENCE,
    MAX_CAPACITY_PERIODS,
    CapacityEvidence,
    CapacityPeriod,
    Handover,
    Snapshot,
    summarize_capacity,
    summarize_schedule,
)
from app.services.conflict_service import ConflictService
from app.services.time_zone import planning_zone
from app.services.unmet_requirements_service import assignment_span
from app.services.working_time_service import CalendarReadLimit, WorkingTimeService

# Bookkeeping columns are excluded from the payload: they change on every write and
# would report a row as drifted when nothing about the plan moved.
# Keep freeze/compare bounded on unusually broad historical plans.
MAX_CAPACITY_SPAN_DAYS = 3660
MAX_CAPACITY_RESOURCE_DAYS = 366_000
MAX_CAPACITY_BOOKING_WORK = 2_000_000
MAX_CAPACITY_CALENDAR_WORK = 4_000_000
MAX_CAPACITY_RESOURCES = 4000
MAX_CAPACITY_ASSIGNMENTS = 20_000
MAX_CAPACITY_CALENDAR_ROWS = 30_000

IGNORED_FIELDS = frozenset({"created_at", "updated_at"})


@dataclass
class EntityDiff:
    """How one entity differs between a baseline and the live plan."""

    entity_type: str
    entity_id: UUID
    changes: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class BaselineDiff:
    """The drift of the live plan against one baseline.

    ``added`` and ``removed`` are not error states. An assignment created after the
    freeze is genuinely new work, and one deleted is work that went away — both are
    the answer rather than a problem with the comparison.
    """

    handover: Handover
    added: list[EntityDiff] = field(default_factory=list)
    removed: list[EntityDiff] = field(default_factory=list)
    changed: list[EntityDiff] = field(default_factory=list)

    @property
    def has_drift(self) -> bool:
        """Whether the live plan differs from the baseline at all."""
        return bool(self.added or self.removed or self.changed)


def _jsonable(value: Any) -> Any:
    """Reduce a column value to something JSON can carry and compare."""
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, dt.datetime | dt.date | dt.time):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    return str(value)


def snapshot_payload(obj: Any) -> dict[str, Any]:
    """The field values of one entity, reduced for storage and comparison."""
    payload: dict[str, Any] = {}
    for name in column_values(obj):
        if name in IGNORED_FIELDS:
            continue
        payload[name] = _jsonable(getattr(obj, name, None))
    return payload


def diff_payloads(
    baseline: dict[str, Any], current: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """Field-by-field differences between two snapshots of one entity.

    Only keys present in BOTH are compared. A field added to the model since the
    baseline was taken therefore reports as new rather than as a change from None,
    and a field removed silently stops being compared — the old value is not wrong,
    it is no longer meaningful.
    """
    changes: dict[str, dict[str, Any]] = {}
    for key in baseline.keys() & current.keys():
        if baseline[key] != current[key]:
            changes[key] = {"baseline": baseline[key], "current": current[key]}
    return changes


def diff_snapshots(
    baseline: dict[tuple[str, UUID], dict[str, Any]],
    current: dict[tuple[str, UUID], dict[str, Any]],
) -> BaselineDiff:
    """Compare a frozen plan against the live one.

    Args:
        baseline: ``{(entity_type, entity_id): payload}`` as frozen.
        current: the same shape, read from the live plan.

    Returns:
        Added, removed and changed entities. An entity present in both with an
        identical payload appears nowhere, so an unchanged plan yields an empty
        diff rather than a list of everything.
    """
    result = BaselineDiff(handover=summarize_schedule(baseline, current))

    for key in current.keys() - baseline.keys():
        entity_type, entity_id = key
        result.added.append(EntityDiff(entity_type=entity_type, entity_id=entity_id))

    for key in baseline.keys() - current.keys():
        entity_type, entity_id = key
        result.removed.append(EntityDiff(entity_type=entity_type, entity_id=entity_id))

    for key in baseline.keys() & current.keys():
        changes = diff_payloads(baseline[key], current[key])
        if changes:
            entity_type, entity_id = key
            result.changed.append(
                EntityDiff(
                    entity_type=entity_type, entity_id=entity_id, changes=changes
                )
            )

    result.added.sort(key=lambda d: (d.entity_type, str(d.entity_id)))
    result.removed.sort(key=lambda d: (d.entity_type, str(d.entity_id)))
    result.changed.sort(key=lambda d: (d.entity_type, str(d.entity_id)))
    return result


class BaselineService:
    """Freeze plans and compare against them."""

    def __init__(self, session: AsyncSession):
        """Initialize with a database session."""
        self.session = session

    @asynccontextmanager
    async def _read_snapshot(self) -> AsyncIterator[BaselineService]:
        """Read schedule and calendars coherently without blocking plan writers."""
        if self.session.get_bind().dialect.name != "postgresql":
            yield self
            return
        async with AsyncSession(bind=self.session.bind) as read_session:
            await read_session.execute(
                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            )
            yield BaselineService(read_session)

    async def _live_snapshot(self) -> tuple[Snapshot, list[Assignment]]:
        """Read the schedule and retain the same assignments for capacity checks."""
        assignments = list((await self.session.scalars(select(Assignment))).all())
        snapshot: Snapshot = {}
        for entity_type, rows in (
            ("projects", (await self.session.scalars(select(Project))).all()),
            ("work_packages", (await self.session.scalars(select(WorkPackage))).all()),
            ("assignments", assignments),
        ):
            for obj in rows:
                snapshot[(entity_type, obj.id)] = snapshot_payload(obj)
        return snapshot, assignments

    async def _capacity_evidence(
        self, assignments: list[Assignment], restrict_to: set[UUID] | None = None
    ) -> tuple[list[CapacityPeriod] | None, dict[UUID, str]]:
        """Recompute evidence from plan inputs, never from a derived cache."""
        if restrict_to is not None and len(restrict_to) > MAX_CAPACITY_RESOURCES:
            return None, {}
        grouped: dict[UUID, list[Assignment]] = {}
        assignment_count = 0
        for row in assignments:
            if restrict_to is None or row.resource_id in restrict_to:
                grouped.setdefault(row.resource_id, []).append(row)
                assignment_count += 1
                if (
                    assignment_count > MAX_CAPACITY_ASSIGNMENTS
                    or len(grouped) > MAX_CAPACITY_RESOURCES
                ):
                    return None, {}
        ids = sorted(grouped if restrict_to is None else restrict_to)
        if not ids:
            return [], {}
        resources: dict[UUID, PersonalResource | InfrastructureResource] = {
            row.id: row
            for row in (
                await self.session.scalars(
                    select(PersonalResource).where(PersonalResource.id.in_(ids))
                )
            ).all()
        }
        resources.update(
            (row.id, row)
            for row in (
                await self.session.scalars(
                    select(InfrastructureResource).where(
                        InfrastructureResource.id.in_(ids)
                    )
                )
            ).all()
        )
        names = {rid: row.name for rid, row in resources.items()}
        spans: list[tuple[dt.date, dt.date]] = []
        resource_days = 0
        booking_work = 0
        personal_days: dict[UUID, int] = {}
        machine_spans: dict[UUID, list[tuple[dt.date, dt.date]]] = {}
        for rid in resources.keys() & grouped.keys():
            bounds = [span for row in grouped[rid] if (span := assignment_span(row))]
            if not bounds:
                continue
            start = min(pair[0] for pair in bounds)
            end = max(pair[1] for pair in bounds)
            days = (end - start).days + 1
            resource_days += days
            personal = isinstance(resources[rid], PersonalResource)
            bucket = ResourceType.personal if personal else ResourceType.infrastructure
            booking_work += estimate_booking_work(bounds, bucket)
            if booking_work > MAX_CAPACITY_BOOKING_WORK:
                return None, names
            if personal:
                personal_days[rid] = days
            else:
                machine_spans[rid] = bounds
            spans.append((start, end))
        if not spans:
            return [], names
        start = min(pair[0] for pair in spans)
        end = max(pair[1] for pair in spans)
        if (
            start == dt.date.min
            or end == dt.date.max
            or (end - start).days >= MAX_CAPACITY_SPAN_DAYS
            or resource_days > MAX_CAPACITY_RESOURCE_DAYS
        ):
            return None, names

        working = WorkingTimeService(
            self.session, max_rows_per_query=MAX_CAPACITY_CALENDAR_ROWS
        )
        try:
            await working.prepare([*personal_days, *machine_spans], start, end)
        except CalendarReadLimit:
            return None, names
        calendar_work = 0
        for rid, days in personal_days.items():
            calendar_work += days * working.personal_conflict_lookup_work(rid)
            if calendar_work > MAX_CAPACITY_CALENDAR_WORK:
                return None, names
        transitions = None
        for rid, bounds in machine_spans.items():
            window_count = working.availability_window_count(rid)
            if not window_count:
                continue
            if transitions is None:
                transitions = TransitionMinuteBudget.build(start, end, planning_zone())
            calendar_work += estimate_machine_calendar_work(
                bounds, window_count, transitions
            )
            if calendar_work > MAX_CAPACITY_CALENDAR_WORK:
                return None, names
        engine = ConflictService.from_data(
            session=self.session,
            working_time=working,
            resources=resources,
            assignments=grouped,
        )
        windows: list[CapacityPeriod] = []
        for rid in sorted(resources.keys() & grouped.keys()):
            for period in await engine.calculate_periods(rid):
                if len(windows) >= MAX_CAPACITY_PERIODS:
                    return None, names
                windows.append(
                    CapacityPeriod(
                        resource_id=period.resource_id,
                        cause=period.cause,
                        start_date=period.start_date,
                        end_date=period.end_date,
                    )
                )
        return windows, names

    async def list_baselines(self) -> list[Baseline]:
        """All baselines, newest first."""
        result = await self.session.execute(
            select(Baseline).order_by(Baseline.created_at.desc())
        )
        return list(result.scalars().all())

    async def get_baseline(self, baseline_id: UUID) -> Baseline:
        """One baseline, or 404."""
        baseline = await self.session.get(Baseline, baseline_id)
        if baseline is None:
            raise NotFoundError("Baseline", baseline_id)
        return baseline

    async def create_baseline(
        self,
        name: str,
        note: str | None = None,
        created_by: UUID | None = None,
        make_current: bool = True,
    ) -> tuple[Baseline, int]:
        """Freeze the current plan. Returns the baseline and its entry count."""
        async with self._read_snapshot() as reader:
            live, assignments = await reader._live_snapshot()
            windows, _ = await reader._capacity_evidence(assignments)

        if make_current:
            await self._clear_current()

        baseline = Baseline(
            name=name, note=note, created_by=created_by, is_current=make_current
        )
        self.session.add(baseline)
        await self.session.flush()

        for (entity_type, entity_id), payload in live.items():
            self.session.add(
                BaselineEntry(
                    baseline_id=baseline.id,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    payload=payload,
                )
            )

        if windows is not None:
            self.session.add(
                BaselineEntry(
                    baseline_id=baseline.id,
                    entity_type=CAPACITY_EVIDENCE,
                    entity_id=baseline.id,
                    payload=CapacityEvidence(windows=windows).model_dump(mode="json"),
                )
            )

        await self.session.commit()
        await self.session.refresh(baseline)
        return baseline, len(live)

    async def _clear_current(self) -> None:
        """Unset the current marker, ORM-mutated so the change is audited."""
        result = await self.session.execute(
            select(Baseline).where(Baseline.is_current == True)  # noqa: E712
        )
        for existing in result.scalars().all():
            existing.is_current = False
            self.session.add(existing)

    async def current_baseline(self) -> Baseline | None:
        """The baseline drift is shown against by default."""
        result = await self.session.execute(
            select(Baseline).where(Baseline.is_current == True)  # noqa: E712
        )
        return result.scalars().first()

    async def diff(self, baseline_id: UUID) -> BaselineDiff:
        """Drift of the live plan against one baseline."""
        async with self._read_snapshot() as reader:
            return await reader._compare(baseline_id)

    async def _compare(self, baseline_id: UUID) -> BaselineDiff:
        await self.get_baseline(baseline_id)

        result = await self.session.execute(
            select(BaselineEntry).where(BaselineEntry.baseline_id == baseline_id)
        )
        frozen = {
            (entry.entity_type, entry.entity_id): entry.payload
            for entry in result.scalars().all()
        }
        evidence = frozen.pop((CAPACITY_EVIDENCE, baseline_id), None)
        current, assignments = await self._live_snapshot()
        diff = diff_snapshots(frozen, current)
        if evidence is not None:
            try:
                saved = CapacityEvidence.model_validate(evidence)
            except ValidationError:
                return (
                    diff  # Missing or incompatible evidence is not a clean comparison.
                )
            live, resources = await self._capacity_evidence(
                assignments, {row.resource_id for row in saved.windows}
            )
            if live is not None:
                diff.handover.cleared_capacity_windows = summarize_capacity(
                    saved.windows, live, resources
                )
        return diff

    async def delete_baseline(self, baseline_id: UUID) -> None:
        """Delete a baseline and its entries.

        A header without its rows is not a partial baseline, it is a lie, so the
        entries go with it.
        """
        baseline = await self.get_baseline(baseline_id)
        if baseline.is_current:
            raise BusinessRuleError(
                "the current baseline cannot be deleted; mark another one current first"
            )
        result = await self.session.execute(
            select(BaselineEntry).where(BaselineEntry.baseline_id == baseline_id)
        )
        for entry in result.scalars().all():
            await self.session.delete(entry)
        await self.session.delete(baseline)
        await self.session.commit()


__all__ = [
    "BASELINE_ENTITY_TYPES",
    "BaselineDiff",
    "BaselineService",
    "EntityDiff",
    "diff_payloads",
    "diff_snapshots",
    "snapshot_payload",
]
