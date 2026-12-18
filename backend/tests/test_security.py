"""Tests for reviewer authentication, CSRF enforcement, Idempotency-Key, and approval safety gates."""

from __future__ import annotations

import json
import tempfile
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_session_token
from app.db.models import (
    ApprovalDecision,
    Artifact,
    Incident,
    IncidentEvent,
    PatchCandidate,
    RegisteredRevision,
    ValidationResult,
)
from app.db.session import get_db
from app.diagnosis.repository import ManagerDiagnosisStore
from app.main import app
from app.services.apply import compute_patch_hash
from app.services.blob_store import ContentAddressedBlobStore
from app.services.manager import ManagerAgent

pytestmark = pytest.mark.asyncio


async def test_operational_sqlite_connection_enforces_foreign_keys(db_session: AsyncSession):
    db_session.add(IncidentEvent(incident_id="missing-incident", event_type="invalid_fk"))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def _seed_validated_candidate(client: AsyncClient, db_session: AsyncSession) -> tuple[str, PatchCandidate]:
    """Seed downstream patch approval state without assuming Diagnosis stub execution is trusted."""
    created = await client.post(
        "/api/v1/incidents",
        json={
            "application_id": "app_demo",
            "source_event_id": f"evt_{uuid.uuid4().hex[:8]}",
            "fingerprint": f"fp_{uuid.uuid4().hex[:12]}",
            "severity": "high",
            "error_type": "NullReferenceError",
            "message": "Patch approval API fixture",
            "repository_revision": "abc123",
        },
    )
    incident_id = created.json()["data"]["id"]
    with tempfile.TemporaryDirectory() as blob_root:
        store = ManagerDiagnosisStore(db_session, ContentAddressedBlobStore(blob_root))
        repository = await ManagerAgent(db_session).register_repository(
            application_id="app_demo", slug=f"approval-{uuid.uuid4().hex[:8]}"
        )
        revision = await ManagerAgent(db_session).register_immutable_revision(
            application_id="app_demo",
            repository_id=repository.id,
            repository_revision="abc123",
            files={"src/example.py": b"old\n"},
            blob_store=store.blob_store,
        )
    registered_revision = await db_session.get(RegisteredRevision, revision.revision_id)
    incident = await db_session.get(Incident, incident_id)
    incident.repository_id = repository.id
    incident.revision_id = revision.revision_id
    incident.snapshot_id = revision.snapshot_id
    manager = ManagerAgent(db_session)
    run = await manager.start_run(incident_id, "test_setup")
    incident = await db_session.get(Incident, incident_id)
    incident.status = "awaiting_approval"
    incident.current_stage = "awaiting_approval"
    run.state = "awaiting_approval"
    diff = "--- a/src/example.py\n+++ b/src/example.py\n@@ -1 +1 @@\n-old\n+new\n"
    patch_hash = compute_patch_hash(diff)
    artifact = Artifact(
        kind="diff",
        storage_key=f"diff_{incident_id}_v1",
        sha256=patch_hash,
        content_type="text/plain",
        size_bytes=len(diff.encode("utf-8")),
        content=diff,
        is_immutable=False,
    )
    db_session.add(artifact)
    await db_session.flush()
    candidate = PatchCandidate(
        id=str(uuid.uuid4()),
        incident_id=incident_id,
        run_id=run.id,
        version=1,
        base_revision="abc123",
        revision_id=revision.revision_id,
        snapshot_id=revision.snapshot_id,
        repository_id=repository.id,
        repository_trust_generation=1,
        revision_validation_id=registered_revision.active_validation_id,
        revision_validation_epoch=registered_revision.validation_epoch,
        testing_run_id=f"test_{uuid.uuid4().hex[:12]}",
        patch_hash=patch_hash,
        diff_artifact_id=artifact.id,
        diff_content=diff,
        changed_files_json='["src/example.py"]',
        rationale="Test fixture",
        status="validated",
    )
    db_session.add(candidate)
    db_session.add(
        IncidentEvent(
            incident_id=incident_id,
            run_id=run.id,
            event_type="validating",
            actor_type="system",
            actor_id="manager",
            payload_json=json.dumps({"candidate_id": candidate.id, "version": 1, "patch_hash": patch_hash}),
        )
    )
    db_session.add(
        ValidationResult(
            candidate_id=candidate.id,
            testing_run_id=candidate.testing_run_id,
            workflow_run_id=run.id,
            repository_id=repository.id,
            repository_trust_generation=1,
            revision_id=revision.revision_id,
            snapshot_id=revision.snapshot_id,
            revision_validation_id=registered_revision.active_validation_id,
            revision_validation_epoch=registered_revision.validation_epoch,
            testing_attempt_number=1,
            is_final_attempt=True,
            patch_hash=candidate.patch_hash,
            status="passed",
            checks_json=json.dumps([{"name": "fixture", "status": "passed", "exit_code": 0}]),
        )
    )
    await db_session.commit()
    return incident_id, candidate


