"""Planning scenarios operate on fictional fixtures without writing changes."""

from datetime import date, timedelta

from app.models.project import Project, WorkPackage
from app.models.resource import InfrastructureResource
from app.models.skill import InfrastructureResourceSkill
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
