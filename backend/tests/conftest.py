"""Test fixtures and conftest."""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.models import Application, Base
from app.db.session import get_db
from app.main import app


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"


@pytest_asyncio.fixture
async def db_engine():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
    )
    from app.db.session import _enable_sqlite_foreign_keys

    event.listen(engine.sync_engine, "connect", _enable_sqlite_foreign_keys)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(bind=engine, expire_on_commit=False)() as setup_session:
        setup_session.add(
            Application(
                id="app_demo",
                name="Registration API",
                description="Demo app",
                workspace_key="local_registration_demo",
                repository_revision="abc123",
                monitoring_enabled=True,
                status="degraded",
                supported_errors='["NullReferenceError","ValidationError"]',
            )
        )
        await setup_session.commit()
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def db_session(db_engine):
    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False, autoflush=False)
    async with factory() as session:
        yield session


@pytest_asyncio.fixture
async def client(db_session):
    """AsyncClient with in-memory SQLite database override."""

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db

    # Seed demo settings; the application row is created by the database fixture.
    from app.db.models import Setting

    db_session.add(Setting(key="monitoring_interval_seconds", value_json="5"))
    db_session.add(Setting(key="max_candidate_revisions", value_json="2"))
    await db_session.commit()

    from app.core.security import create_session_token

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies={
            "sentinel_session": create_session_token("demo_reviewer", role="reviewer"),
            "csrf_token": "test_csrf",
        },
        headers={"X-CSRF-Token": "test_csrf"},
    ) as ac:
        yield ac

    app.dependency_overrides.clear()


@pytest.fixture
def legacy_repair_adapter():
    """Register a deterministic adapter for tests explicitly exercising legacy workflow."""
    from app.agents.registry import AgentOutput, AgentProtocol, AgentType, get_registry
    from app.services.apply import compute_patch_hash

    class LegacyRepairAdapter(AgentProtocol):
        agent_type = AgentType.REPAIR
        name = "Offline legacy test adapter"
        owner = "tests"
        responsibility = "Produce a legacy candidate for workflow tests"
        inputs = []
        outputs = []

        async def execute(self, inp):
            diff = (
                "--- a/src/registration.py\n"
                "+++ b/src/registration.py\n"
                "@@ -4 +4,2 @@\n"
                '-    name = payload["profile"]["name"]\n'
                '+    profile = payload.get("profile") or {}\n'
                '+    name = profile.get("name", "Guest")\n'
            )
            return AgentOutput(
                success=True,
                data={
                    "diff": diff,
                    **{
                        key: inp.extra[key]
                        for key in (
                            "candidate_id",
                            "repair_invocation_id",
                            "incident_id",
                            "workflow_run_id",
                            "testing_run_id",
                            "trust_context",
                        )
                    },
                    "patch_hash": compute_patch_hash(diff),
                    "changed_files": ["src/registration.py"],
                    "rationale": "Guard a missing profile in the isolated test workspace.",
                    "base_revision": inp.repository_revision,
                },
            )

    registry = get_registry()
    original = registry.get(AgentType.REPAIR)
    registry.register(LegacyRepairAdapter())
    try:
        yield
    finally:
        registry.register(original)