async def test_auth_login_logout(client: AsyncClient):
    """Reviewer can login and logout cleanly."""
    from app.core.config import get_settings

    settings = get_settings()
    settings.reviewer_username = "alice_reviewer"
    settings.reviewer_password = "test-reviewer-secret"
    res = await client.post(
        "/api/v1/auth/login",
        json={"username": "alice_reviewer", "password": "test-reviewer-secret", "role": "admin"},
    )
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["actor_id"] == "alice_reviewer"
    assert data["role"] == "reviewer"
    assert data["authenticated"] is True

    # Check /me
    me_res = await client.get("/api/v1/auth/me")
    assert me_res.status_code == 200

    # Logout
    logout_res = await client.post("/api/v1/auth/logout")
    assert logout_res.status_code == 200


async def test_login_requires_server_configured_credentials_and_ignores_requested_role(client: AsyncClient):
    response = await client.post(
        "/api/v1/auth/login",
        json={"username": "intruder", "password": "wrong", "role": "reviewer"},
    )
    assert response.status_code == 401


async def test_configured_operator_cannot_request_reviewer_role(client: AsyncClient):
    from app.core.config import get_settings

    settings = get_settings()
    settings.operator_username = "configured_operator"
    settings.operator_password = "test-operator-secret"
    response = await client.post(
        "/api/v1/auth/login",
        json={
            "username": "configured_operator",
            "password": "test-operator-secret",
            "role": "reviewer",
        },
    )
    assert response.status_code == 200
    assert response.json()["data"]["role"] == "operator"
    assert "diagnosis:review" not in response.json()["data"]["permissions"]


async def test_development_request_does_not_get_automatic_reviewer(client: AsyncClient):
    client.cookies.delete("sentinel_session")
    me = await client.get("/api/v1/auth/me")
    assert me.status_code == 401
    for path, body in (
        (
            "/api/v1/incidents/inc_missing/diagnosis/review",
            {
                "diagnosis_id": "diag_missing",
                "run_id": "run_missing",
                "repository_revision": "abc123",
                "diagnosis_sha256": "a" * 64,
                "decision": "approve",
            },
        ),
        (
            "/api/v1/incidents/inc_missing/decision",
            {
                "candidate_id": "patch_missing",
                "patch_hash": "sha256:" + "a" * 64,
                "base_revision": "abc123",
                "decision": "approve",
            },
        ),
        (
            "/api/v1/incidents/inc_missing/apply",
            {
                "candidate_id": "patch_missing",
                "patch_hash": "sha256:" + "a" * 64,
                "base_revision": "abc123",
            },
        ),
    ):
        response = await client.post(path, json=body)
        assert response.status_code == 401
    repair = await client.post("/api/v1/incidents/inc_missing/workflow/repair")
    assert repair.status_code == 401


