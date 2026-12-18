"""Tests for :mod:`app.services.baseline_service`.

The diff is the deliverable, not the snapshot (ADR-007), so it is what gets tested.
Both functions under test are pure over dictionaries, which is why they are
module-level rather than methods — no database, matching the rest of this project.

All data is inline and clearly fictional.
"""

from __future__ import annotations

from datetime import date
from uuid import UUID

import pytest

from app.models.assignment import Assignment
from app.models.resource import ResourceType
from app.services.baseline_service import (
    diff_payloads,
    diff_snapshots,
    snapshot_payload,
)

WP = UUID("11111111-0000-0000-0000-000000000001")
A1 = UUID("22222222-0000-0000-0000-000000000001")
A2 = UUID("22222222-0000-0000-0000-000000000002")


def _payload(**overrides: object) -> dict[str, object]:
    """A fictional assignment snapshot."""
    base: dict[str, object] = {
        "id": str(A1),
        "resource_id": str(UUID("33333333-0000-0000-0000-000000000001")),
        "work_package_id": str(WP),
        "start_date": "2026-06-01",
        "end_date": "2026-06-05",
        "allocation_percent": 50.0,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# snapshot_payload
# ---------------------------------------------------------------------------


class TestSnapshotPayload:
    """What gets frozen for one entity."""

    def test_fields_are_captured_and_json_reduced(self):
        """Dates become strings so the payload survives JSON storage."""
        assignment = Assignment(
            id=A1,
            resource_id=UUID("33333333-0000-0000-0000-000000000001"),
            resource_type=ResourceType.personal,
            work_package_id=WP,
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 5),
            allocation_percent=50.0,
        )
        payload = snapshot_payload(assignment)
        assert payload["start_date"] == "2026-06-01"
        assert payload["allocation_percent"] == 50.0
        assert payload["id"] == str(A1)

    def test_bookkeeping_columns_are_excluded(self):
        """created_at and updated_at change on every write.

        Including them would report a row as drifted when nothing about the plan
        moved.
        """
        assignment = Assignment(
            id=A1,
            resource_id=UUID("33333333-0000-0000-0000-000000000001"),
            resource_type=ResourceType.personal,
            work_package_id=WP,
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 5),
            allocation_percent=50.0,
        )
        payload = snapshot_payload(assignment)
        assert "created_at" not in payload
        assert "updated_at" not in payload


# ---------------------------------------------------------------------------
# diff_payloads
# ---------------------------------------------------------------------------


class TestDiffPayloads:
    """Field-by-field comparison of one entity."""

    def test_identical_payloads_have_no_changes(self):
        assert diff_payloads(_payload(), _payload()) == {}

    def test_changed_field_is_reported_both_ways(self):
        """A reader needs the old value as much as the new one."""
        changes = diff_payloads(_payload(), _payload(allocation_percent=80.0))
        assert changes == {"allocation_percent": {"baseline": 50.0, "current": 80.0}}

    def test_several_changed_fields(self):
        changes = diff_payloads(
            _payload(), _payload(start_date="2026-06-08", end_date="2026-06-12")
        )
        assert set(changes) == {"start_date", "end_date"}

    def test_field_added_since_the_baseline_is_not_a_change(self):
        """Only keys present in BOTH are compared.

        A column added to the model after the freeze would otherwise report as a
        change from None, which claims the old plan said something it never said.
        """
        current = _payload()
        current["requirement_mode"] = "headcount"
        assert diff_payloads(_payload(), current) == {}

    def test_field_removed_since_the_baseline_stops_being_compared(self):
        """The frozen value is not wrong, it is no longer meaningful."""
        baseline = _payload()
        baseline["legacy_field"] = "gone"
        assert diff_payloads(baseline, _payload()) == {}


# ---------------------------------------------------------------------------
# diff_snapshots
# ---------------------------------------------------------------------------


