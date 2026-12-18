"""Isolated hypothetical schedules. Never attach a proposed booking to the session."""

from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import BusinessRuleError, NotFoundError
from app.models.assignment import Assignment
from app.models.calendar import WorkWeekProfile
from app.models.project import Project, WorkPackage, WorkPackageDependency
from app.models.resource import InfrastructureResource, PersonalResource, ResourceType
from app.models.skill import (
    InfrastructureResourceSkill,
    PersonalResourceSkill,
    Skill,
    SkillAttribute,
)
from app.models.work_package_requirement import WorkPackageRequirement
from app.schemas.planning_readiness import PlanningWorkPackage
from app.schemas.planning_scenarios import (
    JointCapacity,
    OutageImpact,
    OutagePreview,
    RejectedStart,
    ScenarioResource,
    StartOption,
    StartOptions,
    StartReason,
)
from app.services.assignment_service import clip_assignment
from app.services.conflict_service import ConflictService
from app.services.dependencies import earliest_successor_start
from app.services.lead_time import add_working_days, count_working_days
from app.services.qualification import HeldQualification
from app.services.time_zone import (
    local_date,
    local_day_bounds,
    local_time,
    local_wall_time_to_utc,
    planning_today,
    planning_zone,
)
from app.services.unmet_requirements_service import (
    _personal_workday_coverage,
    _qualifies_for_requirement,
    assignment_span,
    compute_coverage,
)
from app.services.working_time_service import WorkingTimeService

DAY = timedelta(days=1)
SEARCH_DAYS = 30
MAX_WINDOW_DAYS = 366


async def scenario_machines(session: AsyncSession) -> list[ScenarioResource]:
    """List existing equipment for the authenticated planning picker."""
    return [
        ScenarioResource(id=m.id, name=m.name)
        for m in (
            await session.scalars(
                select(InfrastructureResource).order_by(
                    InfrastructureResource.name, InfrastructureResource.id
                )
            )
        ).all()
    ]


async def scenario_packages(session: AsyncSession) -> list[PlanningWorkPackage]:
    """List unfinished packages, including ones whose original dates have passed."""
    rows = (
        await session.execute(
            select(WorkPackage, Project.name)
            .join(Project, Project.id == WorkPackage.project_id)
            .where(WorkPackage.completed_at.is_(None))
            .order_by(Project.name, WorkPackage.name, WorkPackage.id)
        )
    ).all()
    return [
        PlanningWorkPackage(
            id=wp.id,
            name=wp.name,
            project_id=wp.project_id,
            project_name=project_name,
            start_date=wp.start_date,
            end_date=wp.end_date,
        )
        for wp, project_name in rows
    ]


def _occupied_span(booking: Assignment) -> tuple[date, date] | None:
    if booking.start_at is not None and booking.end_at is not None:
        if booking.end_at <= booking.start_at:
            return None
        zone = planning_zone()
        return local_date(booking.start_at, zone), local_date(
            booking.end_at - timedelta(microseconds=1), zone
        )
    return assignment_span(booking)


def _validate_window(start: date, end: date) -> None:
    if end < start or (end - start).days >= MAX_WINDOW_DAYS or end >= date.max - DAY:
        raise BusinessRuleError("Preview requires a date range of up to 366 days.")