async def test_unauthenticated_caller_cannot_obtain_permissions_in_production(client: AsyncClient, monkeypatch):
    from app.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "development_auto_reviewer_session", False)
    client.cookies.delete("sentinel_session")
    assert (await client.get("/api/v1/auth/me")).status_code == 401
    assert (await client.post("/api/v1/incidents/inc_missing/workflow/repair")).status_code == 401
    assert (
        await client.post(
            "/api/v1/incidents/inc_missing/apply",
            json={"candidate_id": "c1", "patch_hash": "sha256:" + "a" * 64, "base_revision": "abc123"},
        )
    ).status_code == 401


async def test_automatic_reviewer_is_opt_in_development_only(client: AsyncClient, monkeypatch):
    from app.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "development_auto_reviewer_session", True)
    monkeypatch.setattr(settings, "app_env", "development")
    client.cookies.delete("sentinel_session")
    response = await client.get("/api/v1/health")
    assert "sentinel_session" in response.cookies
    assert "csrf_token" in response.cookies
    me = await client.get("/api/v1/auth/me")
    assert me.status_code == 200
    assert me.json()["data"]["role"] == "reviewer"

    monkeypatch.setattr(settings, "app_env", "production")
    client.cookies.delete("sentinel_session")
    client.cookies.delete("csrf_token")
    production_response = await client.get("/api/v1/health")
    assert "sentinel_session" not in production_response.cookies


async def test_tampered_session_claim_is_rejected(client: AsyncClient):
    token = create_session_token("forged_user", role="reviewer")
    client.cookies.set("sentinel_session", token.replace("reviewer", "admin"))
    response = await client.get("/api/v1/auth/me")
    assert response.status_code == 401


async def test_csrf_mismatch_rejected(db_session: AsyncSession):
    """CSRF mismatch raises 403 Forbidden."""

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies={"csrf_token": "valid_token", "sentinel_session": create_session_token("reviewer1", role="reviewer")},
        headers={"X-CSRF-Token": "wrong_token"},
    ) as ac:
        r = await ac.post(
            "/api/v1/incidents/inc_fake/decision",
            json={
                "candidate_id": "c1",
                "patch_hash": "sha256:fake",
                "base_revision": "abc123",
                "decision": "approve",
            },
        )
        assert r.status_code == 403

    app.dependency_overrides.clear()


async def test_viewer_cannot_submit_diagnosis_review(client: AsyncClient):
    client.cookies.set("sentinel_session", create_session_token("viewer1", role="viewer"))
    response = await client.post(
        "/api/v1/incidents/inc_missing/diagnosis/review",
        json={
            "diagnosis_id": "diag_missing",
            "run_id": "run_missing",
            "repository_revision": "abc123",
            "diagnosis_sha256": "a" * 64,
            "decision": "approve",
        },
    )
    assert response.status_code == 403


async def test_operator_cannot_submit_diagnosis_review(client: AsyncClient):
    client.cookies.set("sentinel_session", create_session_token("operator1", role="operator"))
    response = await client.post(
        "/api/v1/incidents/inc_missing/diagnosis/review",
        json={
            "diagnosis_id": "diag_missing",
            "run_id": "run_missing",
            "repository_revision": "abc123",
            "diagnosis_sha256": "a" * 64,
            "decision": "approve",
        },
    )
    assert response.status_code == 403


async def test_viewer_cannot_dispatch_repair(client: AsyncClient):
    client.cookies.set("sentinel_session", create_session_token("viewer_only", role="viewer"))
    response = await client.post("/api/v1/incidents/inc_missing/workflow/repair")
    assert response.status_code == 403


async def test_viewer_cannot_start_or_cancel_workflow(client: AsyncClient):
    client.cookies.set("sentinel_session", create_session_token("viewer_run", role="viewer"))
    start = await client.post("/api/v1/incidents/inc_missing/runs")
    cancel = await client.post("/api/v1/incidents/inc_missing/workflow/cancel")
    assert start.status_code == 403
    assert cancel.status_code == 403