class TestDiffSnapshots:
    """Drift of a whole plan."""

    def test_unchanged_plan_yields_an_empty_diff(self):
        """An unchanged plan must not list everything it contains."""
        snapshot = {("assignments", A1): _payload()}
        diff = diff_snapshots(snapshot, dict(snapshot))
        assert not diff.has_drift
        assert diff.added == []
        assert diff.removed == []
        assert diff.changed == []

    def test_new_entity_is_added_not_an_error(self):
        """Work created after the freeze is genuinely new."""
        diff = diff_snapshots({}, {("assignments", A1): _payload()})
        assert diff.has_drift
        assert [d.entity_id for d in diff.added] == [A1]
        assert diff.added[0].entity_type == "assignments"
        assert diff.added[0].changes == {}

    def test_missing_entity_is_removed(self):
        """Work deleted after the freeze is work that went away."""
        diff = diff_snapshots({("assignments", A1): _payload()}, {})
        assert [d.entity_id for d in diff.removed] == [A1]

    def test_modified_entity_carries_its_field_changes(self):
        diff = diff_snapshots(
            {("assignments", A1): _payload()},
            {("assignments", A1): _payload(start_date="2026-06-08")},
        )
        assert diff.changed[0].entity_id == A1
        assert diff.changed[0].changes["start_date"] == {
            "baseline": "2026-06-01",
            "current": "2026-06-08",
        }

    def test_same_id_in_different_entity_types_does_not_collide(self):
        """The key is (type, id), so a project and an assignment can share an id."""
        shared = UUID("44444444-0000-0000-0000-000000000001")
        diff = diff_snapshots(
            {("projects", shared): {"name": "A"}},
            {("assignments", shared): {"name": "A"}},
        )
        assert [d.entity_type for d in diff.added] == ["assignments"]
        assert [d.entity_type for d in diff.removed] == ["projects"]

    def test_all_three_kinds_at_once(self):
        baseline = {
            ("assignments", A1): _payload(),
            ("assignments", A2): _payload(id=str(A2)),
        }
        current = {
            ("assignments", A1): _payload(allocation_percent=100.0),
            ("work_packages", WP): {"name": "Strahlen"},
        }
        diff = diff_snapshots(baseline, current)
        assert [d.entity_id for d in diff.changed] == [A1]
        assert [d.entity_id for d in diff.removed] == [A2]
        assert [d.entity_id for d in diff.added] == [WP]

    def test_output_is_ordered_deterministically(self):
        """A report that reorders between runs cannot be diffed by a human."""
        current = {
            ("work_packages", WP): {"name": "x"},
            ("assignments", A2): _payload(id=str(A2)),
            ("assignments", A1): _payload(),
        }
        first = diff_snapshots({}, current)
        second = diff_snapshots({}, dict(reversed(list(current.items()))))
        assert [(d.entity_type, d.entity_id) for d in first.added] == [
            (d.entity_type, d.entity_id) for d in second.added
        ]


def test_handover_reports_only_new_known_commitment_risks_and_existing_moves():
    project = ("projects", A1)
    job = ("work_packages", WP)
    old = {
        project: {
            "name": "Fixture project",
            "committed_delivery_date": "2026-06-05",
            "end_date": "2026-06-04",
        },
        job: {
            "name": "Fixture package",
            "project_id": str(A1),
            "start_date": "2026-06-01",
            "end_date": "2026-06-04",
        },
    }
    new = {
        project: old[project],
        job: {**old[job], "end_date": "2026-06-06"},
        ("work_packages", A2): old[job],
    }
    summary = diff_snapshots(old, new).handover
    assert [risk.name for risk in summary.new_commitment_risks] == ["Fixture project"]
    assert summary.new_commitment_risks[0].planned_end == date(2026, 6, 6)
    assert [move.name for move in summary.moved_work_packages] == ["Fixture package"]
    assert summary.moved_work_packages[0].previous_end == date(2026, 6, 4)
    assert not diff_snapshots(new, new).handover.new_commitment_risks
    legacy = {**old, project: {"name": "Fixture project", "end_date": "2026-06-04"}}
    unknown = diff_snapshots(legacy, new).handover
    assert unknown.unassessed_commitments == 1
    assert not unknown.new_commitment_risks


def test_handover_capacity_requires_compatible_evidence_and_no_overlap():
    from app.services.baseline_handover import CapacityPeriod, summarize_capacity

    old = CapacityPeriod(
        resource_id=A1,
        cause="booking_overlap",
        start_date=date(2026, 6, 1),
        end_date=date(2026, 6, 5),
    )
    overlap = old.model_copy(update={"start_date": date(2026, 6, 5)})
    names = {A1: "Fixture crane"}
    assert summarize_capacity(None, [], names) is None
    assert summarize_capacity([old], [overlap], names) == []
    assert summarize_capacity([old], [], {}) == []
    cleared = summarize_capacity([old], [], names)
    assert cleared and cleared[0].resource_name == "Fixture crane"