class Evidence:
    """Batch-loaded qualification requirements for hypothetical bookings."""

    def __init__(self) -> None:
        self.requirements: dict[
            UUID, list[tuple[WorkPackageRequirement, str, set[UUID]]]
        ] = defaultdict(list)
        self.held: dict[UUID, dict[UUID, HeldQualification]] = defaultdict(dict)

    @classmethod
    async def load(
        cls, session: AsyncSession, package_ids: set[UUID], resource_ids: set[UUID]
    ) -> "Evidence":
        """Read the skill data needed for this scenario."""
        result = cls()
        rows = (
            await session.execute(
                select(WorkPackageRequirement, Skill.resource_type)
                .join(Skill, Skill.id == WorkPackageRequirement.skill_id)
                .where(WorkPackageRequirement.work_package_id.in_(package_ids))
            )
        ).all()
        attrs: dict[UUID, set[UUID]] = defaultdict(set)
        for attr in (
            await session.scalars(
                select(SkillAttribute).where(
                    SkillAttribute.skill_id.in_({req.skill_id for req, _ in rows})
                )
            )
        ).all():
            attrs[attr.skill_id].add(attr.id)
        for req, kind in rows:
            matching = (
                {req.skill_attribute_id}
                if req.skill_attribute_id
                else attrs[req.skill_id]
            )
            result.requirements[req.work_package_id].append((req, kind, matching))
        personal_held = await session.scalars(
            select(PersonalResourceSkill).where(
                PersonalResourceSkill.resource_id.in_(resource_ids)
            )
        )
        machine_held = await session.scalars(
            select(InfrastructureResourceSkill).where(
                InfrastructureResourceSkill.resource_id.in_(resource_ids)
            )
        )
        rows_held: list[PersonalResourceSkill | InfrastructureResourceSkill] = list(
            personal_held.all()
        )
        rows_held.extend(machine_held.all())
        for held in rows_held:
            result.held[held.resource_id][held.skill_attribute_id] = HeldQualification(
                held.valid_from, held.valid_until, held.level
            )
        return result

    def matches(
        self, booking: Assignment, kind: str, attributes: set[UUID], minimum: int | None
    ) -> bool:
        """Check skill scope, level and validity of this booking."""
        span = _occupied_span(booking)
        return bool(
            span
            and booking.resource_type.value == kind
            and _qualifies_for_requirement(
                self.held.get(booking.resource_id, {}), attributes, minimum, *span
            )
        )

    def matched_requirements(self, booking: Assignment) -> set[UUID]:
        """List the requirements this booking contributes to."""
        return {
            req.id
            for req, kind, attrs in self.requirements[booking.work_package_id]
            if self.matches(booking, kind, attrs, req.min_level)
        }

    def all_requirements_met(
        self,
        wp: WorkPackage,
        bookings: list[Assignment],
        start: date,
        end: date,
        weekdays: set[int],
    ) -> bool:
        """Apply the existing count and staffing coverage semantics."""
        for req, kind, attrs in self.requirements[wp.id]:
            eligible = [
                a for a in bookings if self.matches(a, kind, attrs, req.min_level)
            ]
            if kind == "personal":
                quantity = _personal_workday_coverage(
                    req.requirement_mode,
                    req.min_allocation_percent,
                    eligible,
                    start,
                    end,
                    weekdays,
                )
            else:
                quantity = compute_coverage(
                    req.requirement_mode,
                    req.min_allocation_percent,
                    [(a.resource_id, a.allocation_percent or 100.0) for a in eligible],
                )
            if quantity is None or quantity < req.quantity:
                return False
        return True


async def _bookings(
    session: AsyncSession,
    ids: set[UUID],
    start: date,
    end: date,
) -> list[Assignment]:
    zone = planning_zone()
    lower, upper = local_day_bounds(start, zone)[0], local_day_bounds(end, zone)[1]
    return list(
        (
            await session.scalars(
                select(Assignment).where(
                    Assignment.resource_id.in_(ids),
                    or_(
                        (Assignment.start_date <= end) & (Assignment.end_date >= start),
                        (Assignment.start_at < upper) & (Assignment.end_at > lower),
                    ),
                )
            )
        ).all()
    )


def _group(rows: list[Assignment]) -> dict[UUID, list[Assignment]]:
    result: dict[UUID, list[Assignment]] = defaultdict(list)
    for row in rows:
        result[row.resource_id].append(row)
    return result


async def _conflicts(
    engine: ConflictService,
    candidate: list[Assignment],
    competing: list[Assignment],
) -> bool:
    spans = [span for a in candidate if (span := _occupied_span(a))]
    start = min(s[0] for s in spans)
    end = max(s[1] for s in spans)
    combined = [
        *candidate,
        *(c for a in competing if (c := clip_assignment(a, start, end))),
    ]
    ids = {a.id for a in candidate}
    return any(
        ids.intersection(period.assignment_ids)
        for period in await engine.calculate_periods(candidate[0].resource_id, combined)
    )


JOINT_BOOKING_LIMIT = 24
JOINT_CHOICE_LIMIT = 4_000


def _overlap(first: OutageImpact, second: OutageImpact) -> bool:
    return first.start_at < second.end_at and second.start_at < first.end_at