async def test_reviewer_can_start_and_cancel_workflow(client: AsyncClient):
    created = await client.post(
        "/api/v1/incidents",
        json={
            "application_id": "app_demo",
            "source_event_id": f"evt_{uuid.uuid4().hex[:8]}",
            "fingerprint": f"fp_{uuid.uuid4().hex[:12]}",
            "severity": "high",
            "error_type": "NullReferenceError",
            "message": "Workflow permission API fixture",
            "repository_revision": "abc123",
        },
    )
    incident_id = created.json()["data"]["id"]
    started = await client.post(f"/api/v1/incidents/{incident_id}/runs")
    assert started.status_code == 200, started.text
    cancelled = await client.post(f"/api/v1/incidents/{incident_id}/workflow/cancel")
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["data"]["status"] == "cancelled"


async def test_run_all_and_direct_repair_stop_without_diagnosis_review(
    client: AsyncClient,
    db_session: AsyncSession,
    tmp_path,
    monkeypatch,
):
    from app.agents.registry import AgentType, get_registry

    from .test_diagnosis_supervisor import _registered_incident, _Worker

    # 1. Without a trusted Diagnosis worker, run-all stops at manual_review and Repair conflicts.
    created = await client.post(
        "/api/v1/incidents",
        json={
            "application_id": "app_demo",
            "source_event_id": "evt_review_gate",
            "fingerprint": "fp_review_gate",
            "severity": "high",
            "error_type": "NullReferenceError",
            "message": "Diagnosis review gate test",
            "repository_revision": "abc123",
        },
    )
    incident_id = created.json()["data"]["id"]
    result = await client.post(f"/api/v1/incidents/{incident_id}/workflow/run-all")
    assert result.status_code == 200
    assert result.json()["data"]["status"] == "manual_review"

    direct_repair = await client.post(f"/api/v1/incidents/{incident_id}/workflow/repair")
    assert direct_repair.status_code == 409
    assert direct_repair.json()["error"]["code"] == "CONFLICT"

    # 2. With a trusted Diagnosis worker, run-all stops at awaiting_diagnosis_review and Repair requires approval.
    trusted_inc, _, _, blob_store = await _registered_incident(db_session, tmp_path, start_run=False)
    monkeypatch.setattr("app.services.diagnosis_supervisor.ContentAddressedBlobStore", lambda: blob_store)
    registry = get_registry()
    original = registry.get(AgentType.DIAGNOSIS)
    try:
        registry.register_diagnosis_worker(_Worker())
        trusted_run = await client.post(f"/api/v1/incidents/{trusted_inc.id}/workflow/run-all")
        assert trusted_run.status_code == 200, trusted_run.text
        assert trusted_run.json()["data"]["status"] == "awaiting_diagnosis_review"

        blocked_repair = await client.post(f"/api/v1/incidents/{trusted_inc.id}/workflow/repair")
        assert blocked_repair.status_code == 409
        assert blocked_repair.json()["error"]["code"] == "DIAGNOSIS_APPROVAL_REQUIRED"
    finally:
        registry.register(original)


async def test_idempotency_key_replay(client: AsyncClient, db_session: AsyncSession):
    """Sending the same Idempotency-Key returns cached response without duplicate operations."""
    inc_id, seeded_candidate = await _seed_validated_candidate(client, db_session)
    candidate = {
        "id": seeded_candidate.id,
        "patch_hash": seeded_candidate.patch_hash,
        "base_revision": seeded_candidate.base_revision,
    }

    idem_key = "test-idem-key-999"
    headers = {"Idempotency-Key": idem_key, "X-CSRF-Token": "test_csrf"}

    # First decision call
    r1 = await client.post(
        f"/api/v1/incidents/{inc_id}/decision",
        json={
            "candidate_id": candidate["id"],
            "patch_hash": candidate["patch_hash"],
            "base_revision": candidate["base_revision"],
            "decision": "approve",
            "comment": "Initial approval",
        },
        headers=headers,
    )
    assert r1.status_code == 200
    decision1 = r1.json()["data"]

    # Second decision call with identical Idempotency-Key
    r2 = await client.post(
        f"/api/v1/incidents/{inc_id}/decision",
        json={
            "candidate_id": candidate["id"],
            "patch_hash": candidate["patch_hash"],
            "base_revision": candidate["base_revision"],
            "decision": "approve",
            "comment": "Initial approval",
        },
        headers=headers,
    )
    assert r2.status_code == 200
    decision2 = r2.json()["data"]
    # Should return exact cached decision
    assert decision1["id"] == decision2["id"]
    assert decision1["decided_at"] == decision2["decided_at"]
    assert await db_session.scalar(select(func.count()).select_from(ApprovalDecision)) == 1


