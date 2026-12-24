"""Integration tests for MonitoringAgentAdapter and ManagerAgent log ingestion."""

from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.agents.monitoring_adapter import MonitoringAgentAdapter
from backend.app.agents.registry import AgentRegistry, AgentType
from backend.app.db.models import Application
from backend.app.services.manager import ManagerAgent


@pytest.mark.asyncio
async def test_registry_uses_monitoring_agent_adapter():
    registry = AgentRegistry()
    agent = registry.get(AgentType.MONITORING)
    assert isinstance(agent, MonitoringAgentAdapter)


@pytest.mark.asyncio
async def test_ingest_application_log_persists_redacted_incident_and_deduplicates(db_session: AsyncSession):
    app = Application(id="app_mon_test", name="Mon Test App", workspace_key="demo", monitoring_enabled=True)
    db_session.add(app)
    await db_session.flush()

    manager = ManagerAgent(db_session)
    raw_log = {
        "source_event_id": "evt_mon_1",
        "timestamp": datetime.now(UTC).isoformat(),
        "level": "ERROR",
        "message": "Database connection failed with password=supersecret",
        "app_id": "app_mon_test",
        "repository_revision": "rev_1",
    }

    inc1, created1 = await manager.ingest_application_log(raw_log)
    assert inc1 is not None
    assert created1 is True
    assert "supersecret" not in inc1.message
    assert "supersecret" not in inc1.source_log

    # Duplicate log returns existing incident without creating a second row
    inc2, created2 = await manager.ingest_application_log(raw_log)
    assert inc2 is not None
    assert created2 is False
    assert inc2.id == inc1.id


@pytest.mark.asyncio
async def test_info_and_warning_logs_ignored(db_session: AsyncSession):
    app = Application(id="app_mon_ignore", name="Mon Ignore App", workspace_key="demo", monitoring_enabled=True)
    db_session.add(app)
    await db_session.flush()

    manager = ManagerAgent(db_session)
    inc, created = await manager.ingest_application_log(
        {
            "source_event_id": "evt_info_1",
            "timestamp": datetime.now(UTC).isoformat(),
            "level": "INFO",
            "message": "Health check passed",
            "app_id": "app_mon_ignore",
        }
    )
    assert inc is None
    assert created is False


@pytest.mark.asyncio
async def test_failed_manager_ingestion_remains_retryable(db_session: AsyncSession, monkeypatch):
    app = Application(id="app_mon_retry", name="Mon Retry App", workspace_key="demo", monitoring_enabled=True)
    db_session.add(app)
    await db_session.flush()

    manager = ManagerAgent(db_session)
    orig = manager.create_or_deduplicate_incident
    calls = {"count": 0}

    async def flaky_create(**kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("Transient DB error")
        return await orig(**kwargs)

    monkeypatch.setattr(manager, "create_or_deduplicate_incident", flaky_create)

    raw_log = {
        "source_event_id": "evt_retry_1",
        "timestamp": datetime.now(UTC).isoformat(),
        "level": "ERROR",
        "message": "Database connection failed",
        "app_id": "app_mon_retry",
        "repository_revision": "rev_1",
    }

    with pytest.raises(RuntimeError, match="Transient DB error"):
        await manager.ingest_application_log(raw_log)

    # Retry succeeds because fingerprint was not marked seen on failure
    inc, created = await manager.ingest_application_log(raw_log)
    assert inc is not None
    assert created is True


@pytest.mark.asyncio
async def test_http_log_ingestion_endpoint_flow(client):
    log_payload = {
        "source_event_id": "evt_http_1",
        "timestamp": datetime.now(UTC).isoformat(),
        "level": "ERROR",
        "message": "Database connection failed with password=topsecret",
    }

    # 1. Successful ingestion on seeded app_demo (monitoring_enabled=True)
    resp = await client.post("/api/v1/applications/app_demo/logs", json=log_payload)
    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["created"] is True
    assert body["ignored"] is False
    assert "topsecret" not in body["incident"]["message"]

    # 2. Duplicate log submission returns created=False with same incident ID
    dup_resp = await client.post("/api/v1/applications/app_demo/logs", json=log_payload)
    assert dup_resp.status_code == 200
    assert dup_resp.json()["data"]["created"] is False
    assert dup_resp.json()["data"]["incident"]["id"] == body["incident"]["id"]

    # 3. Unknown application returns 404
    missing_resp = await client.post("/api/v1/applications/app_unknown/logs", json=log_payload)
    assert missing_resp.status_code == 404

    # 4. Disabled monitoring returns 409
    stop_resp = await client.post("/api/v1/applications/app_demo/monitoring/stop")
    assert stop_resp.status_code == 200
    disabled_resp = await client.post("/api/v1/applications/app_demo/logs", json=log_payload)
    assert disabled_resp.status_code == 409


@pytest.mark.asyncio
async def test_http_log_ingestion_requires_auth_and_csrf(client):
    log_payload = {
        "source_event_id": "evt_http_sec",
        "timestamp": datetime.now(UTC).isoformat(),
        "level": "ERROR",
        "message": "Database connection failed",
    }

    # Missing CSRF header -> 403
    no_csrf = await client.post(
        "/api/v1/applications/app_demo/logs",
        json=log_payload,
        headers={"X-CSRF-Token": "wrong-token"},
    )
    assert no_csrf.status_code == 403

    # Missing session cookie (with valid CSRF) -> 401
    client.cookies.delete("sentinel_session")
    no_auth = await client.post("/api/v1/applications/app_demo/logs", json=log_payload)
    assert no_auth.status_code == 401