def _joint_capacity(bookings: list[OutageImpact]) -> JointCapacity:
    """Return a proven result or unchecked when bounded exact search runs out."""
    if len(bookings) > JOINT_BOOKING_LIMIT:
        return "unchecked"
    by_choices = sorted(bookings, key=lambda booking: len(booking.replacements))
    occupied: dict[UUID, list[OutageImpact]] = defaultdict(list)
    choices_left = JOINT_CHOICE_LIMIT

    def check(index: int) -> JointCapacity:
        nonlocal choices_left
        if index == len(by_choices):
            return "available"
        booking = by_choices[index]
        for machine in booking.replacements:
            choices_left -= 1
            if choices_left < 0:
                return "unchecked"
            existing = occupied[machine.id]
            if any(_overlap(prior, booking) for prior in existing):
                continue
            existing.append(booking)
            answer = check(index + 1)
            existing.pop()
            if answer != "insufficient":
                return answer
        return "insufficient"

    return check(0)


def _classify_joint_capacity(impacts: list[OutageImpact]) -> None:
    """Check time clusters, splitting unrelated bookings before the exact search."""
    ordered = sorted((i for i in impacts if i.replacements), key=lambda i: i.start_at)
    cluster: list[OutageImpact] = []
    end = None

    def classify(group: list[OutageImpact]) -> None:
        if len(group) > JOINT_BOOKING_LIMIT:
            for impact in group:
                impact.joint_capacity = "unchecked"
            return
        candidates = [
            {machine.id for machine in impact.replacements} for impact in group
        ]
        pending = set(range(len(group)))
        while pending:
            component = [pending.pop()]
            for index in component:
                neighbors = {
                    other
                    for other in pending
                    if candidates[index] & candidates[other]
                    and _overlap(group[index], group[other])
                }
                pending.difference_update(neighbors)
                component.extend(sorted(neighbors))
            bookings = [group[index] for index in component]
            status = _joint_capacity(bookings)
            for impact in bookings:
                impact.joint_capacity = status
                if status == "insufficient" and impact.commitment is not None:
                    impact.commitment_at_risk = True

    for impact in ordered:
        if end is None or end <= impact.start_at:
            classify(cluster)
            cluster = []
            end = impact.end_at
        else:
            end = max(end, impact.end_at)
        cluster.append(impact)
    classify(cluster)


async def machine_outage(
    session: AsyncSession, resource_id: UUID, start: date, end: date
) -> OutagePreview:
    """Evaluate overlap and replacement options without staging any changes."""
    _validate_window(start, end)
    original = await session.get(InfrastructureResource, resource_id)
    if original is None:
        raise NotFoundError("Infrastructure resource", resource_id)
    zone = planning_zone()
    lower, upper = local_day_bounds(start, zone)[0], local_day_bounds(end, zone)[1]
    affected = (
        await session.execute(
            select(Assignment, WorkPackage, Project)
            .join(WorkPackage, WorkPackage.id == Assignment.work_package_id)
            .join(Project, Project.id == WorkPackage.project_id)
            .where(
                Assignment.resource_id == resource_id,
                Assignment.resource_type == ResourceType.infrastructure,
                Assignment.start_at < upper,
                Assignment.end_at > lower,
                WorkPackage.completed_at.is_(None),
            )
            .order_by(Assignment.start_at, Assignment.id)
        )
    ).all()
    if not affected:
        return OutagePreview(impacts=[])
    machines = list(
        (
            await session.scalars(
                select(InfrastructureResource)
                .where(
                    InfrastructureResource.id != resource_id,
                    InfrastructureResource.is_active.is_(True),
                )
                .order_by(InfrastructureResource.name, InfrastructureResource.id)
            )
        ).all()
    )
    ids = {m.id for m in machines}
    evidence = await Evidence.load(
        session, {wp.id for _, wp, _ in affected}, ids | {resource_id}
    )
    competing = _group(await _bookings(session, ids, start, end))
    working = WorkingTimeService(session)
    await working.prepare(list(ids), start, end)
    engine = ConflictService.from_data(
        session=session,
        working_time=working,
        resources={m.id: m for m in machines},
        assignments=competing,
    )
    commitments = {
        project.id: project.committed_delivery_date
        for _, _, project in affected
        if project.committed_delivery_date is not None
    }
    already_late: set[UUID] = set()
    if commitments:
        standard = await session.scalar(
            select(WorkWeekProfile).where(WorkWeekProfile.is_default)
        )
        packages = await session.scalars(
            select(WorkPackage).where(WorkPackage.project_id.in_(commitments))
        )

        def standard_workday(day: date) -> bool:
            return (
                standard is not None and standard.minutes_for_weekday(day.weekday()) > 0
            )

        for package in packages.all():
            commitment = commitments[package.project_id]
            late = package.end_date > commitment
            if not late and standard is not None and package.lead_time_working_days:
                due = add_working_days(
                    package.start_date, package.lead_time_working_days, standard_workday
                )
                late = due is not None and due > commitment
            if late:
                already_late.add(package.project_id)
    impacts = []
    for booking, wp, project in affected:
        # Keep the existing slots outside the outage; replace only the intersection.
        assert booking.start_at is not None and booking.end_at is not None
        slot_start, slot_end = max(lower, booking.start_at), min(upper, booking.end_at)
        matching = evidence.matched_requirements(booking) or {
            req.id
            for req, kind, _ in evidence.requirements[wp.id]
            if kind == "infrastructure"
        }
        replacements = []
        if matching:
            for machine in machines:
                proposed = replace(
                    booking,
                    resource_id=machine.id,
                    start_at=slot_start,
                    end_at=slot_end,
                )
                if matching <= evidence.matched_requirements(
                    proposed
                ) and not await _conflicts(engine, [proposed], competing[machine.id]):
                    replacements.append(
                        ScenarioResource(id=machine.id, name=machine.name)
                    )
        impacts.append(
            OutageImpact(
                assignment_id=booking.id,
                work_package_name=wp.name,
                project_name=project.name,
                start_at=slot_start,
                end_at=slot_end,
                commitment=project.committed_delivery_date,
                # The flag is exposure, not a predicted late date.
                commitment_at_risk=project.committed_delivery_date is not None
                and (
                    not replacements
                    or project.end_date > project.committed_delivery_date
                    or project.id in already_late
                ),
                joint_capacity="unchecked" if replacements else "insufficient",
                replacements=replacements,
            )
        )
    _classify_joint_capacity(impacts)
    return OutagePreview(impacts=impacts)