async def test_stale_candidate_rejected(client: AsyncClient):
    """Applying with wrong patch hash or wrong base revision raises 409 CANDIDATE_STALE."""
    # Create incident
    inc_res = await client.post(
        "/api/v1/incidents",
        json={
            "application_id": "app_demo",
            "source_event_id": "evt_stale",
            "fingerprint": "fp_stale_01",
            "severity": "high",
            "error_type": "NullReferenceError",
            "message": "Stale candidate test",
            "repository_revision": "abc123",
        },
    )
    inc_id = inc_res.json()["data"]["id"]
    await client.post(f"/api/v1/incidents/{inc_id}/workflow/run-all")

    r = await client.post(
        f"/api/v1/incidents/{inc_id}/decision",
        json={
            "candidate_id": "patch_fake",
            "patch_hash": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
            "base_revision": "abc123",
            "decision": "approve",
        },
    )
    assert r.status_code in (404, 409)


async def test_cannot_apply_before_approval(client: AsyncClient, db_session: AsyncSession, monkeypatch):
    """Direct patch application before approval is blocked with 409 APPROVAL_REQUIRED."""
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "controlled_apply_enabled", True)
    inc_id, seeded = await _seed_validated_candidate(client, db_session)
    # Applying is a separately authorized capability from patch approval.
    client.cookies.set("sentinel_session", create_session_token("operator1", role="operator"))
    candidate = {"id": seeded.id, "patch_hash": seeded.patch_hash, "base_revision": seeded.base_revision}

    # Attempt to apply directly without calling /decision
    r = await client.post(
        f"/api/v1/incidents/{inc_id}/apply",
        json={
            "candidate_id": candidate["id"],
            "patch_hash": candidate["patch_hash"],
            "base_revision": candidate["base_revision"],
        },
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "APPROVAL_REQUIRED"


async def test_patch_reviewer_lacks_apply_permission(client: AsyncClient, db_session: AsyncSession, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "controlled_apply_enabled", True)
    inc_id, seeded = await _seed_validated_candidate(client, db_session)
    client.cookies.set("sentinel_session", create_session_token("reviewer_only", role="reviewer"))
    response = await client.post(
        f"/api/v1/incidents/{inc_id}/apply",
        json={
            "candidate_id": seeded.id,
            "patch_hash": seeded.patch_hash,
            "base_revision": seeded.base_revision,
        },
    )
    assert response.status_code == 403


async def test_controlled_apply_backend_gate_denies_admin_and_service_by_default(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    from app.core.config import get_settings
    from app.core.errors import ControlledApplyDisabledError

    monkeypatch.setattr(get_settings(), "controlled_apply_enabled", False)
    client.cookies.set("sentinel_session", create_session_token("admin1", role="admin"))
    response = await client.post(
        "/api/v1/incidents/not-found/apply",
        json={"candidate_id": "candidate-1", "patch_hash": "a" * 64, "base_revision": "abc123"},
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "CONTROLLED_APPLY_DISABLED"

    with pytest.raises(ControlledApplyDisabledError):
        await ManagerAgent(db_session).apply_approved_patch("not-found", "candidate-1", "a" * 64, "abc123")
