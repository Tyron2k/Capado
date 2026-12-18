"""Read-only planning scenario responses."""

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

StartReason = Literal[
    "missing_plan",
    "not_working_day",
    "personnel_capacity",
    "machine_availability",
    "qualifications",
    "dependency",
    "lead_time",
    "clock_change",
    "outside_window",
]


class ScenarioResource(BaseModel):
    """Machine reference for picker and preview."""

    id: UUID
    name: str


JointCapacity = Literal["available", "insufficient", "unchecked"]


class OutageImpact(BaseModel):
    """One affected booking and independently checked options."""

    assignment_id: UUID
    work_package_name: str
    project_name: str
    start_at: datetime
    end_at: datetime
    commitment: date | None
    commitment_at_risk: bool
    joint_capacity: JointCapacity
    replacements: list[ScenarioResource]


class OutagePreview(BaseModel):
    """Affected bookings, without a change to the live plan."""

    impacts: list[OutageImpact]


class StartOption(BaseModel):
    """Feasible dates for the unchanged booking pattern."""

    start: date
    end: date
    outside_project_window: bool
    after_commitment: bool


class RejectedStart(BaseModel):
    """Reasons a candidate date did not pass the checks."""

    start: date
    reasons: list[StartReason]


class StartOptions(BaseModel):
    """Bounded search result for one package."""

    options: list[StartOption]
    rejected: list[RejectedStart]
    search_end: date