def _shift_utc(instant: datetime | None, delta: timedelta) -> datetime | None:
    if instant is None:
        return None
    zone = planning_zone()
    wall = local_time(instant, zone).replace(tzinfo=None) + delta
    return local_wall_time_to_utc(wall, zone) if delta else instant


def _shift_booking(booking: Assignment, delta: timedelta) -> Assignment:
    start_at = _shift_utc(booking.start_at, delta)
    end_at = _shift_utc(booking.end_at, delta)
    if start_at is not None and end_at is not None:
        assert booking.start_at is not None and booking.end_at is not None
        if end_at - start_at != booking.end_at - booking.start_at:
            raise ValueError("Clock shift changes elapsed booking duration")
    return replace(
        booking,
        start_at=start_at,
        end_at=end_at,
        start_date=booking.start_date + delta if booking.start_date else None,
        end_date=booking.end_date + delta if booking.end_date else None,
    )


async def start_options(
    session: AsyncSession, package_id: UUID, earliest: date
) -> StartOptions:
    """Search the next 30 dates while holding the existing booking pattern fixed."""
    if earliest < planning_today() or earliest > date.max - timedelta(
        days=MAX_WINDOW_DAYS + SEARCH_DAYS
    ):
        raise BusinessRuleError("Choose a supported start date no earlier than today.")
    search_end = earliest + timedelta(days=SEARCH_DAYS - 1)
    result = StartOptions(options=[], rejected=[], search_end=search_end)
    wp = await session.get(WorkPackage, package_id)
    if wp is None or wp.completed_at is not None:
        raise NotFoundError("Active work package", package_id)
    project = await session.get(Project, wp.project_id)
    assert project is not None
    own = list(
        (
            await session.scalars(
                select(Assignment).where(Assignment.work_package_id == wp.id)
            )
        ).all()
    )
    duration = wp.end_date - wp.start_date
    if not timedelta() <= duration < timedelta(days=MAX_WINDOW_DAYS - SEARCH_DAYS + 1):
        raise BusinessRuleError(
            "The package is too long for the interactive search window."
        )
    _validate_window(earliest, search_end + duration)
    ids = {a.resource_id for a in own}
    evidence = await Evidence.load(session, {wp.id}, ids)
    standard = await session.scalar(
        select(WorkWeekProfile).where(WorkWeekProfile.is_default)
    )
    if not own or standard is None:
        result.rejected.append(RejectedStart(start=earliest, reasons=["missing_plan"]))
        return result

    weekdays = {day for day in range(7) if standard.minutes_for_weekday(day) > 0}
    people = await session.scalars(
        select(PersonalResource).where(PersonalResource.id.in_(ids))
    )
    machines = await session.scalars(
        select(InfrastructureResource).where(InfrastructureResource.id.in_(ids))
    )
    resources: dict[UUID, PersonalResource | InfrastructureResource] = {
        row.id: row for row in people.all()
    }
    resources.update({row.id: row for row in machines.all()})
    incoming = (
        await session.execute(
            select(WorkPackageDependency, WorkPackage)
            .join(WorkPackage, WorkPackage.id == WorkPackageDependency.predecessor_id)
            .where(WorkPackageDependency.successor_id == wp.id)
        )
    ).all()
    outgoing = (
        await session.execute(
            select(WorkPackageDependency, WorkPackage)
            .join(WorkPackage, WorkPackage.id == WorkPackageDependency.successor_id)
            .where(WorkPackageDependency.predecessor_id == wp.id)
        )
    ).all()
    if not weekdays:
        result.rejected.append(RejectedStart(start=earliest, reasons=["missing_plan"]))
        return result
    competing = _group(
        [
            row
            for row in await _bookings(session, ids, earliest, search_end + duration)
            if row.work_package_id != wp.id
        ]
    )
    working = WorkingTimeService(session)
    await working.prepare(list(ids), earliest, search_end + duration)
    engine = ConflictService.from_data(
        session=session,
        working_time=working,
        resources=resources,
        assignments=competing,
    )

    def daily_work(day: date) -> bool:
        return day.weekday() in weekdays

    required_days = wp.lead_time_working_days or max(
        1, count_working_days(wp.start_date, wp.end_date, daily_work)
    )
    for offset in range(SEARCH_DAYS):
        day = earliest + offset * DAY
        end = day + duration
        reasons: set[StartReason] = set()
        if day.weekday() not in weekdays:
            reasons.add("not_working_day")
        elif count_working_days(day, end, daily_work) < required_days:
            # Do not silently stretch/reallocate existing bookings over non-workdays.
            reasons.add("lead_time")
        if any(
            (
                bound := earliest_successor_start(
                    p.end_date, dep.lag_working_days, daily_work
                )
            )
            is None
            or day < bound
            for dep, p in incoming
        ) or any(
            (bound := earliest_successor_start(end, dep.lag_working_days, daily_work))
            is None
            or successor.start_date < bound
            for dep, successor in outgoing
        ):
            reasons.add("dependency")
        if not reasons:
            delta = day - wp.start_date
            try:
                shifted = [_shift_booking(a, delta) for a in own]
            except ValueError:
                result.rejected.append(
                    RejectedStart(start=day, reasons=["clock_change"])
                )
                continue
            if any(
                not (span := _occupied_span(a)) or span[0] < day or span[1] > end
                for a in shifted
            ):
                reasons.add("outside_window")
            if not evidence.all_requirements_met(wp, shifted, day, end, weekdays):
                reasons.add("qualifications")
            for rid, group in _group(shifted).items():
                kind = group[0].resource_type
                reason: StartReason = (
                    "personnel_capacity"
                    if kind == ResourceType.personal
                    else "machine_availability"
                )
                if rid not in resources or not resources[rid].is_active:
                    reasons.add(reason)
                    continue
                if any(
                    a.start_at and a.end_at and a.start_at >= a.end_at for a in group
                ):
                    reasons.add(reason)
                    continue
                if await _conflicts(engine, group, competing[rid]):
                    reasons.add(reason)
                if kind == ResourceType.personal:
                    for a in group:
                        assert a.start_date and a.end_date
                        if any(
                            (d := a.start_date + n * DAY).weekday() in weekdays
                            and working.available_minutes(rid, d) == 0
                            for n in range((a.end_date - a.start_date).days + 1)
                        ):
                            reasons.add(reason)
        if reasons:
            result.rejected.append(RejectedStart(start=day, reasons=sorted(reasons)))
        else:
            result.options.append(
                StartOption(
                    start=day,
                    end=end,
                    outside_project_window=day < project.start_date
                    or end > project.end_date,
                    after_commitment=project.committed_delivery_date is not None
                    and end > project.committed_delivery_date,
                )
            )
            if len(result.options) == 3:
                break
    return result