@pytest.mark.parametrize("cache_was_populated", [False, True])
@pytest.mark.parametrize("over_budget", [False, True])
async def test_handover_uses_plan_inputs_even_if_conflict_cache_is_stale(
    db_session, cache_was_populated, over_budget, monkeypatch
):
    from app.models.calendar import WorkWeekProfile
    from app.models.conflict import Conflict
    from app.models.project import Project, WorkPackage
    from app.models.resource import PersonalResource
    from app.models.resource_group import ResourceGroup
    from app.services.baseline_service import BaselineService

    day = date(2026, 6, 1)
    group = ResourceGroup(name="Team")
    project = Project(name="Fixture", start_date=day, end_date=day)
    db_session.add_all([group, project, WorkWeekProfile(name="Week", is_default=True)])
    await db_session.flush()
    person = PersonalResource(name="Fixture planner", group_id=group.id)
    jobs = [
        WorkPackage(name=name, project_id=project.id, start_date=day, end_date=day)
        for name in ("One", "Two")
    ]
    db_session.add_all([person, *jobs])
    await db_session.flush()
    bookings = [
        Assignment(
            resource_id=person.id,
            resource_type=ResourceType.personal,
            work_package_id=job.id,
            start_date=day,
            end_date=day,
            allocation_percent=100,
        )
        for job in jobs
    ]
    db_session.add_all(bookings)
    await db_session.commit()
    cached = Conflict(
        resource_id=person.id,
        resource_type=ResourceType.personal,
        start_date=day,
        end_date=day,
        total_assigned_percent=200,
        available_percent=100,
    )
    if cache_was_populated:
        db_session.add(cached)
        await db_session.commit()
    service = BaselineService(db_session)
    baseline, _ = await service.create_baseline("Before")
    if cache_was_populated:
        # Simulate cache lag independently of actual plan inputs.
        await db_session.delete(cached)
        await db_session.commit()
    unchanged = await service.diff(baseline.id)
    assert unchanged.handover.cleared_capacity_windows == []
    await db_session.delete(bookings[0])
    await db_session.commit()
    # One single-day booking needs exactly four estimated work units.
    monkeypatch.setattr(
        "app.services.baseline_service.MAX_CAPACITY_BOOKING_WORK",
        3 if over_budget else 4,
    )
    resolved = await service.diff(baseline.id)
    if over_budget:
        assert resolved.handover.cleared_capacity_windows is None
        # The schedule diff remains available and an over-budget freeze is not proof of no conflicts.
        assert resolved.has_drift
        newer, _ = await service.create_baseline("Not assessed")
        monkeypatch.setattr(
            "app.services.baseline_service.MAX_CAPACITY_BOOKING_WORK", 3
        )
        assert (await service.diff(newer.id)).handover.cleared_capacity_windows is None
        return
    assert resolved.handover.cleared_capacity_windows
    assert resolved.handover.cleared_capacity_windows[0].resource_name == person.name


def test_capacity_budget_counts_distinct_personnel_boundaries_and_active_ids():
    from app.services.baseline_capacity_budget import estimate_booking_work

    def june(day):
        return date(2026, 6, day)

    consecutive = [(june(1), june(3)), (june(2), june(4)), (june(3), june(5))]
    duplicates = [(june(1), june(5))] * 3

    assert estimate_booking_work(consecutive, ResourceType.personal) == 3 * (5 + 3 * 5)
    assert estimate_booking_work(duplicates, ResourceType.personal) == 3 * (1 + 3 * 5)


def test_capacity_budget_counts_long_machine_bookings_and_dense_overlap_sorting():
    from app.services.baseline_capacity_budget import estimate_booking_work

    spans = [(date(2026, 6, 1), date(2026, 6, 7))] * 2
    assert estimate_booking_work(spans, ResourceType.infrastructure) == 4 * 2 * 2 + 14


async def test_calendar_read_cap_rejects_truncation_at_limit_plus_one(db_session):
    from app.models.calendar import WorkWeekProfile
    from app.services.working_time_service import CalendarReadLimit, WorkingTimeService

    db_session.add_all([WorkWeekProfile(name="One"), WorkWeekProfile(name="Two")])
    await db_session.commit()
    day = date(2026, 6, 1)
    await WorkingTimeService(db_session, max_rows_per_query=2).prepare([], day, day)
    with pytest.raises(CalendarReadLimit):
        await WorkingTimeService(db_session, max_rows_per_query=1).prepare([], day, day)


def test_capacity_nested_live_windows_keep_overlapping_old_period_unresolved():
    from app.services.baseline_handover import CapacityPeriod, summarize_capacity

    def period(start, end):
        return CapacityPeriod(
            resource_id=A1,
            cause="booking_overlap",
            start_date=date(2026, 6, start),
            end_date=date(2026, 6, end),
        )

    assert (
        summarize_capacity([period(8, 8)], [period(1, 8), period(4, 5)], {A1: "Crane"})
        == []
    )


def test_machine_calendar_budget_charges_only_booked_dst_minutes():
    from zoneinfo import ZoneInfo

    from app.services.baseline_capacity_budget import (
        TransitionMinuteBudget,
        estimate_machine_calendar_work,
    )

    spring = date(2026, 3, 29)
    autumn = date(2026, 10, 25)
    normal = date(2026, 3, 30)
    budget = TransitionMinuteBudget.build(spring, autumn, ZoneInfo("Europe/Berlin"))
    assert budget.minutes_between(spring, spring) == 23 * 60
    assert budget.minutes_between(autumn, autumn) == 25 * 60
    assert budget.minutes_between(normal, normal) == 0
    assert budget.minutes_between(spring, autumn) == 48 * 60
    assert estimate_machine_calendar_work([(normal, normal)], 0, budget) == 0
    assert estimate_machine_calendar_work([(normal, normal)], 7, budget) == 14 * (4 + 4)
    assert (
        estimate_machine_calendar_work([(spring, normal)], 7, budget)
        == 2 * 112 + 15 * 23 * 60
    )
