"""Tests for durable WorkflowDispatcher, job leases, recovery, and DB concurrency safety."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.errors import CandidateStaleError, ConflictError
from app.core.security import check_idempotency, record_idempotency
from app.db.models import (
    Application,
    Base,
    Diagnosis,
    DiagnosisInvocation,
    DiagnosisProvenance,
    DiagnosisReviewDecision,
    WorkflowJob,
)
from app.db.session import _enable_sqlite_foreign_keys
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


async def test_concurrent_approve_and_apply_guards(db_session: AsyncSession, tmp_path):
    from app.services.diagnosis_supervisor import DiagnosisSupervisor

    from .test_diagnosis_supervisor import _registered_incident, _Worker

    trusted_incident, _, _, blob_store = await _registered_incident(db_session, tmp_path, application_id="app_demo")
    inc_id = trusted_incident.id
    manager = ManagerAgent(db_session)
    diagnosis_result = await DiagnosisSupervisor(db_session, blob_store).execute_diagnosis(
        incident_id=inc_id, worker=_Worker()
    )
    diagnosis = await db_session.get(Diagnosis, diagnosis_result["diagnosis_id"])
    await manager.review_diagnosis(
        incident_id=inc_id,
        diagnosis_id=diagnosis.id,
        run_id=diagnosis.run_id,
        repository_revision=diagnosis.repository_revision,
        diagnosis_sha256=diagnosis.result_sha256,
        decision="approve",
        actor_id="test_reviewer",
        actor_role="reviewer",
    )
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


async def _make_file_session_factory(tmp_path: Path):
    db_path = tmp_path / "concurrent_sessions.sqlite"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 15},
    )
    event.listen(engine.sync_engine, "connect", _enable_sqlite_foreign_keys)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    return engine, factory


async def test_independent_sessions_concurrent_diagnosis_acceptance_and_review(tmp_path: Path):
    from app.diagnosis.contracts import EvidenceCitationDTO
    from app.diagnosis.worker import TrustedDiagnosisOutcome
    from app.services.diagnosis_supervisor import DiagnosisSupervisor

    from .test_diagnosis_supervisor import _registered_incident

    engine, factory = await _make_file_session_factory(tmp_path)
    try:
        async with factory() as setup_session:
            incident, _, _, blob_store = await _registered_incident(setup_session, tmp_path, application_id="app_demo")
            supervisor = DiagnosisSupervisor(setup_session, blob_store)
            admission = await supervisor.admit_invocation(
                incident_id=incident.id,
                worker_kind="test_trusted_worker",
            )
            readers = await supervisor.store.build_detached_readers(admission)
            reg = readers._registration
            manifest = readers._manifest_response
            from app.diagnosis.contracts import parse_source_manifest

            entry = parse_source_manifest(manifest.content_bytes).files[0]
            outcome = TrustedDiagnosisOutcome(
                status="completed",
                outcome="diagnosed",
                incident_id=admission.incident_id,
                run_id=admission.run_id,
                application_id=admission.application_id,
                repository_revision=admission.repository_revision,
                snapshot_id=admission.snapshot_id,
                hypothesis="Concurrent acceptance race test.",
                confidence_label="high",
                uncertainty="None.",
                suggested_direction="Guard input.",
                evidence=[
                    EvidenceCitationDTO(
                        repository_revision=admission.repository_revision,
                        file_path=entry.path,
                        artifact_id=entry.artifact_id,
                        start_line=1,
                        end_line=1,
                        excerpt="def example():",
                    )
                ],
            )
            await setup_session.commit()

        async def _accept_in_own_session() -> str:
            async with factory() as s:
                sup = DiagnosisSupervisor(s, blob_store)
                try:
                    diag = await sup.accept_diagnosis_atomically(
                        admission=admission,
                        outcome=outcome,
                        manifest_artifact_id=reg.manifest_artifact_id,
                        manifest_sha256=reg.manifest_sha256,
                    )
                    return f"accepted:{diag.id}"
                except ConflictError:
                    return "conflict"

        accept_results = await asyncio.gather(_accept_in_own_session(), _accept_in_own_session())
        accepted = [r for r in accept_results if r.startswith("accepted:")]
        conflicts = [r for r in accept_results if r == "conflict"]
        assert len(accepted) == 1
        assert len(conflicts) == 1
        diag_id = accepted[0].split(":", 1)[1]

        async def _review_in_own_session(actor: str) -> str:
            async with factory() as s:
                mgr = ManagerAgent(s)
                diag_row = await s.get(Diagnosis, diag_id)
                try:
                    rev = await mgr.review_diagnosis(
                        incident_id=incident.id,
                        diagnosis_id=diag_id,
                        run_id=admission.run_id,
                        repository_revision=admission.repository_revision,
                        diagnosis_sha256=diag_row.result_sha256,
                        decision="approve",
                        actor_id=actor,
                        actor_role="reviewer",
                    )
                    return f"reviewed:{rev.id}"
                except ConflictError:
                    return "conflict"

        review_results = await asyncio.gather(
            _review_in_own_session("reviewer_a"),
            _review_in_own_session("reviewer_b"),
        )
        assert len([r for r in review_results if r.startswith("reviewed:")]) == 1
        assert len([r for r in review_results if r == "conflict"]) == 1

        async with factory() as check_session:
            diags = (await check_session.scalars(select(Diagnosis).where(Diagnosis.run_id == admission.run_id))).all()
            provs = (
                await check_session.scalars(
                    select(DiagnosisProvenance).where(DiagnosisProvenance.run_id == admission.run_id)
                )
            ).all()
            invs = (
                await check_session.scalars(
                    select(DiagnosisInvocation).where(DiagnosisInvocation.run_id == admission.run_id)
                )
            ).all()
            reviews = (
                await check_session.scalars(
                    select(DiagnosisReviewDecision).where(DiagnosisReviewDecision.diagnosis_id == diag_id)
                )
            ).all()
            assert len(diags) == 1
            assert len(provs) == 1
            assert len(invs) == 1 and invs[0].status == "accepted"
            assert len(reviews) == 1
    finally:
        await engine.dispose()


async def test_independent_sessions_concurrent_job_claim_and_patch_approval(tmp_path: Path):
    from app.services.diagnosis_supervisor import DiagnosisSupervisor

    from .test_diagnosis_supervisor import _registered_incident, _Worker

    engine, factory = await _make_file_session_factory(tmp_path)
    try:
        async with factory() as setup_session:
            setup_session.add(
                Application(
                    id="app_demo",
                    name="Registration API",
                    description="Concurrency test app",
                    workspace_key="local_registration_demo",
                    repository_revision="abc123",
                    monitoring_enabled=True,
                    status="degraded",
                    supported_errors='["NullReferenceError"]',
                )
            )
            await setup_session.commit()
            inc_id = await _make_incident(setup_session)
            job = await WorkflowDispatcher("setup").enqueue_job(setup_session, inc_id)
            job_id = job.id

        async def _claim_in_own_session(worker_id: str) -> str | None:
            async with factory() as s:
                claimed = await WorkflowDispatcher(worker_id).claim_job(s, job_id=job_id)
                return claimed.worker_id if claimed is not None else None

        claim_results = await asyncio.gather(
            _claim_in_own_session("worker_a"),
            _claim_in_own_session("worker_b"),
        )
        winners = [w for w in claim_results if w is not None]
        assert len(winners) == 1

        async with factory() as setup_session:
            trusted_inc, _, _, blob_store = await _registered_incident(
                setup_session, tmp_path, application_id="app_demo"
            )
            diag_res = await DiagnosisSupervisor(setup_session, blob_store).execute_diagnosis(
                incident_id=trusted_inc.id,
                worker=_Worker(),
            )
            diag = await setup_session.get(Diagnosis, diag_res["diagnosis_id"])
            mgr = ManagerAgent(setup_session)
            await mgr.review_diagnosis(
                incident_id=trusted_inc.id,
                diagnosis_id=diag.id,
                run_id=diag.run_id,
                repository_revision=diag.repository_revision,
                diagnosis_sha256=diag.result_sha256,
                decision="approve",
                actor_id="reviewer_setup",
                actor_role="reviewer",
            )
            repair_res = await mgr.run_repair_stage(trusted_inc.id)
            await mgr.run_testing_stage(trusted_inc.id)
            cid = repair_res["candidate_id"]
            from app.db.models import PatchCandidate

            cand = await setup_session.get(PatchCandidate, cid)
            patch_hash = cand.patch_hash
            base_rev = cand.base_revision

        async def _approve_patch_in_own_session(actor: str) -> str:
            async with factory() as s:
                try:
                    await ManagerAgent(s).approve_candidate(
                        trusted_inc.id, cid, patch_hash, base_rev, "approve", actor, "race"
                    )
                    return f"approved:{actor}"
                except ConflictError:
                    return "conflict"

        approval_results = await asyncio.gather(
            _approve_patch_in_own_session("rev_a"),
            _approve_patch_in_own_session("rev_b"),
        )
        assert len([r for r in approval_results if r.startswith("approved:")]) == 1
        assert len([r for r in approval_results if r == "conflict"]) == 1
    finally:
        await engine.dispose()
