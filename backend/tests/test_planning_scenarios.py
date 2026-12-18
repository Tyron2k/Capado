"""Planning scenarios operate on fictional fixtures without writing changes."""

from datetime import date, timedelta

import pytest
from sqlalchemy import delete, select

from app.models.calendar import WorkWeekProfile
from app.models.project import Project, WorkPackage
from app.models.resource import InfrastructureResource
from app.models.skill import InfrastructureResourceSkill
from app.models.work_package_requirement import WorkPackageRequirement
from app.services.planning_scenarios import (
    machine_outage,
    scenario_packages,
    start_options,
)
from tests.planning_reference import MONDAY, WEDNESDAY, _seed_plan


async def test_outage_includes_an_overnight_booking_and_qualified_replacement(
    db_session,
):
    plan = await _seed_plan(db_session)
    replacement = InfrastructureResource(name="Backup", group_id=plan.machine.group_id)
    db_session.add(replacement)
    await db_session.flush()
    db_session.add(
        InfrastructureResourceSkill(
            resource_id=replacement.id,
            skill_attribute_id=plan.machine_qualification.skill_attribute_id,
            level=3,
        )
    )
    project = await db_session.get(Project, plan.package.project_id)
    project.committed_delivery_date = WEDNESDAY
    await db_session.commit()
    forecast = await machine_outage(
        db_session, plan.machine.id, MONDAY + timedelta(days=1), WEDNESDAY
    )
    [impact] = forecast.impacts
    assert impact.work_package_name == plan.package.name
    assert [option.id for option in impact.replacements] == [replacement.id]
    assert impact.commitment == WEDNESDAY
    assert not impact.commitment_at_risk
    db_session.add(
        WorkPackage(
            project_id=project.id,
            name="Later package",
            start_date=MONDAY,
            end_date=WEDNESDAY + timedelta(days=1),
        )
    )
    await db_session.commit()
    [impact] = (
        await machine_outage(
            db_session, plan.machine.id, MONDAY + timedelta(days=1), WEDNESDAY
        )
    ).impacts
    assert [option.id for option in impact.replacements] == [replacement.id]
    assert impact.commitment_at_risk
    assert not db_session.new and not db_session.dirty


async def test_date_options_check_machine_calendar_and_qualification_without_writing(
    db_session,
):
    plan = await _seed_plan(db_session, windows=True)
    project = await db_session.get(Project, plan.package.project_id)
    project.end_date = MONDAY + timedelta(days=30)
    for held in [*plan.crew_qualifications, plan.machine_qualification]:
        held.valid_until = MONDAY + timedelta(days=20)
    await db_session.commit()

    forecast = await start_options(
        db_session, plan.package.id, MONDAY + timedelta(days=1)
    )
    assert [option.start for option in forecast.options] == [
        MONDAY + timedelta(days=7),
        MONDAY + timedelta(days=14),
    ]
    assert "machine_availability" in forecast.rejected[0].reasons
    assert plan.package.start_date == MONDAY
    assert not db_session.new and not db_session.dirty


async def test_outage_without_replacement_flags_only_a_real_commitment(db_session):
    plan = await _seed_plan(db_session)
    project = await db_session.get(Project, plan.package.project_id)
    [impact] = (
        await machine_outage(db_session, plan.machine.id, MONDAY, MONDAY)
    ).impacts
    assert impact.commitment is None
    assert not impact.commitment_at_risk

    project.committed_delivery_date = WEDNESDAY
    await db_session.commit()
    [impact] = (
        await machine_outage(db_session, plan.machine.id, MONDAY, MONDAY)
    ).impacts
    assert impact.replacements == []
    assert impact.commitment_at_risk


async def test_date_search_without_bookings_is_not_reported_as_feasible(db_session):
    plan = await _seed_plan(db_session)
    for assignment in [*plan.crew_bookings, plan.machine_booking]:
        await db_session.delete(assignment)
    await db_session.commit()
    result = await start_options(db_session, plan.package.id, MONDAY)
    assert result.options == []
    assert result.rejected[0].reasons == ["missing_plan"]


async def test_date_search_does_not_compress_a_two_working_day_package(db_session):
    from tests.planning_reference import _clock

    plan = await _seed_plan(db_session, windows=False)
    thursday = MONDAY + timedelta(days=3)
    friday = thursday + timedelta(days=1)
    plan.package.start_date = thursday
    plan.package.end_date = friday
    plan.package.lead_time_working_days = 2
    for booking in plan.crew_bookings:
        booking.start_date = thursday
        booking.end_date = friday
    plan.machine_booking.start_at = _clock(thursday, 10)
    plan.machine_booking.end_at = _clock(thursday, 12)
    for held in [*plan.crew_qualifications, plan.machine_qualification]:
        held.valid_until = MONDAY + timedelta(days=20)
    await db_session.commit()
    result = await start_options(db_session, plan.package.id, friday)
    assert result.rejected[0].start == friday
    assert "lead_time" in result.rejected[0].reasons
    assert result.options[0].start == MONDAY + timedelta(days=7)


