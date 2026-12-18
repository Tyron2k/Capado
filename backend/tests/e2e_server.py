"""Own a disposable PostgreSQL/API lifetime for actual browser workflows.

No public test endpoint, production credentials, or existing database is used.
"""

import asyncio
import base64
import json
import os
import signal
import subprocess
import sys
import tempfile
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import asyncpg
import httpx
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT.parent / "frontend" / ".e2e-state.json"
PASSWORD = "browser-tests-only"


def environment(url):
    # Allowlist excludes inherited SMTP/OIDC/developer configuration.
    return {
        "PATH": os.environ["PATH"],
        "HOME": os.environ["HOME"],
        "PYTHONPATH": str(ROOT),
        "ENVIRONMENT": "test",
        # All browser cases share one loopback client and one API process.
        "AUTH_RATE_LIMIT_MAX_REQUESTS": "100",
        "DATABASE_URL": url,
        "JWT_SECRET_KEY": "capado-browser-tests-only-never-production-credentials",
        "CORS_ORIGINS": '["http://127.0.0.1:38600"]',
        "PYTHONUNBUFFERED": "1",
        "OIDC_ISSUER_URL": "http://127.0.0.1:38602",
        "OIDC_CLIENT_ID": "browser-test-client",
        "OIDC_CLIENT_SECRET": "browser-tests-only",
        "OIDC_REDIRECT_URI": "http://127.0.0.1:38600/api/auth/oidc/callback",
        "FRONTEND_URL": "http://127.0.0.1:38600",
    }


def guarded_url(value):
    url = make_url(value)
    if url.host != "127.0.0.1" or not (url.database or "").startswith("capado_e2e_"):
        raise ValueError("Refusing to reset outside the disposable E2E namespace")
    return url


async def seed(value, *, editor_has_projects=True):
    guarded_url(value)
    os.environ.update(environment(value))
    # Import after configuration; use actual application models and auth.
    from sqlalchemy import select, text

    import app.models
    from app.database import async_session_factory, engine
    from app.models.base import ORMModel
    from app.models.calendar import WorkWeekProfile
    from app.models.project import Project, WorkPackage
    from app.models.resource import PersonalResource
    from app.models.resource_group import ResourceGroup
    from app.models.user import User
    from app.services.auth_service import create_access_token, hash_password

    today = datetime.now(UTC).astimezone(ZoneInfo("Europe/Berlin")).date()
    start = today - timedelta(days=today.weekday())
    end = start + timedelta(days=4)
    async with async_session_factory() as session:
        # Whole owned DB, in one transaction, blocking scheduler writes too.
        names = ", ".join(
            f'"{table.name}"' for table in ORMModel.metadata.sorted_tables
        )
        await session.execute(text(f"TRUNCATE {names} CASCADE"))
        group = ResourceGroup(name="Browser team")
        profile = WorkWeekProfile(name="Browser standard", is_default=True)
        session.add_all([group, profile])
        await session.flush()
        person = PersonalResource(name="Browser Person", group_id=group.id)
        owned = Project(name="Owned project", start_date=start, end_date=end)
        foreign = Project(name="Foreign project", start_date=start, end_date=end)
        session.add_all([person, owned, foreign])
        await session.flush()
        session.add_all(
            [
                WorkPackage(
                    name="Owned package",
                    project_id=owned.id,
                    start_date=start,
                    end_date=end,
                ),
                WorkPackage(
                    name="Second package",
                    project_id=owned.id,
                    start_date=start,
                    end_date=end,
                ),
                WorkPackage(
                    name="Foreign package",
                    project_id=foreign.id,
                    start_date=start,
                    end_date=end,
                ),
                User(
                    email="admin@example.test",
                    name="Browser Admin",
                    role="admin",
                    password_hash=hash_password(PASSWORD),
                    must_change_password=False,
                ),
                User(
                    email="editor@example.test",
                    name="Browser Editor",
                    role="editor",
                    password_hash=hash_password(PASSWORD),
                    must_change_password=False,
                    scope_group_ids=[group.id],
                    scope_project_ids=[owned.id] if editor_has_projects else [],
                ),
            ]
        )
        await session.commit()
        editor = await session.scalar(
            select(User).where(User.email == "editor@example.test")
        )
        data = json.loads(STATE.read_text())
        data.update(
            start=str(start), end=str(end), foreign=str(foreign.id), owned=str(owned.id)
        )
        data["expired_access_token"] = create_access_token(
            user_id=editor.id,
            role=editor.role,
            scopes={},
            email=editor.email,
            expires_delta=timedelta(seconds=-60),
        )
        from tests.logo_fixtures import ACTIVE_SVG, RASTER_LOGOS

        data["active_svg"] = base64.b64encode(ACTIVE_SVG).decode()
        data["raster_logos"] = {
            mime: base64.b64encode(content).decode()
            for mime, content in RASTER_LOGOS.items()
        }
        STATE.write_text(json.dumps(data))
    await engine.dispose()


