"""A handover uses a stable PostgreSQL view when the plan changes mid-read."""

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.project import Project
from app.services.baseline_service import BaselineService
from tests.test_utc_migration_postgres import (
    BASELINE,
    PROJECT,
    legacy_database,  # noqa: F401
    migrate,
)


async def test_handover_sees_only_commits_before_the_snapshot(
    legacy_database, monkeypatch
):
    url, engine = legacy_database
    result = await migrate(url, "head")
    assert result.returncode == 0, result.stderr
    async with AsyncSession(engine) as api, AsyncSession(engine) as writer:
        service = BaselineService(api)
        legacy = await service.diff(BASELINE)
        assert legacy.handover.cleared_capacity_windows is None
        baseline, _ = await service.create_baseline("Before")
        baseline_id = baseline.id
        original = BaselineService.get_baseline
        writer_committed = False

        async def change_after_baseline_read(self, baseline_id):
            nonlocal writer_committed
            baseline = await original(self, baseline_id)
            if not writer_committed:
                await writer.execute(
                    sa.update(Project).where(Project.id == PROJECT).values(name="Later")
                )
                await writer.commit()
                writer_committed = True
            return baseline

        monkeypatch.setattr(BaselineService, "get_baseline", change_after_baseline_read)
        first = await service.diff(baseline_id)
        assert writer_committed
        assert not first.has_drift

        second = await service.diff(baseline_id)
        project = next(row for row in second.changed if row.entity_type == "projects")
        assert project.entity_id == PROJECT
        assert project.changes["name"] == {
            "baseline": "Migration test",
            "current": "Later",
        }
