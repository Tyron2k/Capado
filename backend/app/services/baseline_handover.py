"""A read-only handover from a frozen schedule and recorded capacity evidence."""

from bisect import bisect_right
from datetime import date
from typing import Any
from uuid import UUID

from pydantic import Field

from app.models.conflict import ConflictCause
from app.schemas import ResponseModel

Snapshot = dict[tuple[str, UUID], dict[str, Any]]
CAPACITY_EVIDENCE = "handover_capacity_v1"
MAX_CAPACITY_PERIODS = 10_000


class CommitmentRisk(ResponseModel):
    """A newly missed commitment in the stored planned dates."""

    project_id: UUID
    name: str
    commitment: date
    planned_end: date


class WorkPackageMove(ResponseModel):
    """One existing work package with a changed planned date window."""

    work_package_id: UUID
    name: str
    project_name: str | None
    previous_start: date
    previous_end: date
    planned_start: date
    planned_end: date


class CapacityPeriod(ResponseModel):
    """One detected conflict window, independent of regenerated conflict IDs."""

    resource_id: UUID
    cause: ConflictCause
    start_date: date
    end_date: date


class CapacityWindow(CapacityPeriod):
    """A past conflict window with the current resource label."""

    resource_name: str


class CapacityEvidence(ResponseModel):
    """The versioned conflict evidence stored alongside schedule entries."""

    windows: list[CapacityPeriod] = Field(max_length=MAX_CAPACITY_PERIODS)


class Handover(ResponseModel):
    """A summary with explicit gaps where past evidence is unavailable."""

    new_commitment_risks: list[CommitmentRisk]
    moved_work_packages: list[WorkPackageMove]
    unassessed_commitments: int
    cleared_capacity_windows: list[CapacityWindow] | None


def _date(value: object) -> date | None:
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def _furthest_package_ends(snapshot: Snapshot) -> dict[str, date]:
    ends: dict[str, date] = {}
    for (kind, _), row in snapshot.items():
        project_id = row.get("project_id")
        end = _date(row.get("end_date"))
        if kind == "work_packages" and isinstance(project_id, str) and end:
            ends[project_id] = max(ends.get(project_id, end), end)
    return ends


def _commitment_status(
    row: dict[str, Any], package_end: date | None
) -> tuple[bool | None, date | None, date | None]:
    if "committed_delivery_date" not in row:
        return None, None, None
    raw_commitment = row["committed_delivery_date"]
    if raw_commitment is None:
        return False, None, None
    commitment = _date(raw_commitment)
    planned_end = _date(row.get("end_date"))
    if commitment is None or planned_end is None:
        return None, None, None
    end = max(planned_end, package_end or planned_end)
    return end > commitment, commitment, end


def summarize_schedule(baseline: Snapshot, current: Snapshot) -> Handover:
    """Classify changes that can be proven from stored schedule dates."""
    old_ends = _furthest_package_ends(baseline)
    ends = _furthest_package_ends(current)
    names = {
        str(entity_id): str(row.get("name") or entity_id)
        for (kind, entity_id), row in current.items()
        if kind == "projects"
    }
    risks: list[CommitmentRisk] = []
    moves: list[WorkPackageMove] = []
    unknown = 0

    for key, row in current.items():
        kind, entity_id = key
        old = baseline.get(key)
        name = str(row.get("name") or entity_id)
        if kind == "projects":
            before = (
                False
                if old is None
                else _commitment_status(old, old_ends.get(str(entity_id)))[0]
            )
            after, commitment, end = _commitment_status(row, ends.get(str(entity_id)))
            if after is None or (before is None and commitment is not None):
                unknown += 1
            if before is False and after is True and commitment and end:
                risks.append(
                    CommitmentRisk(
                        project_id=entity_id,
                        name=name,
                        commitment=commitment,
                        planned_end=end,
                    )
                )
        elif kind == "work_packages" and old is not None:
            previous_start = _date(old.get("start_date"))
            previous_end = _date(old.get("end_date"))
            start = _date(row.get("start_date"))
            end = _date(row.get("end_date"))
            if (
                previous_start
                and previous_end
                and start
                and end
                and (previous_start, previous_end) != (start, end)
            ):
                moves.append(
                    WorkPackageMove(
                        work_package_id=entity_id,
                        name=name,
                        project_name=names.get(str(row.get("project_id"))),
                        previous_start=previous_start,
                        previous_end=previous_end,
                        planned_start=start,
                        planned_end=end,
                    )
                )

    return Handover(
        new_commitment_risks=sorted(
            risks, key=lambda row: (row.commitment, row.name, row.project_id)
        ),
        moved_work_packages=sorted(
            moves, key=lambda row: (row.planned_start, row.name, row.work_package_id)
        ),
        unassessed_commitments=unknown,
        cleared_capacity_windows=None,
    )


def summarize_capacity(
    baseline: list[CapacityPeriod] | None,
    current: list[CapacityPeriod],
    resource_names: dict[UUID, str],
) -> list[CapacityWindow] | None:
    """Only mark an old window clear if it has no current conflict of any cause."""
    if baseline is None:
        return None
    by_resource: dict[UUID, list[CapacityPeriod]] = {}
    for row in current:
        by_resource.setdefault(row.resource_id, []).append(row)
    # Index starts with prefix-max ends so nested periods cannot hide earlier
    # overlaps, and dense saved/live lists do not create a quadratic comparison.
    indexed: dict[UUID, tuple[list[date], list[date]]] = {}
    for rid, periods in by_resource.items():
        starts: list[date] = []
        latest_ends: list[date] = []
        for period in sorted(periods, key=lambda row: row.start_date):
            starts.append(period.start_date)
            latest_ends.append(
                max(period.end_date, latest_ends[-1])
                if latest_ends
                else period.end_date
            )
        indexed[rid] = starts, latest_ends

    cleared: list[CapacityWindow] = []
    for row in baseline:
        if row.resource_id not in resource_names:
            continue
        if row.resource_id in indexed:
            starts, latest_ends = indexed[row.resource_id]
            last = bisect_right(starts, row.end_date) - 1
            if last >= 0 and latest_ends[last] >= row.start_date:
                continue
        cleared.append(
            CapacityWindow(
                **row.model_dump(), resource_name=resource_names[row.resource_id]
            )
        )
    return sorted(
        cleared,
        key=lambda row: (row.start_date, row.resource_name, row.resource_id, row.cause),
    )