async def serve():
    with tempfile.NamedTemporaryFile(
        mode="w+", prefix="capado-e2e-api-", suffix=".log"
    ) as api_log:
        await _serve(api_log)


async def _serve(api_log):
    name = f"capado-e2e-{uuid4().hex[:12]}"
    database = f"capado_e2e_{uuid4().hex}"
    api = None
    provider = None
    stop = asyncio.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(signum, stop.set)
    try:
        subprocess.run(
            [
                "docker",
                "run",
                "--detach",
                "--name",
                name,
                "--label",
                "capado.e2e=true",
                "-e",
                "POSTGRES_USER=browser",
                "-e",
                f"POSTGRES_PASSWORD={PASSWORD}",
                "-e",
                f"POSTGRES_DB={database}",
                "-p",
                "127.0.0.1::5432",
                os.environ.get("CAPADO_E2E_POSTGRES_IMAGE", "postgres:18"),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        port = (
            subprocess.check_output(["docker", "port", name, "5432/tcp"], text=True)
            .strip()
            .split(":")[-1]
        )
        url = f"postgresql+asyncpg://browser:{PASSWORD}@127.0.0.1:{port}/{database}"
        for _ in range(120):
            try:
                connection = await asyncpg.connect(url.replace("+asyncpg", ""))
                await connection.close()
                break
            except (OSError, asyncpg.PostgresError):
                await asyncio.sleep(0.25)
        else:
            raise RuntimeError("Disposable PostgreSQL did not become ready")
        STATE.write_text(
            json.dumps({"url": url, "container": name, "api_log": api_log.name})
        )
        provider = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "uvicorn",
            "tests.oidc_provider:app",
            "--host",
            "127.0.0.1",
            "--port",
            "38602",
            cwd=ROOT,
            env=environment(url),
        )
        async with httpx.AsyncClient() as client:
            for _ in range(120):
                try:
                    result = await client.get(
                        "http://127.0.0.1:38602/.well-known/openid-configuration"
                    )
                    result.raise_for_status()
                    break
                except httpx.HTTPError:
                    await asyncio.sleep(0.25)
            else:
                raise RuntimeError("Disposable OIDC provider did not become ready")
        api = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            "38601",
            cwd=ROOT,
            env=environment(url),
            stdout=api_log,
            stderr=subprocess.STDOUT,
        )
        waiter = asyncio.create_task(stop.wait())
        process = asyncio.create_task(api.wait())
        await asyncio.wait([waiter, process], return_when=asyncio.FIRST_COMPLETED)
        waiter.cancel()
        if api.returncode is not None and not stop.is_set():
            raise RuntimeError(f"API exited unexpectedly ({api.returncode})")
    finally:
        for process in (api, provider):
            if process and process.returncode is None:
                process.terminate()
                with suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), timeout=5)
                if process.returncode is None:
                    process.kill()
                    await process.wait()
        subprocess.run(
            ["docker", "rm", "--force", name], check=False, stdout=subprocess.DEVNULL
        )
        api_log.seek(0)
        sys.stdout.write(api_log.read())
        STATE.unlink(missing_ok=True)


