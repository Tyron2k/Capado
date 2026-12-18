"""Authenticated read-only planning what-if checks."""

from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.models.user import User
from app.schemas.planning_readiness import PlanningWorkPackage
from app.schemas.planning_scenarios import OutagePreview, ScenarioResource, StartOptions
from app.services.permissions import get_current_user
from app.services.planning_scenarios import (
    machine_outage,
    scenario_machines,
    scenario_packages,
    start_options,
)

router = APIRouter(prefix="/planning/scenarios", tags=["Planning scenarios"])


@router.get("/machines")
async def list_scenario_machines(
    session: AsyncSession = Depends(get_session),
    _current_user: User = Depends(get_current_user),
) -> list[ScenarioResource]:
    """List existing infrastructure for the outage picker."""
    return await scenario_machines(session)


@router.get("/work-packages")
async def list_scenario_packages(
    session: AsyncSession = Depends(get_session),
    _current_user: User = Depends(get_current_user),
) -> list[PlanningWorkPackage]:
    """List current work packages for the start-date picker."""
    return await scenario_packages(session)


@router.get("/machine-outage")
async def preview_machine_outage(
    resource_id: UUID,
    start: date,
    end: date,
    session: AsyncSession = Depends(get_session),
    _current_user: User = Depends(get_current_user),
) -> OutagePreview:
    """Check a hypothetical outage against current bookings."""
    return await machine_outage(session, resource_id, start, end)


@router.get("/start-options")
async def preview_start_options(
    work_package_id: UUID,
    earliest: date,
    session: AsyncSession = Depends(get_session),
    _current_user: User = Depends(get_current_user),
) -> StartOptions:
    """Check possible starts without changing bookings."""
    return await start_options(session, work_package_id, earliest)
