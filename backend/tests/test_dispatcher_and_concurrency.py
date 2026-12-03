"""Tests for durable WorkflowDispatcher, job leases, recovery, and DB concurrency safety."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import CandidateStaleError, ConflictError
from app.core.security import check_idempotency, record_idempotency
from app.db.models import Application, Diagnosis, Incident, IncidentRun, WorkflowJob
from app.diagnosis.repository import compute_diagnosis_result_sha256
from app.services.manager import ManagerAgent
from app.workers.dispatcher import WorkflowDispatcher

pytestmark = pytest.mark.asyncio


async def _make_incident(db_session: AsyncSession, fp: str | None = None) -> str:
    manager = ManagerAgent(db_session)
    inc, _ = await manager.create_or_deduplicate_incident(
        application_id="app_demo",
        source_event_id=f"evt_{uuid.uuid4().hex[:6]}",
        fingerprint=fp or f"fp_{uuid.uuid4().hex[:8]}",
        severity="high",
        error_type="NullReferenceError",
        message="Dispatcher test",
        source_log="trace",
        repository_revision="abc123",
    )
    return inc.id


async def _approve_fixture_diagnosis(db_session: AsyncSession, incident_id: str, run_id: str) -> None:
    evidence = [
        {
            "file_path": "src/registration.py",
            "symbol": "register_user",
            "start_line": 1,
            "end_line": 1,
            "repository_revision": "abc123",
            "artifact_id": "source-test-1",
            "excerpt": "def register_user():",
        }
    ]
    digest = compute_diagnosis_result_sha256(
        incident_id=incident_id,
        run_id=run_id,
        repository_revision="abc123",
        status="completed",
        hypothesis="Test diagnosis.",
        confidence_label="high",
        uncertainty="Test fixture.",
        suggested_direction="Test repair.",
        evidence=evidence,
    )
    diagnosis_id = f"diag_{uuid.uuid4().hex[:12]}"
    db_session.add(
        Diagnosis(
            id=diagnosis_id,
            incident_id=incident_id,
            run_id=run_id,
            hypothesis="Test diagnosis.",
            confidence_label="high",
            uncertainty="Test fixture.",
            suggested_direction="Test repair.",
            evidence_json=json.dumps(evidence),
            status="completed",
            repository_revision="abc123",
            result_sha256=digest,
            review_status="pending_review",
        )
    )
    incident = await db_session.get(Incident, incident_id)
    run = await db_session.get(IncidentRun, run_id)
    incident.status = run.state = "awaiting_diagnosis_review"
    incident.current_stage = "awaiting_diagnosis_review"
    await db_session.commit()
    await ManagerAgent(db_session).review_diagnosis(
        incident_id=incident_id,
        diagnosis_id=diagnosis_id,
        run_id=run_id,
        repository_revision="abc123",
        diagnosis_sha256=digest,
        decision="approve",
        actor_id="test_reviewer",
        actor_role="reviewer",
    )


async def test_dispatcher_enqueue_prevents_duplicates(db_session: AsyncSession):
    inc_id = await _make_incident(db_session)
    disp = WorkflowDispatcher("worker_1")
    job = await disp.enqueue_job(db_session, inc_id)
    assert job.status == "queued"

    with pytest.raises(ConflictError):
        await disp.enqueue_job(db_session, inc_id)


async def test_dispatcher_atomic_claim_single_winner(db_session: AsyncSession):
    inc_id = await _make_incident(db_session)
    w1 = WorkflowDispatcher("worker_1")
    w2 = WorkflowDispatcher("worker_2")

    job = await w1.enqueue_job(db_session, inc_id)
    claimed_1 = await w1.claim_job(db_session, job_id=job.id)
    claimed_2 = await w2.claim_job(db_session, job_id=job.id)

    assert claimed_1 is not None
    assert claimed_1.worker_id == "worker_1"
    assert claimed_2 is None


async def test_dispatcher_recovers_expired_lease_job(db_session: AsyncSession):
    inc_id = await _make_incident(db_session)
    dead_worker = WorkflowDispatcher("dead_worker")
    job = await dead_worker.enqueue_job(db_session, inc_id)

    # Simulate dead worker holding an expired lease
    job.status = "running"
    job.worker_id = "dead_worker"
    job.lease_expires_at = datetime.now(UTC) - timedelta(minutes=5)
    job.attempt = 1
    await db_session.commit()

    recovery_worker = WorkflowDispatcher("recovery_worker")
    recovered = await recovery_worker.recover_stale_jobs(db_session)

    assert len(recovered) == 1
    assert recovered[0]["incident_id"] == inc_id
    assert recovered[0]["result"]["status"] == "manual_review"
    assert await db_session.scalar(select(Diagnosis).where(Diagnosis.incident_id == inc_id)) is None

    refreshed = await db_session.scalar(select(WorkflowJob).where(WorkflowJob.id == job.id))
    assert refreshed.status == "completed"


async def test_concurrent_approve_and_apply_guards(db_session: AsyncSession):
    db_session.add(
        Application(
            id="app_demo",
            name="Registration API",
            description="Demo",
            workspace_key="local_registration_demo",
            repository_revision="abc123",
            monitoring_enabled=True,
            status="degraded",
            supported_errors='["NullReferenceError"]',
        )
    )
    await db_session.commit()

    inc_id = await _make_incident(db_session)
    manager = ManagerAgent(db_session)
    run = await manager.start_run(inc_id, "tester")
    await _approve_fixture_diagnosis(db_session, inc_id, run.id)
    repair_res = await manager.run_repair_stage(inc_id)
    await manager.run_testing_stage(inc_id)

    cid = repair_res["candidate_id"]
    from app.db.models import PatchCandidate

    cand = await db_session.scalar(select(PatchCandidate).where(PatchCandidate.id == cid))

    # First approval succeeds
    await manager.approve_candidate(inc_id, cid, cand.patch_hash, cand.base_revision, "approve", "reviewer1", "ok")

    # Second concurrent approval is rejected
    with pytest.raises(ConflictError):
        await manager.approve_candidate(inc_id, cid, cand.patch_hash, cand.base_revision, "approve", "reviewer2", "dup")

    # Simulate repo revision drift before apply -> CandidateStaleError
    app = await db_session.scalar(select(Application).where(Application.id == "app_demo"))
    app.repository_revision = "drifted_rev"
    await db_session.commit()

    with pytest.raises(CandidateStaleError):
        await manager.apply_approved_patch(inc_id, cid, cand.patch_hash, cand.base_revision)


async def test_idempotency_key_cross_endpoint_rejected(db_session: AsyncSession):
    key = f"idem_{uuid.uuid4().hex[:8]}"
    await record_idempotency(db_session, key, "/api/v1/incidents/1/decision", "actor1", 200, "{}")

    with pytest.raises(ConflictError):
        await check_idempotency(db_session, key, "/api/v1/incidents/1/apply", "actor1")