async def seed_legacy_logo():
    """Preserve an old active SVG in the guarded, disposable browser database."""
    value = json.loads(STATE.read_text())["url"]
    guarded_url(value)
    os.environ.update(environment(value))
    from app.database import async_session_factory, engine
    from app.services.settings_service import get_organization_settings_with_logo
    from tests.logo_fixtures import ACTIVE_SVG

    async with async_session_factory() as session:
        settings = await get_organization_settings_with_logo(session)
        settings.logo_data = ACTIVE_SVG
        settings.logo_mime_type = "image/svg+xml"
        await session.commit()
    await engine.dispose()


async def seed_planning_reference(scenario):
    """Reset only the owned browser DB to one shared, fictional planning task."""
    value = json.loads(STATE.read_text())["url"]
    await seed(value)
    from app.database import async_session_factory, engine
    from app.models.assignment import Assignment
    from app.models.resource import ResourceType
    from app.services.conflict_refresh import refresh_resources
    from tests.planning_reference import MONDAY, _clock, _seed_plan

    async with async_session_factory() as session:
        plan = await _seed_plan(session)
        extra = None
        if scenario == "scenarios":
            from app.models.project import Project

            project = await session.get(Project, plan.package.project_id)
            project.end_date = MONDAY + timedelta(days=30)
            project.committed_delivery_date = project.end_date
            for held in [*plan.crew_qualifications, plan.machine_qualification]:
                held.valid_until = MONDAY + timedelta(days=20)
        elif scenario == "staffing":
            await session.delete(plan.crew_bookings[1])
        elif scenario == "qualification":
            plan.crew_qualifications[0].level = 2
        elif scenario == "machine":
            extra = Assignment(
                resource_id=plan.machine.id,
                resource_type=ResourceType.infrastructure,
                work_package_id=plan.package.id,
                start_at=_clock(MONDAY, 21),
                end_at=_clock(MONDAY + timedelta(days=1), 1),
            )
            session.add(extra)
        elif scenario == "overnight":
            plan.machine_booking.start_at = _clock(MONDAY + timedelta(days=2), 21)
            plan.machine_booking.end_at = _clock(MONDAY + timedelta(days=3), 1)
        elif scenario == "replacement":
            from app.models.resource import InfrastructureResource, PersonalResource
            from app.models.skill import (
                InfrastructureResourceSkill,
                PersonalResourceSkill,
            )

            plan.machine_qualification.level = 1
            machine = InfrastructureResource(
                name="Replacement crane", group_id=plan.machine.group_id
            )
            person = PersonalResource(
                name="Available person", group_id=plan.people[0].group_id
            )
            session.add_all([machine, person])
            await session.flush()
            session.add_all(
                [
                    InfrastructureResourceSkill(
                        resource_id=machine.id,
                        skill_attribute_id=plan.machine_qualification.skill_attribute_id,
                        level=3,
                    ),
                    PersonalResourceSkill(
                        resource_id=person.id,
                        skill_attribute_id=plan.crew_qualifications[
                            0
                        ].skill_attribute_id,
                        level=3,
                    ),
                ]
            )
        else:
            raise ValueError("Unknown reference scenario")
        await session.commit()
        await refresh_resources(session, plan.resource_ids)
        data = json.loads(STATE.read_text())
        data.update(
            planning_package=str(plan.package.id),
            planning_project=str(plan.package.project_id),
            planning_machine=str(plan.machine.id),
            planning_extra=str(extra.id) if extra else None,
        )
        STATE.write_text(json.dumps(data))
    await engine.dispose()


if __name__ == "__main__":
    if sys.argv[1:] == ["serve"]:
        asyncio.run(serve())
    elif sys.argv[1:] in (["reset"], ["reset-first-project"]):
        asyncio.run(
            seed(
                json.loads(STATE.read_text())["url"],
                editor_has_projects=sys.argv[1] == "reset",
            )
        )
    elif sys.argv[1:] == ["legacy-logo"]:
        asyncio.run(seed_legacy_logo())
    elif len(sys.argv) == 3 and sys.argv[1] == "planning-reference":
        asyncio.run(seed_planning_reference(sys.argv[2]))
    else:
        raise SystemExit(
            "Usage: python -m tests.e2e_server {serve|reset|reset-first-project|legacy-logo}"
        )