async def test_machine_ending_at_midnight_occupies_only_the_preceding_day(db_session):
    from tests.planning_reference import _clock

    plan = await _seed_plan(db_session, windows=False)
    plan.package.end_date = MONDAY
    plan.machine_booking.end_at = _clock(MONDAY + timedelta(days=1), 0)
    plan.machine_qualification.valid_until = MONDAY
    for booking in plan.crew_bookings:
        booking.end_date = MONDAY
    await db_session.commit()
    result = await start_options(db_session, plan.package.id, MONDAY)
    assert result.options[0].start == MONDAY
    assert (
        await machine_outage(
            db_session, plan.machine.id, MONDAY + timedelta(days=1), WEDNESDAY
        )
    ).impacts == []


async def test_scenario_picker_includes_unfinished_overdue_packages(db_session):
    plan = await _seed_plan(db_session)
    plan.package.start_date = plan.package.end_date = date(2000, 1, 1)
    await db_session.commit()
    packages = await scenario_packages(db_session)
    assert plan.package.id in {package.id for package in packages}


async def test_two_free_machines_cover_two_simultaneous_outage_slots(
    db_session, monkeypatch
):
    from dataclasses import replace
    from uuid import uuid4

    plan = await _seed_plan(db_session, windows=False)
    project = await db_session.get(Project, plan.package.project_id)
    project.committed_delivery_date = WEDNESDAY
    second = replace(plan.package, id=uuid4(), name="Parallel package")
    db_session.add(second)
    await db_session.flush()
    db_session.add(replace(plan.machine_booking, id=uuid4(), work_package_id=second.id))
    first = InfrastructureResource(name="Backup A", group_id=plan.machine.group_id)
    second_backup = InfrastructureResource(
        name="Backup B", group_id=plan.machine.group_id
    )
    db_session.add_all([first, second_backup])
    await db_session.flush()
    db_session.add_all(
        [
            InfrastructureResourceSkill(
                resource_id=resource.id,
                skill_attribute_id=plan.machine_qualification.skill_attribute_id,
                level=3,
            )
            for resource in [first, second_backup]
        ]
    )
    requirement = await db_session.scalar(
        select(WorkPackageRequirement).where(
            WorkPackageRequirement.work_package_id == plan.package.id,
            WorkPackageRequirement.min_level == 2,
        )
    )
    db_session.add(replace(requirement, id=uuid4(), work_package_id=second.id))
    await db_session.commit()
    forecast = await machine_outage(db_session, plan.machine.id, MONDAY, WEDNESDAY)
    assert len(forecast.impacts) == 2
    assert all(len(item.replacements) == 2 for item in forecast.impacts)
    assert {item.joint_capacity for item in forecast.impacts} == {"available"}
    assert not any(item.commitment_at_risk for item in forecast.impacts)

    with monkeypatch.context() as bounds:
        bounds.setattr("app.services.planning_scenarios.JOINT_BOOKING_LIMIT", 1)
        unchecked = await machine_outage(db_session, plan.machine.id, MONDAY, WEDNESDAY)
    assert {item.joint_capacity for item in unchecked.impacts} == {"unchecked"}
    assert not any(item.commitment_at_risk for item in unchecked.impacts)

    second_backup.is_active = False
    await db_session.commit()
    shortage = await machine_outage(db_session, plan.machine.id, MONDAY, WEDNESDAY)
    assert {item.joint_capacity for item in shortage.impacts} == {"insufficient"}
    assert all(item.commitment_at_risk for item in shortage.impacts)


@pytest.mark.parametrize("sunday", [date(2027, 3, 28), date(2027, 10, 31)])
async def test_date_search_rejects_a_shift_that_changes_elapsed_time_at_dst(
    db_session, sunday
):
    from tests.planning_reference import _clock

    plan = await _seed_plan(db_session, windows=False)
    profile = await db_session.scalar(
        select(WorkWeekProfile).where(WorkWeekProfile.is_default)
    )
    profile.saturday_minutes = profile.sunday_minutes = 480
    start = sunday - timedelta(days=8)
    plan.package.start_date = start
    plan.package.end_date = start + timedelta(days=1)
    for held in [*plan.crew_qualifications, plan.machine_qualification]:
        held.valid_until = held.valid_from = None
    for crew in plan.crew_bookings:
        crew.start_date = start
        crew.end_date = start + timedelta(days=1)
    plan.machine_booking.start_at = _clock(start, 22)
    plan.machine_booking.end_at = _clock(start + timedelta(days=1), 4)
    await db_session.commit()
    result = await start_options(
        db_session, plan.package.id, sunday - timedelta(days=1)
    )
    assert result.rejected[0].start == sunday - timedelta(days=1)
    assert "clock_change" in result.rejected[0].reasons
    assert result.options[0].start == sunday


async def test_booked_work_without_explicit_qualification_requirements_is_assessable(
    db_session,
):
    plan = await _seed_plan(db_session, windows=False)
    await db_session.execute(
        delete(WorkPackageRequirement).where(
            WorkPackageRequirement.work_package_id == plan.package.id
        )
    )
    await db_session.commit()
    result = await start_options(db_session, plan.package.id, MONDAY)
    assert result.options[0].start == MONDAY
