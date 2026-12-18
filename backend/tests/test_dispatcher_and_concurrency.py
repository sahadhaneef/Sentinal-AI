"""Tests for durable WorkflowDispatcher, job leases, recovery, and DB concurrency safety."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.agents.registry import AgentType, get_registry
from app.core.errors import CandidateStaleError, ConflictError
from app.core.security import check_idempotency, record_idempotency
from app.db.models import (
    Application,
    Base,
    Diagnosis,
    DiagnosisInvocation,
    DiagnosisProvenance,
    DiagnosisReviewDecision,
    Incident,
    IncidentEvent,
    IncidentRun,
    PatchCandidate,
    ValidationResult,
    WorkflowJob,
)
from app.db.session import _enable_sqlite_foreign_keys
from app.services import manager as manager_module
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


async def test_expired_worker_failure_does_not_requeue_job(db_session: AsyncSession):
    incident_id = await _make_incident(db_session)
    old_worker = WorkflowDispatcher("failure_old_expired")
    job = await old_worker.enqueue_job(db_session, incident_id)
    claimed = await old_worker.claim_job(db_session, job_id=job.id)
    assert claimed is not None
    claimed.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
    await db_session.commit()

    handled = await old_worker._handle_job_failure(
        db_session,
        claimed,
        "late failure",
        job_id=claimed.id,
        worker_id=old_worker.worker_id,
        lease_generation=claimed.lease_generation,
    )

    refreshed = await db_session.get(WorkflowJob, claimed.id)
    assert handled is False
    assert refreshed.status == "claimed"
    assert refreshed.worker_id == old_worker.worker_id
    assert refreshed.lease_generation == claimed.lease_generation


async def test_reassigned_worker_failure_does_not_modify_new_lease(db_session: AsyncSession):
    incident_id = await _make_incident(db_session)
    old_worker = WorkflowDispatcher("failure_old_reassigned")
    new_worker = WorkflowDispatcher("failure_new_reassigned")
    job = await old_worker.enqueue_job(db_session, incident_id)
    old_claim = await old_worker.claim_job(db_session, job_id=job.id)
    assert old_claim is not None
    old_claim.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
    await db_session.commit()
    new_claim = await new_worker.claim_job(db_session, job_id=old_claim.id)
    assert new_claim is not None

    handled = await old_worker._handle_job_failure(
        db_session,
        old_claim,
        "late failure",
        job_id=old_claim.id,
        worker_id=old_worker.worker_id,
        lease_generation=old_claim.lease_generation,
    )

    refreshed = await db_session.get(WorkflowJob, old_claim.id)
    assert handled is False
    assert refreshed.status == "claimed"
    assert refreshed.worker_id == new_worker.worker_id
    assert refreshed.lease_generation == new_claim.lease_generation
    assert refreshed.lease_expires_at == new_claim.lease_expires_at


async def test_independent_session_reassignment_blocks_late_failure(tmp_path: Path):
    engine, factory = await _make_file_session_factory(tmp_path)
    try:
        async with factory() as setup_session:
            setup_session.add(
                Application(
                    id="app_demo",
                    name="Registration API",
                    description="Failure fencing test",
                    workspace_key="local_registration_demo",
                    repository_revision="abc123",
                    monitoring_enabled=True,
                    status="degraded",
                    supported_errors='["NullReferenceError"]',
                )
            )
            await setup_session.commit()
            incident_id = await _make_incident(setup_session)
            old_worker = WorkflowDispatcher("failure_independent_old")
            job = await old_worker.enqueue_job(setup_session, incident_id)
            old_claim = await old_worker.claim_job(setup_session, job_id=job.id)
            assert old_claim is not None

        async with factory() as new_session:
            current = await new_session.get(WorkflowJob, old_claim.id)
            current.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
            await new_session.commit()
            new_worker = WorkflowDispatcher("failure_independent_new")
            new_claim = await new_worker.claim_job(new_session, job_id=old_claim.id)
            assert new_claim is not None

        async with factory() as old_session:
            handled = await old_worker._handle_job_failure(
                old_session,
                old_claim,
                "late failure from old session",
                job_id=old_claim.id,
                worker_id=old_worker.worker_id,
                lease_generation=old_claim.lease_generation,
            )
            assert handled is False

        async with factory() as check_session:
            refreshed = await check_session.get(WorkflowJob, old_claim.id)
            assert refreshed.status == "claimed"
            assert refreshed.worker_id == new_worker.worker_id
            assert refreshed.lease_generation == new_claim.lease_generation
            assert refreshed.lease_expires_at == new_claim.lease_expires_at.replace(tzinfo=None)
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("max_attempts", "expected_status"),
    [(3, "queued"), (1, "failed")],
)
async def test_current_worker_failure_keeps_retry_behavior(
    db_session: AsyncSession,
    max_attempts: int,
    expected_status: str,
):
    incident_id = await _make_incident(db_session)
    worker = WorkflowDispatcher("failure_current")
    job = await worker.enqueue_job(db_session, incident_id, max_attempts=max_attempts)
    claimed = await worker.claim_job(db_session, job_id=job.id)
    assert claimed is not None

    handled = await worker._handle_job_failure(
        db_session,
        claimed,
        "current worker failure",
        job_id=claimed.id,
        worker_id=worker.worker_id,
        lease_generation=claimed.lease_generation,
    )

    refreshed = await db_session.get(WorkflowJob, claimed.id)
    assert handled is True
    assert refreshed.status == expected_status
    assert refreshed.last_error == "current worker failure"
    if expected_status == "queued":
        assert refreshed.worker_id is None
        assert refreshed.lease_expires_at is None
    else:
        assert refreshed.worker_id == worker.worker_id
        assert refreshed.finished_at is not None


async def test_cancelled_job_is_not_overwritten_by_late_failure_or_task_finish(db_session: AsyncSession):
    incident_id = await _make_incident(db_session)
    worker = WorkflowDispatcher("failure_cancelled")
    job = await worker.enqueue_job(db_session, incident_id)
    claimed = await worker.claim_job(db_session, job_id=job.id)
    assert claimed is not None
    assert await worker.cancel_job(db_session, incident_id, reason="cancel during execution") is True

    handled = await worker._handle_job_failure(
        db_session,
        claimed,
        "late failure after cancellation",
        job_id=claimed.id,
        worker_id=worker.worker_id,
        lease_generation=claimed.lease_generation,
    )
    finished = await worker._finish_job(
        db_session,
        claimed.id,
        "cancelled",
        error="task cancellation",
        worker_id=worker.worker_id,
        lease_generation=claimed.lease_generation,
    )

    refreshed = await db_session.get(WorkflowJob, claimed.id)
    assert handled is False
    assert finished is False
    assert refreshed.status == "cancelled"
    assert refreshed.cancel_requested is True
    assert refreshed.last_error == "cancel during execution"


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


async def test_concurrent_approve_and_apply_guards(db_session: AsyncSession, tmp_path, legacy_repair_adapter):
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

    await db_session.refresh(cand)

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


async def test_independent_sessions_concurrent_job_claim_and_patch_approval(tmp_path: Path, legacy_repair_adapter):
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


async def _prepare_approved_diagnosis(session: AsyncSession, tmp_path: Path):
    from app.services.diagnosis_supervisor import DiagnosisSupervisor

    from .test_diagnosis_supervisor import _registered_incident, _Worker

    inc, reg, _, blob_store = await _registered_incident(session, tmp_path, application_id="app_demo")
    diag_res = await DiagnosisSupervisor(session, blob_store).execute_diagnosis(incident_id=inc.id, worker=_Worker())
    diag = await session.get(Diagnosis, diag_res["diagnosis_id"])
    mgr = ManagerAgent(session)
    await mgr.review_diagnosis(
        incident_id=inc.id,
        diagnosis_id=diag.id,
        run_id=diag.run_id,
        repository_revision=diag.repository_revision,
        diagnosis_sha256=diag.result_sha256,
        decision="approve",
        actor_id="rev_setup",
        actor_role="reviewer",
    )
    return inc, reg, mgr


async def _prepare_proposed_candidate(session: AsyncSession, tmp_path: Path):
    from app.db.models import PatchCandidate

    inc, reg, mgr = await _prepare_approved_diagnosis(session, tmp_path)
    repair_res = await mgr.run_repair_stage(inc.id)
    cand = await session.get(PatchCandidate, repair_res["candidate_id"])
    assert cand is not None
    assert cand.revision_id == inc.revision_id
    assert cand.snapshot_id == inc.snapshot_id
    return inc, reg, mgr, cand


async def _move_incident_to_new_active_run(session: AsyncSession, incident: Incident, old_run: IncidentRun):
    old_run.state = "unresolved"
    old_run.finished_at = datetime.now(UTC)
    incident.status = "unresolved"
    incident.current_stage = "unresolved"
    await session.commit()
    return await ManagerAgent(session).start_run(incident.id, "new_run")


async def test_previous_run_candidate_cannot_be_approved_or_applied(
    db_session: AsyncSession, tmp_path, legacy_repair_adapter
):
    from app.db.models import ApprovalDecision, IncidentRun, ValidationResult

    inc, _, mgr, candidate = await _prepare_proposed_candidate(db_session, tmp_path)
    await mgr.run_testing_stage(inc.id)
    previous_run = await db_session.get(IncidentRun, candidate.run_id)
    active_run = await _move_incident_to_new_active_run(db_session, inc, previous_run)
    inc.status = inc.current_stage = active_run.state = "awaiting_approval"
    await db_session.commit()

    with pytest.raises(CandidateStaleError):
        await mgr.approve_candidate(
            inc.id, candidate.id, candidate.patch_hash, candidate.base_revision, "approve", "reviewer", "old"
        )

    await db_session.refresh(candidate)
    await db_session.refresh(inc)
    await db_session.refresh(active_run)
    candidate.status = "approved"
    inc.status = "approved"
    inc.current_stage = "approved"
    active_run.state = "approved"
    db_session.add(
        ApprovalDecision(
            incident_id=inc.id,
            candidate_id=candidate.id,
            patch_hash=candidate.patch_hash,
            base_revision=candidate.base_revision,
            decision="approve",
            actor_id="reviewer",
        )
    )
    db_session.add(
        ValidationResult(
            candidate_id=candidate.id,
            patch_hash=candidate.patch_hash,
            status="passed",
            checks_json='[{"name":"ok","status":"passed","exit_code":0}]',
        )
    )
    await db_session.commit()
    with pytest.raises(CandidateStaleError):
        await mgr.apply_approved_patch(inc.id, candidate.id, candidate.patch_hash, candidate.base_revision)


async def test_superseded_candidate_cannot_be_approved(db_session: AsyncSession, tmp_path, legacy_repair_adapter):
    from app.db.models import PatchCandidate

    inc, _, mgr, candidate = await _prepare_proposed_candidate(db_session, tmp_path)
    await mgr.run_testing_stage(inc.id)
    replacement = PatchCandidate(
        incident_id=inc.id,
        run_id=candidate.run_id,
        version=candidate.version + 1,
        base_revision=candidate.base_revision,
        patch_hash="sha256:" + "b" * 64,
        diff_content=candidate.diff_content,
        changed_files_json=candidate.changed_files_json,
        rationale="superseding candidate",
        status="validated",
    )
    db_session.add(replacement)
    await db_session.commit()
    with pytest.raises(CandidateStaleError):
        await mgr.approve_candidate(
            inc.id, candidate.id, candidate.patch_hash, candidate.base_revision, "approve", "reviewer", "old"
        )


async def test_revision_revoked_during_repair(db_session: AsyncSession, tmp_path):
    from app.agents.registry import AgentProtocol, AgentType, get_registry
    from app.db.models import Incident, PatchCandidate, RegisteredRevision

    inc, _, mgr = await _prepare_approved_diagnosis(db_session, tmp_path)
    registry = get_registry()
    orig_repair = registry.get(AgentType.REPAIR)

    class _RevokingRepairAgent(AgentProtocol):
        agent_type = AgentType.REPAIR
        name = "revoking_repair"
        owner = "test"
        responsibility = "test"
        inputs = []
        outputs = []

        async def execute(self, inp):
            r = await db_session.get(RegisteredRevision, inc.revision_id)
            r.status = "revoked"
            await db_session.commit()
            return await orig_repair.execute(inp)

    registry.register(_RevokingRepairAgent())
    try:
        res = await mgr.run_repair_stage(inc.id)
        assert res["status"] == "manual_review"
        refreshed_inc = await db_session.get(Incident, inc.id)
        assert refreshed_inc.status == "manual_review"
        cands = (await db_session.scalars(select(PatchCandidate).where(PatchCandidate.incident_id == inc.id))).all()
        assert cands == []
    finally:
        registry.register(orig_repair)


@pytest.mark.parametrize("lease_change", ["expired", "reassigned", "cancelled"])
@pytest.mark.parametrize("late_success", [True, False])
async def test_repair_late_result_is_fenced(
    db_session: AsyncSession,
    tmp_path,
    lease_change: str,
    late_success: bool,
):
    from app.agents.registry import AgentOutput, AgentProtocol, AgentType, get_registry
    from app.db.models import AgentExecution, PatchCandidate

    inc, _, mgr = await _prepare_approved_diagnosis(db_session, tmp_path)
    inc_id = inc.id
    dispatcher = WorkflowDispatcher("repair_worker_old")
    job = await dispatcher.enqueue_job(db_session, inc_id)
    claimed = await dispatcher.claim_job(db_session, job_id=job.id)
    assert claimed is not None
    run = await db_session.get(IncidentRun, inc.active_run_id)
    claimed.run_id = run.id
    await db_session.commit()

    registry = get_registry()
    original = registry.get(AgentType.REPAIR)
    takeover = WorkflowDispatcher("repair_worker_new")

    class _LateRepairAgent(AgentProtocol):
        agent_type = AgentType.REPAIR
        name = "late_repair"
        owner = "test"
        responsibility = "test"
        inputs = []
        outputs = []

        async def execute(self, inp):
            current_job = await db_session.get(WorkflowJob, claimed.id)
            if lease_change in ("expired", "reassigned"):
                current_job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
                await db_session.commit()
                if lease_change == "reassigned":
                    replacement = await takeover.claim_job(db_session, job_id=claimed.id)
                    assert replacement is not None
                    assert replacement.lease_generation == claimed.lease_generation + 1
                    replacement.run_id = run.id
                    await db_session.commit()
            else:
                await dispatcher.cancel_job(db_session, inc_id, reason="cancel during Repair")
                await ManagerAgent(db_session).cancel_run(inc_id, actor_id="test_cancel")

            if late_success:
                return await original.execute(inp)
            return AgentOutput(success=False, error="late Repair failure")

    registry.register(_LateRepairAgent())
    try:
        with pytest.raises(ConflictError):
            await mgr.run_repair_stage(
                inc_id,
                lease_owner=dispatcher.worker_id,
                job_id=claimed.id,
                lease_generation=claimed.lease_generation,
            )

        await db_session.refresh(inc)
        await db_session.refresh(run)
        candidates = (
            await db_session.scalars(select(PatchCandidate).where(PatchCandidate.incident_id == inc_id))
        ).all()
        executions = (
            await db_session.scalars(
                select(AgentExecution).where(AgentExecution.run_id == run.id, AgentExecution.agent_type == "repair")
            )
        ).all()
        assert candidates == []
        assert executions == []
        if lease_change == "cancelled":
            assert inc.status == "cancelled"
            assert run.state == "cancelled"
        else:
            assert inc.status == "generating_patch"
            assert run.state == "generating_patch"
    finally:
        registry.register(original)


async def test_repair_reassignment_from_independent_session_rejects_late_result(tmp_path: Path):
    from app.agents.registry import AgentProtocol, AgentType, get_registry
    from app.db.models import AgentExecution, Incident, PatchCandidate

    engine, factory = await _make_file_session_factory(tmp_path)
    registry = get_registry()
    original = registry.get(AgentType.REPAIR)
    try:
        async with factory() as setup_session:
            setup_session.add(
                Application(
                    id="app_demo",
                    name="Registration API",
                    description="Repair lease concurrency test",
                    workspace_key="local_registration_demo",
                    repository_revision="abc123",
                    monitoring_enabled=True,
                    status="degraded",
                    supported_errors='["NullReferenceError"]',
                )
            )
            await setup_session.commit()
            inc, _, mgr = await _prepare_approved_diagnosis(setup_session, tmp_path)
            incident_id = inc.id
            run_id = inc.active_run_id
            old_worker = WorkflowDispatcher("repair_independent_old")
            job = await old_worker.enqueue_job(setup_session, incident_id)
            claimed = await old_worker.claim_job(setup_session, job_id=job.id)
            assert claimed is not None
            claimed.run_id = run_id
            await setup_session.commit()

        takeover = WorkflowDispatcher("repair_independent_new")

        class _LateRepairAgent(AgentProtocol):
            agent_type = AgentType.REPAIR
            name = "independent_late_repair"
            owner = "test"
            responsibility = "test"
            inputs = []
            outputs = []

            async def execute(self, inp):
                async with factory() as other_session:
                    other_job = await other_session.get(WorkflowJob, claimed.id)
                    other_job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
                    await other_session.commit()
                    replacement = await takeover.claim_job(other_session, job_id=claimed.id)
                    assert replacement is not None
                    assert replacement.lease_generation == claimed.lease_generation + 1
                    replacement.run_id = run_id
                    await other_session.commit()
                return await original.execute(inp)

        registry.register(_LateRepairAgent())
        async with factory() as repair_session:
            with pytest.raises(ConflictError):
                await ManagerAgent(repair_session).run_repair_stage(
                    incident_id,
                    lease_owner=old_worker.worker_id,
                    job_id=claimed.id,
                    lease_generation=claimed.lease_generation,
                )

        async with factory() as check_session:
            candidates = (
                await check_session.scalars(select(PatchCandidate).where(PatchCandidate.incident_id == incident_id))
            ).all()
            executions = (
                await check_session.scalars(
                    select(AgentExecution).where(AgentExecution.run_id == run_id, AgentExecution.agent_type == "repair")
                )
            ).all()
            incident = await check_session.get(Incident, incident_id)
            assert candidates == []
            assert executions == []
            assert incident.status == "generating_patch"
    finally:
        registry.register(original)
        await engine.dispose()


async def test_revision_revoked_during_testing_preserves_audit_and_marks_stale(
    db_session: AsyncSession, tmp_path, legacy_repair_adapter
):
    from app.agents.registry import AgentProtocol, AgentType, get_registry
    from app.db.models import Incident, IncidentEvent, PatchCandidate, RegisteredRevision, ValidationResult

    inc, _, mgr, cand = await _prepare_proposed_candidate(db_session, tmp_path)
    registry = get_registry()
    orig_testing = registry.get(AgentType.TESTING)

    class _RevokingTestingAgent(AgentProtocol):
        agent_type = AgentType.TESTING
        name = "revoking_testing"
        owner = "test"
        responsibility = "test"
        inputs = []
        outputs = []

        async def execute(self, inp):
            r = await db_session.get(RegisteredRevision, inc.revision_id)
            r.status = "revoked"
            await db_session.commit()
            return await orig_testing.execute(inp)

    registry.register(_RevokingTestingAgent())
    try:
        res = await mgr.run_testing_stage(inc.id)
        assert res["status"] == "manual_review"
        assert res["all_passed"] is False

        refreshed_cand = await db_session.get(PatchCandidate, cand.id)
        assert refreshed_cand.status == "stale"

        refreshed_inc = await db_session.get(Incident, inc.id)
        assert refreshed_inc.status == "manual_review"

        vr = await db_session.scalar(select(ValidationResult).where(ValidationResult.candidate_id == cand.id))
        assert vr is not None
        assert vr.status == "rejected"

        ev = await db_session.scalar(
            select(IncidentEvent).where(
                IncidentEvent.incident_id == inc.id,
                IncidentEvent.event_type == "testing_rejected_revoked",
            )
        )
        assert ev is not None
    finally:
        registry.register(orig_testing)


async def test_revision_revoked_after_testing_before_approval(
    db_session: AsyncSession, tmp_path, legacy_repair_adapter
):
    from app.db.models import ApprovalDecision, PatchCandidate, RegisteredRevision

    inc, _, mgr, cand = await _prepare_proposed_candidate(db_session, tmp_path)
    test_res = await mgr.run_testing_stage(inc.id)
    assert test_res["all_passed"] is True

    reg_row = await db_session.get(RegisteredRevision, inc.revision_id)
    reg_row.status = "revoked"
    await db_session.commit()

    with pytest.raises(CandidateStaleError):
        await mgr.approve_candidate(inc.id, cand.id, cand.patch_hash, cand.base_revision, "approve", "rev_1", "ok")

    refreshed_cand = await db_session.get(PatchCandidate, cand.id)
    assert refreshed_cand.status == "stale"
    assert await db_session.scalar(select(ApprovalDecision).where(ApprovalDecision.candidate_id == cand.id)) is None


async def test_revision_revoked_after_approval_before_apply(db_session: AsyncSession, tmp_path, legacy_repair_adapter):
    from app.db.models import PatchCandidate, RegisteredRevision

    inc, _, mgr, cand = await _prepare_proposed_candidate(db_session, tmp_path)
    test_res = await mgr.run_testing_stage(inc.id)
    assert test_res["all_passed"] is True

    await mgr.approve_candidate(inc.id, cand.id, cand.patch_hash, cand.base_revision, "approve", "rev_1", "ok")

    reg_row = await db_session.get(RegisteredRevision, inc.revision_id)
    reg_row.status = "revoked"
    await db_session.commit()

    with pytest.raises(CandidateStaleError):
        await mgr.apply_approved_patch(inc.id, cand.id, cand.patch_hash, cand.base_revision)

    refreshed_cand = await db_session.get(PatchCandidate, cand.id)
    assert refreshed_cand.status == "stale"


async def test_testing_lease_expiry_rejects_acceptance(db_session: AsyncSession, tmp_path, legacy_repair_adapter):
    from app.agents.registry import AgentProtocol, AgentType, get_registry
    from app.db.models import Incident, IncidentEvent, PatchCandidate, ValidationResult

    inc, _, mgr, cand = await _prepare_proposed_candidate(db_session, tmp_path)
    inc_id = inc.id
    cand_id = cand.id
    disp = WorkflowDispatcher("worker_exp")
    job = await disp.enqueue_job(db_session, inc_id)
    job.run_id = inc.active_run_id
    await db_session.commit()
    claimed = await disp.claim_job(db_session, job_id=job.id)
    assert claimed is not None

    registry = get_registry()
    orig_testing = registry.get(AgentType.TESTING)

    class _ExpiringTestingAgent(AgentProtocol):
        agent_type = AgentType.TESTING
        name = "expiring_testing"
        owner = "test"
        responsibility = "test"
        inputs = []
        outputs = []

        async def execute(self, inp):
            j = await db_session.get(WorkflowJob, claimed.id)
            j.lease_expires_at = datetime.now(UTC) - timedelta(seconds=10)
            await db_session.commit()
            return await orig_testing.execute(inp)

    registry.register(_ExpiringTestingAgent())
    try:
        with pytest.raises(ConflictError):
            await mgr.run_testing_stage(
                inc_id,
                lease_owner=disp.worker_id,
                job_id=claimed.id,
                lease_generation=claimed.lease_generation,
            )

        refreshed_cand = await db_session.get(PatchCandidate, cand_id)
        assert refreshed_cand.status == "proposed"
        refreshed_inc = await db_session.get(Incident, inc_id)
        assert refreshed_inc.status == "validating"
        vr = await db_session.scalar(select(ValidationResult).where(ValidationResult.candidate_id == cand_id))
        assert vr is None
        ev = await db_session.scalar(
            select(IncidentEvent).where(
                IncidentEvent.incident_id == inc_id,
                IncidentEvent.event_type == "testing_result_rejected",
            )
        )
        assert ev is not None
    finally:
        registry.register(orig_testing)


async def test_testing_lease_reassigned_rejects_old_worker(db_session: AsyncSession, tmp_path, legacy_repair_adapter):
    from app.agents.registry import AgentProtocol, AgentType, get_registry
    from app.db.models import PatchCandidate

    inc, _, mgr, cand = await _prepare_proposed_candidate(db_session, tmp_path)
    inc_id = inc.id
    cand_id = cand.id
    w1 = WorkflowDispatcher("worker_old")
    w2 = WorkflowDispatcher("worker_new")
    job = await w1.enqueue_job(db_session, inc_id)
    job.run_id = inc.active_run_id
    await db_session.commit()
    claimed_1 = await w1.claim_job(db_session, job_id=job.id)
    assert claimed_1 is not None and claimed_1.lease_generation == 1

    registry = get_registry()
    orig_testing = registry.get(AgentType.TESTING)

    class _ReassignTestingAgent(AgentProtocol):
        agent_type = AgentType.TESTING
        name = "reassign_testing"
        owner = "test"
        responsibility = "test"
        inputs = []
        outputs = []

        async def execute(self, inp):
            j = await db_session.get(WorkflowJob, claimed_1.id)
            j.lease_expires_at = datetime.now(UTC) - timedelta(seconds=10)
            await db_session.commit()
            claimed_2 = await w2.claim_job(db_session, job_id=claimed_1.id)
            assert claimed_2 is not None
            assert claimed_2.worker_id == "worker_new"
            assert claimed_2.lease_generation == 2
            return await orig_testing.execute(inp)

    registry.register(_ReassignTestingAgent())
    try:
        with pytest.raises(ConflictError):
            await mgr.run_testing_stage(
                inc_id,
                lease_owner=w1.worker_id,
                job_id=claimed_1.id,
                lease_generation=claimed_1.lease_generation,
            )
        refreshed_cand = await db_session.get(PatchCandidate, cand_id)
        assert refreshed_cand.status == "proposed"
    finally:
        registry.register(orig_testing)


async def test_old_worker_submits_late_successful_testing_result(
    db_session: AsyncSession, tmp_path, legacy_repair_adapter
):
    from app.agents.registry import AgentProtocol, AgentType, get_registry
    from app.db.models import Incident, PatchCandidate, ValidationResult

    inc, _, mgr, cand = await _prepare_proposed_candidate(db_session, tmp_path)
    w1 = WorkflowDispatcher("worker_1")
    w2 = WorkflowDispatcher("worker_2")
    job = await w1.enqueue_job(db_session, inc.id)
    job.run_id = inc.active_run_id
    await db_session.commit()
    claimed_1 = await w1.claim_job(db_session, job_id=job.id)
    assert claimed_1 is not None

    # Expire w1 and let w2 claim and complete testing
    claimed_1.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
    await db_session.commit()
    claimed_2 = await w2.claim_job(db_session, job_id=job.id)
    assert claimed_2 is not None

    res_2 = await mgr.run_testing_stage(
        inc.id,
        lease_owner=w2.worker_id,
        job_id=claimed_2.id,
        lease_generation=claimed_2.lease_generation,
    )
    assert res_2["all_passed"] is True

    # Old worker w1 attempts late submission (simulating completed execution)
    registry = get_registry()
    orig_testing = registry.get(AgentType.TESTING)

    class _LateSuccessAgent(AgentProtocol):
        agent_type = AgentType.TESTING
        name = "late_testing"
        owner = "test"
        responsibility = "test"
        inputs = []
        outputs = []

        async def execute(self, inp):
            return await orig_testing.execute(inp)

    registry.register(_LateSuccessAgent())
    try:
        with pytest.raises(ConflictError):
            await mgr.run_testing_stage(
                inc.id,
                lease_owner=w1.worker_id,
                job_id=claimed_1.id,
                lease_generation=claimed_1.lease_generation,
            )
        refreshed_cand = await db_session.get(PatchCandidate, cand.id)
        assert refreshed_cand.status == "validated"
        refreshed_inc = await db_session.get(Incident, inc.id)
        assert refreshed_inc.status == "awaiting_approval"
        passed_vr = await db_session.scalar(
            select(ValidationResult).where(
                ValidationResult.candidate_id == cand.id, ValidationResult.status == "passed"
            )
        )
        assert passed_vr is not None
    finally:
        registry.register(orig_testing)


async def test_cancellation_during_testing_rejects_acceptance(
    db_session: AsyncSession, tmp_path, legacy_repair_adapter
):
    from app.agents.registry import AgentProtocol, AgentType, get_registry
    from app.db.models import Incident, PatchCandidate

    inc, _, mgr, cand = await _prepare_proposed_candidate(db_session, tmp_path)
    inc_id = inc.id
    cand_id = cand.id
    disp = WorkflowDispatcher("worker_cancel")
    job = await disp.enqueue_job(db_session, inc_id)
    job.run_id = inc.active_run_id
    await db_session.commit()
    claimed = await disp.claim_job(db_session, job_id=job.id)
    assert claimed is not None

    registry = get_registry()
    orig_testing = registry.get(AgentType.TESTING)

    class _CancellingTestingAgent(AgentProtocol):
        agent_type = AgentType.TESTING
        name = "cancelling_testing"
        owner = "test"
        responsibility = "test"
        inputs = []
        outputs = []

        async def execute(self, inp):
            await disp.cancel_job(db_session, inc_id, reason="User cancelled during testing")
            return await orig_testing.execute(inp)

    registry.register(_CancellingTestingAgent())
    try:
        with pytest.raises(ConflictError):
            await mgr.run_testing_stage(
                inc_id,
                lease_owner=disp.worker_id,
                job_id=claimed.id,
                lease_generation=claimed.lease_generation,
            )
        refreshed_cand = await db_session.get(PatchCandidate, cand_id)
        assert refreshed_cand.status == "proposed"
        refreshed_inc = await db_session.get(Incident, inc_id)
        assert refreshed_inc.status == "validating"
    finally:
        registry.register(orig_testing)


async def test_concurrent_testing_result_acceptance_independent_sessions(tmp_path, legacy_repair_adapter):
    from app.db.models import PatchCandidate

    db_path = Path(tmp_path) / "concurrent_testing.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", connect_args={"timeout": 30})
    event.listen(engine.sync_engine, "connect", _enable_sqlite_foreign_keys)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with factory() as setup_session:
            inc, _, _, cand = await _prepare_proposed_candidate(setup_session, tmp_path)
            inc_id = inc.id
            cand_id = cand.id

        async def _accept_in_own_session() -> str:
            async with factory() as s:
                try:
                    res = await ManagerAgent(s).run_testing_stage(inc_id)
                    return f"accepted:{res['all_passed']}"
                except ConflictError:
                    return "conflict"

        results = await asyncio.gather(_accept_in_own_session(), _accept_in_own_session())
        assert sorted(results) == ["accepted:True", "conflict"]

        async with factory() as check_session:
            final_cand = await check_session.get(PatchCandidate, cand_id)
            assert final_cand.status == "validated"
    finally:
        await engine.dispose()


async def test_candidate_identity_or_hash_changes_before_testing_acceptance(
    db_session: AsyncSession, tmp_path, legacy_repair_adapter
):
    from app.agents.registry import AgentProtocol, AgentType, get_registry
    from app.db.models import PatchCandidate

    inc, _, mgr, cand = await _prepare_proposed_candidate(db_session, tmp_path)
    inc_id = inc.id
    cand_id = cand.id
    registry = get_registry()
    orig_testing = registry.get(AgentType.TESTING)

    class _MutatingCandidateTestingAgent(AgentProtocol):
        agent_type = AgentType.TESTING
        name = "mutating_cand_testing"
        owner = "test"
        responsibility = "test"
        inputs = []
        outputs = []

        async def execute(self, inp):
            c = await db_session.get(PatchCandidate, cand_id)
            c.patch_hash = "sha256:tampered"
            await db_session.commit()
            return await orig_testing.execute(inp)

    registry.register(_MutatingCandidateTestingAgent())
    try:
        with pytest.raises(ConflictError):
            await mgr.run_testing_stage(inc_id)
        refreshed_cand = await db_session.get(PatchCandidate, cand_id)
        assert refreshed_cand.status == "proposed"
    finally:
        registry.register(orig_testing)


async def test_lease_renewal_with_expired_generation_or_expired_lease_fails(db_session: AsyncSession):
    inc_id = await _make_incident(db_session)
    w1 = WorkflowDispatcher("worker_1")
    w2 = WorkflowDispatcher("worker_2")
    job = await w1.enqueue_job(db_session, inc_id)
    claimed_1 = await w1.claim_job(db_session, job_id=job.id)
    assert claimed_1 is not None and claimed_1.lease_generation == 1

    # Expired lease cannot be renewed even by same worker and generation
    claimed_1.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
    await db_session.commit()
    assert await w1.renew_lease(db_session, claimed_1.id, lease_generation=1) is False

    # Worker 2 reclaims (generation -> 2); Worker 1 cannot renew with generation=1
    claimed_2 = await w2.claim_job(db_session, job_id=claimed_1.id)
    assert claimed_2 is not None and claimed_2.lease_generation == 2
    assert await w1.renew_lease(db_session, claimed_1.id, lease_generation=1) is False
    assert await w2.renew_lease(db_session, claimed_2.id, lease_generation=1) is False


async def test_lease_renewal_requires_a_generation(db_session: AsyncSession):
    incident_id = await _make_incident(db_session)
    worker = WorkflowDispatcher("worker_missing_generation")
    job = await worker.enqueue_job(db_session, incident_id)
    claimed = await worker.claim_job(db_session, job_id=job.id)
    assert claimed is not None

    with pytest.raises(TypeError):
        await worker.renew_lease(db_session, claimed.id)
    assert await worker.renew_lease(db_session, claimed.id, lease_generation=None) is False

    refreshed = await db_session.get(WorkflowJob, claimed.id)
    assert refreshed is not None
    assert refreshed.status == "claimed"
    assert refreshed.lease_generation == claimed.lease_generation
    assert refreshed.lease_expires_at == claimed.lease_expires_at


async def test_valid_heartbeat_renewals_preserve_current_generation(db_session: AsyncSession):
    inc_id = await _make_incident(db_session)
    w1 = WorkflowDispatcher("worker_heartbeat")
    job = await w1.enqueue_job(db_session, inc_id)
    claimed = await w1.claim_job(db_session, job_id=job.id)
    assert claimed is not None and claimed.lease_generation == 1

    assert await w1.renew_lease(db_session, claimed.id, lease_generation=1) is True
    assert await w1.renew_lease(db_session, claimed.id, lease_generation=1) is True

    refreshed = await db_session.get(WorkflowJob, claimed.id)
    assert refreshed is not None
    assert refreshed.lease_generation == 1
    assert refreshed.status == "running"
    assert refreshed.worker_id == "worker_heartbeat"


@pytest.fixture
async def leased_testing_case(tmp_path, legacy_repair_adapter):
    engine, factory = await _make_file_session_factory(tmp_path)
    try:
        async with factory() as session:
            incident, _, _, candidate = await _prepare_proposed_candidate(session, tmp_path)
            dispatcher = WorkflowDispatcher("original-worker")
            job = await dispatcher.enqueue_job(session, incident.id)
            job.run_id = incident.active_run_id
            await session.commit()
            claimed = await dispatcher.claim_job(session, job_id=job.id)
            assert claimed is not None
            yield (
                engine,
                factory,
                incident.id,
                candidate.id,
                incident.active_run_id,
                job.id,
                dispatcher,
                claimed.lease_generation,
            )
    finally:
        await engine.dispose()


async def test_testing_lease_expires_while_waiting_for_write_guard(leased_testing_case, monkeypatch):
    engine, factory, incident_id, candidate_id, run_id, job_id, dispatcher, generation = leased_testing_case
    clock_before = datetime.now(UTC)
    clock_now = clock_before

    class AcceptanceClock:
        @staticmethod
        def now(tz):
            return clock_now.astimezone(tz)

    monkeypatch.setattr(manager_module, "datetime", AcceptanceClock)
    invocation_id = uuid.uuid4()
    monkeypatch.setattr(manager_module, "uuid", SimpleNamespace(uuid4=lambda: invocation_id))
    registry = get_registry()
    original = registry.get(AgentType.TESTING)
    dispatched = asyncio.Event()
    return_result = asyncio.Event()
    attempting_guard = asyncio.Event()

    class PausedTesting:
        agent_type = AgentType.TESTING
        timeout_seconds = original.timeout_seconds

        async def execute(self, inp):
            output = await original.execute(inp)
            dispatched.set()
            await return_result.wait()
            return output

    def observe_write(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE workflow_jobs"):
            attempting_guard.set()

    async def complete():
        async with factory() as session:
            with pytest.raises(ConflictError, match="lease lost, expired, or cancelled"):
                await ManagerAgent(session).run_testing_stage(
                    incident_id, job_id=job_id, lease_owner=dispatcher.worker_id, lease_generation=generation
                )

    registry.register(PausedTesting())
    try:
        async with asyncio.TaskGroup() as tasks:
            completion = tasks.create_task(complete())
            await asyncio.wait_for(dispatched.wait(), timeout=5)
            async with factory() as writer:
                await writer.execute(
                    update(WorkflowJob)
                    .where(WorkflowJob.id == job_id)
                    .values(lease_expires_at=clock_before + timedelta(seconds=1))
                )
                event.listen(engine.sync_engine, "before_cursor_execute", observe_write)
                try:
                    return_result.set()
                    await asyncio.wait_for(attempting_guard.wait(), timeout=5)
                    assert not completion.done()
                    clock_now = clock_before + timedelta(seconds=2)
                    await writer.commit()
                finally:
                    event.remove(engine.sync_engine, "before_cursor_execute", observe_write)
    finally:
        registry.register(original)

    async with factory() as check:
        candidate = await check.get(PatchCandidate, candidate_id)
        run = await check.get(IncidentRun, run_id)
        assert candidate.status == "proposed"
        assert run.state == "validating"
        assert await check.scalar(select(ValidationResult).where(ValidationResult.candidate_id == candidate_id)) is None
        rejection = (
            await check.scalars(
                select(IncidentEvent).where(
                    IncidentEvent.run_id == run_id, IncidentEvent.event_type == "testing_result_rejected"
                )
            )
        ).one()
        payload = json.loads(rejection.payload_json)
        assert (payload["invocation_id"], payload["job_id"], payload["lease_generation"], payload["lease_owner"]) == (
            str(invocation_id),
            job_id,
            generation,
            dispatcher.worker_id,
        )


@pytest.mark.parametrize("same_worker", [False, True], ids=["different-workers", "same-worker"])
async def test_concurrent_stale_testing_responses_preserve_accepted_evidence(
    leased_testing_case, monkeypatch, same_worker
):
    _, factory, incident_id, candidate_id, run_id, job_id, first, initial_generation = leased_testing_case
    second = first if same_worker else WorkflowDispatcher("second-worker")
    current = first if same_worker else WorkflowDispatcher("current-worker")
    workers = (first, second, current)
    invocation_ids = [uuid.uuid4() for _ in workers]
    invocation_sequence = iter(invocation_ids)
    monkeypatch.setattr(manager_module, "uuid", SimpleNamespace(uuid4=lambda: next(invocation_sequence)))
    registry = get_registry()
    original = registry.get(AgentType.TESTING)
    stale_dispatched = asyncio.Queue()
    release_stale = asyncio.Event()
    invocations = 0

    class SequencedTesting:
        agent_type = AgentType.TESTING
        timeout_seconds = original.timeout_seconds

        async def execute(self, inp):
            nonlocal invocations
            index = invocations
            invocations += 1
            output = await original.execute(inp)
            output.data["environment_id"] = f"testing-invocation-{index}"
            if index < 2:
                stale_dispatched.put_nowait(index)
                await release_stale.wait()
            return output

    async def reclaim(dispatcher):
        async with factory() as session:
            job = await session.get(WorkflowJob, job_id)
            job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
            claimed = await dispatcher.claim_job(session, job_id=job_id)
            assert claimed is not None and claimed.worker_id == dispatcher.worker_id
            return claimed.lease_generation

    async def run_testing(dispatcher, generation):
        async with factory() as session:
            return await ManagerAgent(session).run_testing_stage(
                incident_id, job_id=job_id, lease_owner=dispatcher.worker_id, lease_generation=generation
            )

    async def stale_result(dispatcher, generation):
        with pytest.raises(ConflictError, match="lease lost, expired, or cancelled"):
            await run_testing(dispatcher, generation)

    validations = select(ValidationResult).where(ValidationResult.candidate_id == candidate_id)
    registry.register(SequencedTesting())
    try:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(stale_result(first, initial_generation))
            assert await asyncio.wait_for(stale_dispatched.get(), timeout=5) == 0
            second_generation = await reclaim(second)
            assert second_generation == initial_generation + 1
            tasks.create_task(stale_result(second, second_generation))
            assert await asyncio.wait_for(stale_dispatched.get(), timeout=5) == 1
            current_generation = await reclaim(current)
            assert current_generation == second_generation + 1
            assert (await run_testing(current, current_generation))["all_passed"]
            async with factory() as check:
                accepted = (await check.scalars(validations)).one()
                identity = (accepted.id, accepted.patch_hash, accepted.checks_json, accepted.environment_id)
                assert accepted.status == "passed"
                assert accepted.environment_id == "testing-invocation-2"
            release_stale.set()
    finally:
        registry.register(original)

    async with factory() as check:
        accepted = (await check.scalars(validations)).one()
        assert (accepted.id, accepted.patch_hash, accepted.checks_json, accepted.environment_id) == identity
        assert accepted.status == "passed"
        assert (await check.get(PatchCandidate, candidate_id)).status == "validated"
        assert (await check.get(IncidentRun, run_id)).state == "awaiting_approval"
        assert (await check.get(Incident, incident_id)).status == "awaiting_approval"
        audit = (
            await check.scalars(
                select(IncidentEvent).where(
                    IncidentEvent.run_id == run_id, IncidentEvent.event_type == "testing_result_rejected"
                )
            )
        ).all()
        payloads = [json.loads(row.payload_json) for row in audit]
        assert len(payloads) == 2
        assert all(payload["job_id"] == job_id and payload["candidate_id"] == candidate_id for payload in payloads)
        assert {
            (payload["invocation_id"], payload["lease_generation"], payload["lease_owner"], payload["attempt"])
            for payload in payloads
        } == {
            (str(invocation_ids[0]), initial_generation, first.worker_id, 1),
            (str(invocation_ids[1]), second_generation, second.worker_id, 2),
        }
