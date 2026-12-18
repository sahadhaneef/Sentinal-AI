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
from app.trust.contracts import TrustContextDTO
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

    from app.core.errors import ControlledApplyDisabledError

    with pytest.raises(ControlledApplyDisabledError):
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
                invocation_id=admission.invocation_id,
                execution_id=admission.execution_id,
                trust_context=TrustContextDTO(
                    application_id=admission.application_id,
                    repository_id=admission.repository_id,
                    repository_trust_generation=admission.repository_trust_generation,
                    revision_id=admission.revision_id,
                    repository_revision=admission.repository_revision,
                    snapshot_id=admission.snapshot_id,
                    revision_validation_id=admission.revision_validation_id,
                    revision_validation_epoch=admission.revision_validation_epoch,
                ),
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


async def _prepare_approved_diagnosis(session: AsyncSession, tmp_path: Path, *, application_id: str = "app_demo"):
    from app.services.diagnosis_supervisor import DiagnosisSupervisor

    from .test_diagnosis_supervisor import _registered_incident, _Worker

    inc, reg, _, blob_store = await _registered_incident(session, tmp_path, application_id=application_id)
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


async def _prepare_proposed_candidate(session: AsyncSession, tmp_path: Path, *, application_id: str = "app_demo"):
    from app.db.models import PatchCandidate

    inc, reg, mgr = await _prepare_approved_diagnosis(session, tmp_path, application_id=application_id)
    repair_res = await mgr.run_repair_stage(inc.id)
    cand = await session.get(PatchCandidate, repair_res["candidate_id"])
    assert cand is not None
    assert cand.revision_id == inc.revision_id
    assert cand.snapshot_id == inc.snapshot_id
    return inc, reg, mgr, cand


async def test_legacy_candidate_remains_auditable_but_cannot_be_approved(
    db_session: AsyncSession, tmp_path: Path, legacy_repair_adapter
):
    from app.core.errors import CandidateStaleError
    from app.db.models import ApprovalDecision, PatchCandidate

    inc, _, mgr, candidate = await _prepare_proposed_candidate(db_session, tmp_path)
    tested = await mgr.run_testing_stage(inc.id)
    assert tested["all_passed"] is True

    candidate.repository_id = None
    candidate.repository_trust_generation = None
    candidate.revision_id = None
    candidate.snapshot_id = None
    candidate.revision_validation_id = None
    candidate.revision_validation_epoch = None
    candidate.testing_run_id = None
    await db_session.commit()

    historical_candidate = await db_session.get(PatchCandidate, candidate.id)
    assert historical_candidate is not None
    assert historical_candidate.status == "validated"
    assert historical_candidate.patch_hash == candidate.patch_hash
    assert historical_candidate.repository_id is None
    assert historical_candidate.repository_trust_generation is None
    assert historical_candidate.revision_validation_id is None
    assert historical_candidate.revision_validation_epoch is None

    with pytest.raises(CandidateStaleError):
        await mgr.approve_candidate(
            inc.id, candidate.id, candidate.patch_hash, candidate.base_revision, "approve", "legacy_reviewer", "audit"
        )

    assert (
        await db_session.scalar(select(ApprovalDecision).where(ApprovalDecision.candidate_id == candidate.id)) is None
    )
    historical_candidate = await db_session.get(PatchCandidate, candidate.id)
    assert historical_candidate is not None and historical_candidate.status == "stale"


async def test_legacy_passed_validation_remains_auditable_but_cannot_authorize_approval(
    db_session: AsyncSession, tmp_path: Path, legacy_repair_adapter
):
    from app.core.errors import TestsNotPassedError
    from app.db.models import ApprovalDecision, ValidationResult

    inc, _, mgr, candidate = await _prepare_proposed_candidate(db_session, tmp_path)
    tested = await mgr.run_testing_stage(inc.id)
    assert tested["all_passed"] is True
    validation = await db_session.scalar(select(ValidationResult).where(ValidationResult.candidate_id == candidate.id))
    assert validation is not None and validation.status == "passed"

    validation.repository_id = None
    validation.repository_trust_generation = None
    validation.revision_id = None
    validation.snapshot_id = None
    validation.revision_validation_id = None
    validation.revision_validation_epoch = None
    validation.workflow_run_id = None
    validation.testing_run_id = None
    await db_session.commit()

    historical_validation = await db_session.get(ValidationResult, validation.id)
    assert historical_validation is not None and historical_validation.status == "passed"
    assert historical_validation.candidate_id == candidate.id
    assert historical_validation.patch_hash == candidate.patch_hash
    assert historical_validation.repository_id is None
    assert historical_validation.repository_trust_generation is None
    assert historical_validation.revision_validation_id is None
    assert historical_validation.revision_validation_epoch is None

    with pytest.raises(TestsNotPassedError):
        await mgr.approve_candidate(
            inc.id, candidate.id, candidate.patch_hash, candidate.base_revision, "approve", "legacy_reviewer", "audit"
        )

    await db_session.refresh(candidate)
    await db_session.refresh(validation)
    assert (
        await db_session.scalar(select(ApprovalDecision).where(ApprovalDecision.candidate_id == candidate.id)) is None
    )
    historical_validation = await db_session.get(ValidationResult, validation.id)
    assert historical_validation is not None and historical_validation.status == "passed"


async def test_legacy_candidate_and_passed_validation_together_cannot_authorize_approval(
    db_session: AsyncSession, tmp_path: Path, legacy_repair_adapter
):
    from app.core.errors import CandidateStaleError
    from app.db.models import ApprovalDecision, PatchCandidate, ValidationResult

    inc, _, mgr, candidate = await _prepare_proposed_candidate(db_session, tmp_path)
    tested = await mgr.run_testing_stage(inc.id)
    assert tested["all_passed"] is True
    validation = await db_session.scalar(select(ValidationResult).where(ValidationResult.candidate_id == candidate.id))
    assert validation is not None and validation.status == "passed"

    candidate.repository_id = None
    candidate.repository_trust_generation = None
    candidate.revision_id = None
    candidate.snapshot_id = None
    candidate.revision_validation_id = None
    candidate.revision_validation_epoch = None
    candidate.testing_run_id = None
    validation.repository_id = None
    validation.repository_trust_generation = None
    validation.revision_id = None
    validation.snapshot_id = None
    validation.revision_validation_id = None
    validation.revision_validation_epoch = None
    validation.workflow_run_id = None
    validation.testing_run_id = None
    await db_session.commit()

    historical_candidate = await db_session.get(PatchCandidate, candidate.id)
    historical_validation = await db_session.get(ValidationResult, validation.id)
    assert historical_candidate is not None and historical_candidate.patch_hash == candidate.patch_hash
    assert historical_validation is not None and historical_validation.status == "passed"
    assert historical_validation.candidate_id == historical_candidate.id
    assert historical_candidate.repository_trust_generation is None
    assert historical_validation.repository_trust_generation is None

    with pytest.raises(CandidateStaleError):
        await mgr.approve_candidate(
            inc.id, candidate.id, candidate.patch_hash, candidate.base_revision, "approve", "legacy_reviewer", "audit"
        )

    assert (
        await db_session.scalar(select(ApprovalDecision).where(ApprovalDecision.candidate_id == candidate.id)) is None
    )
    assert (await db_session.get(ValidationResult, validation.id)).status == "passed"


@pytest.mark.parametrize(
    ("field", "incorrect_value", "error_fragment"),
    [
        ("trust_context.application_id", "incorrect", "trust_context does not match"),
        ("trust_context.repository_id", "incorrect", "trust_context does not match"),
        ("trust_context.repository_revision", "incorrect", "trust_context does not match"),
        ("trust_context.revision_id", "incorrect", "trust_context does not match"),
        ("trust_context.snapshot_id", "incorrect", "trust_context does not match"),
        ("trust_context.repository_trust_generation", 999, "trust_context does not match"),
        ("testing_invocation_id", "incorrect_invocation_id", "testing_invocation_id does not match"),
        ("incident_id", "incorrect_incident_id", "incident_id does not match"),
        ("trust_context.revision_validation_id", "incorrect_validation_id", "trust_context does not match"),
        ("trust_context.revision_validation_epoch", 999, "trust_context does not match"),
        ("workflow_run_id", "incorrect_workflow_run_id", "workflow_run_id does not match"),
        ("candidate_id", "incorrect_candidate_id", "candidate_id does not match"),
        ("patch_hash", "0" * 64, "patch_hash does not match"),
        ("testing_run_id", "incorrect_testing_run_id", "testing_run_id does not match"),
    ],
)
async def test_testing_result_identity_mismatch_is_not_accepted(
    db_session: AsyncSession,
    tmp_path: Path,
    field: str,
    incorrect_value: str | int,
    error_fragment: str,
    legacy_repair_adapter,
):
    from app.agents.registry import AgentProtocol, AgentType, get_registry
    from app.db.models import AgentExecution, IncidentEvent, ValidationResult

    inc, _, mgr, candidate = await _prepare_proposed_candidate(db_session, tmp_path)
    registry = get_registry()
    original_testing = registry.get(AgentType.TESTING)

    class MismatchedTestingResultAgent(AgentProtocol):
        agent_type = AgentType.TESTING
        name = "mismatched_testing_result"
        owner = "test"
        responsibility = "Return valid Testing evidence with one incorrect reserved identity field."
        inputs = []
        outputs = []

        async def execute(self, inp):
            output = await original_testing.execute(inp)
            assert output.success
            changed = dict(output.data)
            if field.startswith("trust_context."):
                trust_context = dict(changed["trust_context"])
                trust_context[field.split(".", 1)[1]] = incorrect_value
                changed["trust_context"] = trust_context
            else:
                changed[field] = incorrect_value
            output.data = changed
            return output

    registry.register(MismatchedTestingResultAgent())
    try:
        result = await mgr.run_testing_stage(inc.id)
    finally:
        registry.register(original_testing)

    assert result["all_passed"] is False
    assert error_fragment in " ".join(result["validation_errors"])
    await db_session.refresh(candidate)
    assert candidate.status == "failed"
    validations = (
        await db_session.scalars(select(ValidationResult).where(ValidationResult.candidate_id == candidate.id))
    ).all()
    assert validations
    assert all(validation.status != "passed" for validation in validations)
    execution = await db_session.scalar(
        select(AgentExecution).where(
            AgentExecution.run_id == candidate.run_id,
            AgentExecution.agent_type == "testing",
        )
    )
    assert execution is not None and execution.status == "error"
    audit = await db_session.scalar(
        select(IncidentEvent).where(
            IncidentEvent.incident_id == inc.id,
            IncidentEvent.event_type == "revision_requested",
        )
    )
    assert audit is not None and error_fragment in audit.payload_json


async def test_valid_current_generation_testing_evidence_is_accepted(
    db_session: AsyncSession, tmp_path: Path, legacy_repair_adapter
):
    from app.db.models import ValidationResult

    inc, _, mgr, candidate = await _prepare_proposed_candidate(db_session, tmp_path)
    result = await mgr.run_testing_stage(inc.id)

    assert result["all_passed"] is True
    assert result["status"] == "passed"
    await db_session.refresh(candidate)
    assert candidate.status == "validated"
    evidence = await db_session.scalar(
        select(ValidationResult).where(
            ValidationResult.candidate_id == candidate.id,
            ValidationResult.status == "passed",
        )
    )
    assert evidence is not None
    assert evidence.repository_trust_generation == candidate.repository_trust_generation
    assert evidence.revision_validation_id == candidate.revision_validation_id
    assert evidence.revision_validation_epoch == candidate.revision_validation_epoch
    assert evidence.snapshot_id == candidate.snapshot_id
    assert evidence.workflow_run_id == inc.active_run_id
    assert evidence.testing_run_id == candidate.testing_run_id
    assert evidence.patch_hash == candidate.patch_hash


async def test_repair_result_with_mismatched_reserved_candidate_id_is_rejected(
    db_session: AsyncSession, tmp_path: Path
):
    from app.agents.registry import AgentProtocol, AgentType, get_registry
    from app.db.models import Artifact, PatchCandidate

    inc, _, mgr = await _prepare_approved_diagnosis(db_session, tmp_path)
    registry = get_registry()
    original_repair = registry.get(AgentType.REPAIR)

    class IncorrectCandidateIdRepairAgent(AgentProtocol):
        agent_type = AgentType.REPAIR
        name = "incorrect_candidate_id_repair"
        owner = "test"
        responsibility = "Return a valid Repair result with an incorrect candidate identity."
        inputs = []
        outputs = []

        async def execute(self, inp):
            output = await original_repair.execute(inp)
            assert output.success and output.data["candidate_id"] == inp.extra["candidate_id"]
            output.data["candidate_id"] = "cand_incorrect_reserved_id"
            return output

    existing_diff_artifact_ids = set(
        (await db_session.scalars(select(Artifact.id).where(Artifact.kind == "diff"))).all()
    )
    registry.register(IncorrectCandidateIdRepairAgent())
    try:
        result = await mgr.run_repair_stage(inc.id)
    finally:
        registry.register(original_repair)

    assert result["status"] == "manual_review"
    assert "candidate_id does not match the Manager reservation" in result["error"]
    assert await db_session.scalar(select(PatchCandidate).where(PatchCandidate.incident_id == inc.id)) is None
    persisted_diff_artifact_ids = set(
        (await db_session.scalars(select(Artifact.id).where(Artifact.kind == "diff"))).all()
    )
    assert persisted_diff_artifact_ids == existing_diff_artifact_ids


async def test_repair_result_with_mismatched_workflow_run_id_is_rejected(db_session: AsyncSession, tmp_path: Path):
    from app.agents.registry import AgentProtocol, AgentType, get_registry
    from app.db.models import Artifact, IncidentEvent, PatchCandidate

    inc, _, mgr = await _prepare_approved_diagnosis(db_session, tmp_path)
    registry = get_registry()
    original_repair = registry.get(AgentType.REPAIR)

    class IncorrectWorkflowRunIdRepairAgent(AgentProtocol):
        agent_type = AgentType.REPAIR
        name = "incorrect_workflow_run_id_repair"
        owner = "test"
        responsibility = "Return a valid result with an incorrect workflow run ID."
        inputs = []
        outputs = []

        async def execute(self, inp):
            output = await original_repair.execute(inp)
            assert output.success and output.data["workflow_run_id"] == inp.run_id
            output.data = {**output.data, "workflow_run_id": "incorrect_workflow_run_id"}
            return output

    before_artifacts = set((await db_session.scalars(select(Artifact.id).where(Artifact.kind == "diff"))).all())
    registry.register(IncorrectWorkflowRunIdRepairAgent())
    try:
        result = await mgr.run_repair_stage(inc.id)
    finally:
        registry.register(original_repair)

    assert result["status"] == "manual_review"
    assert "workflow run does not match Manager state" in result["error"]
    assert await db_session.scalar(select(PatchCandidate).where(PatchCandidate.incident_id == inc.id)) is None
    assert set((await db_session.scalars(select(Artifact.id).where(Artifact.kind == "diff"))).all()) == before_artifacts
    audit = await db_session.scalar(
        select(IncidentEvent).where(IncidentEvent.incident_id == inc.id, IncidentEvent.event_type == "manual_review")
    )
    assert audit is not None and result["error"] in audit.payload_json


async def test_repair_result_with_mismatched_testing_run_id_is_rejected(db_session: AsyncSession, tmp_path: Path):
    from app.agents.registry import AgentProtocol, AgentType, get_registry
    from app.db.models import Artifact, IncidentEvent, PatchCandidate

    inc, _, mgr = await _prepare_approved_diagnosis(db_session, tmp_path)
    registry = get_registry()
    original_repair = registry.get(AgentType.REPAIR)

    class IncorrectTestingRunIdRepairAgent(AgentProtocol):
        agent_type = AgentType.REPAIR
        name = "incorrect_testing_run_id_repair"
        owner = "test"
        responsibility = "Return a valid result with an incorrect Testing run ID."
        inputs = []
        outputs = []

        async def execute(self, inp):
            output = await original_repair.execute(inp)
            assert output.success and output.data["testing_run_id"] == inp.extra["testing_run_id"]
            output.data = {**output.data, "testing_run_id": "incorrect_testing_run_id"}
            return output

    before_artifacts = set((await db_session.scalars(select(Artifact.id).where(Artifact.kind == "diff"))).all())
    registry.register(IncorrectTestingRunIdRepairAgent())
    try:
        result = await mgr.run_repair_stage(inc.id)
    finally:
        registry.register(original_repair)

    assert result["status"] == "manual_review"
    assert "testing_run_id does not match the Manager reservation" in result["error"]
    assert await db_session.scalar(select(PatchCandidate).where(PatchCandidate.incident_id == inc.id)) is None
    assert set((await db_session.scalars(select(Artifact.id).where(Artifact.kind == "diff"))).all()) == before_artifacts
    audit = await db_session.scalar(
        select(IncidentEvent).where(IncidentEvent.incident_id == inc.id, IncidentEvent.event_type == "manual_review")
    )
    assert audit is not None and result["error"] in audit.payload_json


@pytest.mark.parametrize(
    ("field", "incorrect_value"),
    [
        ("application_id", "incorrect"),
        ("repository_id", "incorrect"),
        ("revision_id", "incorrect"),
        ("repository_revision", "incorrect"),
        ("repository_trust_generation", 999),
        ("revision_validation_id", "incorrect_validation_id"),
        ("revision_validation_epoch", 999),
        ("snapshot_id", "incorrect_snapshot_id"),
    ],
)
async def test_repair_result_with_mismatched_trust_context_is_rejected(
    db_session: AsyncSession,
    tmp_path: Path,
    field: str,
    incorrect_value: str | int,
):
    from app.agents.registry import AgentProtocol, AgentType, get_registry
    from app.db.models import Artifact, IncidentEvent, PatchCandidate

    inc, _, mgr = await _prepare_approved_diagnosis(db_session, tmp_path)
    registry = get_registry()
    original_repair = registry.get(AgentType.REPAIR)

    class IncorrectTrustContextRepairAgent(AgentProtocol):
        agent_type = AgentType.REPAIR
        name = "incorrect_trust_context_repair"
        owner = "test"
        responsibility = "Return a valid result with one incorrect trust context field."
        inputs = []
        outputs = []

        async def execute(self, inp):
            output = await original_repair.execute(inp)
            assert output.success and output.data["trust_context"] == inp.extra["trust_context"]
            context = dict(output.data["trust_context"])
            context[field] = incorrect_value
            output.data = {**output.data, "trust_context": context}
            return output

    before_artifacts = set((await db_session.scalars(select(Artifact.id).where(Artifact.kind == "diff"))).all())
    registry.register(IncorrectTrustContextRepairAgent())
    try:
        result = await mgr.run_repair_stage(inc.id)
    finally:
        registry.register(original_repair)

    assert result["status"] == "manual_review"
    assert "trust_context does not match the Manager-issued context" in result["error"]
    assert await db_session.scalar(select(PatchCandidate).where(PatchCandidate.incident_id == inc.id)) is None
    assert set((await db_session.scalars(select(Artifact.id).where(Artifact.kind == "diff"))).all()) == before_artifacts
    audit = await db_session.scalar(
        select(IncidentEvent).where(IncidentEvent.incident_id == inc.id, IncidentEvent.event_type == "manual_review")
    )
    assert audit is not None and result["error"] in audit.payload_json


async def test_repair_result_from_outdated_repository_generation_is_rejected(db_session: AsyncSession, tmp_path: Path):
    from app.agents.registry import AgentProtocol, AgentType, get_registry
    from app.db.models import Artifact, IncidentEvent, PatchCandidate, Repository
    from app.services.blob_store import ContentAddressedBlobStore

    inc, _, mgr = await _prepare_approved_diagnosis(db_session, tmp_path)
    repo = await db_session.get(Repository, inc.repository_id)
    assert repo is not None and repo.trust_generation is not None
    initial_generation = repo.trust_generation
    registry = get_registry()
    original_repair = registry.get(AgentType.REPAIR)

    class StaleGenerationRepairAgent(AgentProtocol):
        agent_type = AgentType.REPAIR
        name = "stale_generation_repair"
        owner = "test"
        responsibility = "Return a previously valid result after repository trust advances."
        inputs = []
        outputs = []

        async def execute(self, inp):
            output = await original_repair.execute(inp)
            assert output.success
            assert output.data["trust_context"]["repository_trust_generation"] == initial_generation
            trust = ManagerAgent(db_session)
            revoked = await trust.revoke_repository(
                repo.id, expected_generation=initial_generation, actor_id="test", reason="acceptance race"
            )
            active = await trust.reactivate_repository(
                repo.id, expected_generation=revoked.trust_generation, actor_id="test", reason="acceptance race"
            )
            current_context = await trust.revalidate_revision(
                inc.revision_id,
                actor_id="test",
                reason="acceptance race",
                blob_store=ContentAddressedBlobStore(tmp_path / "blobs"),
            )
            assert active.trust_generation == initial_generation + 2
            assert current_context.repository_trust_generation == initial_generation + 2
            return output

    before_artifacts = set((await db_session.scalars(select(Artifact.id).where(Artifact.kind == "diff"))).all())
    registry.register(StaleGenerationRepairAgent())
    try:
        result = await mgr.run_repair_stage(inc.id)
    finally:
        registry.register(original_repair)

    assert result["status"] == "manual_review"
    assert await db_session.scalar(select(PatchCandidate).where(PatchCandidate.incident_id == inc.id)) is None
    assert set((await db_session.scalars(select(Artifact.id).where(Artifact.kind == "diff"))).all()) == before_artifacts
    audit = await db_session.scalar(
        select(IncidentEvent).where(IncidentEvent.incident_id == inc.id, IncidentEvent.event_type == "manual_review")
    )
    assert audit is not None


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
    from app.core.errors import ControlledApplyDisabledError

    with pytest.raises(ControlledApplyDisabledError):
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
    db_session: AsyncSession, db_engine, tmp_path, legacy_repair_adapter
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
            factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
            async with factory() as revoker:
                r = await revoker.get(RegisteredRevision, inc.revision_id)
                r.status = "revoked"
                await revoker.commit()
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
        assert vr is None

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

    from app.core.errors import ControlledApplyDisabledError

    with pytest.raises(ControlledApplyDisabledError):
        await mgr.apply_approved_patch(inc.id, cand.id, cand.patch_hash, cand.base_revision)

    refreshed_cand = await db_session.get(PatchCandidate, cand.id)
    assert refreshed_cand.status == "approved"


async def test_testing_lease_expiry_rejects_acceptance(tmp_path: Path, legacy_repair_adapter):
    from sqlalchemy import update

    from app.agents.registry import AgentProtocol, AgentType, get_registry
    from app.db.models import Incident, IncidentEvent, PatchCandidate, ValidationResult

    engine, factory = await _make_file_session_factory(tmp_path)
    entered_worker = asyncio.Event()
    lease_expired = asyncio.Event()
    registry = get_registry()
    orig_testing = registry.get(AgentType.TESTING)
    try:
        async with factory() as db_session:
            db_session.add(
                Application(
                    id="app_demo",
                    name="Lease race test",
                    description="temporary file-backed concurrency fixture",
                    workspace_key="lease-race",
                    repository_revision="abc123",
                    monitoring_enabled=True,
                    status="healthy",
                    supported_errors="[]",
                )
            )
            await db_session.commit()
            inc, _, mgr, cand = await _prepare_proposed_candidate(db_session, tmp_path)
            inc_id, cand_id = inc.id, cand.id
            disp = WorkflowDispatcher("worker_exp")
            job = await disp.enqueue_job(db_session, inc_id)
            job.run_id = inc.active_run_id
            await db_session.commit()
            claimed = await disp.claim_job(db_session, job_id=job.id)
            assert claimed is not None
            job_id, generation = claimed.id, claimed.lease_generation

            class _ExpiringTestingAgent(AgentProtocol):
                agent_type = AgentType.TESTING
                name = "expiring_testing"
                owner = "test"
                responsibility = "test"
                inputs = []
                outputs = []

                async def execute(self, inp):
                    entered_worker.set()
                    await lease_expired.wait()
                    return await orig_testing.execute(inp)

            registry.register(_ExpiringTestingAgent())
            stage_task = asyncio.create_task(
                mgr.run_testing_stage(
                    inc_id,
                    lease_owner=disp.worker_id,
                    job_id=job_id,
                    lease_generation=generation,
                )
            )
            await asyncio.wait_for(entered_worker.wait(), timeout=5)
            async with factory() as leaser:
                await leaser.execute(
                    update(WorkflowJob)
                    .where(
                        WorkflowJob.id == job_id,
                        WorkflowJob.worker_id == disp.worker_id,
                        WorkflowJob.lease_generation == generation,
                    )
                    .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=10))
                )
                await leaser.commit()
            lease_expired.set()

            with pytest.raises(ConflictError):
                await stage_task
            refreshed_cand = await db_session.get(PatchCandidate, cand_id)
            assert refreshed_cand.status == "proposed"
            refreshed_inc = await db_session.get(Incident, inc_id)
            assert refreshed_inc.status == "validating"
            assert (
                await db_session.scalar(select(ValidationResult).where(ValidationResult.candidate_id == cand_id))
                is None
            )
            ev = await db_session.scalar(
                select(IncidentEvent).where(
                    IncidentEvent.incident_id == inc_id,
                    IncidentEvent.event_type == "testing_result_rejected",
                )
            )
            assert ev is not None
            event_payload = json.loads(ev.payload_json)
            assert event_payload["lease_generation"] == generation
            assert event_payload["reason"]
            assert str(uuid.UUID(event_payload["invocation_id"])) == event_payload["invocation_id"]
    finally:
        registry.register(orig_testing)
        await engine.dispose()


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


async def test_repository_revocation_orders_testing_acceptance_independent_sessions(
    tmp_path: Path, legacy_repair_adapter
):
    """Acceptance linearizes at Manager's trust CAS; a later revoke makes it historical."""
    from app.agents.registry import AgentProtocol, AgentType, get_registry
    from app.core.errors import ControlledApplyDisabledError
    from app.db.models import ApprovalDecision, IncidentEvent, PatchCandidate, Repository, ValidationResult

    engine, factory = await _make_file_session_factory(tmp_path)
    registry = get_registry()
    original_testing = registry.get(AgentType.TESTING)
    try:
        async with factory() as setup:
            setup.add(
                Application(
                    id="app_demo",
                    name="Trust race test",
                    description="file backed trust acceptance race",
                    workspace_key="trust-race",
                    repository_revision="abc123",
                    monitoring_enabled=True,
                    status="degraded",
                    supported_errors='["NullReferenceError"]',
                )
            )
            await setup.commit()

        # Ordering A: the complete Manager Testing transaction commits first.
        async with factory() as setup:
            inc, _, _, candidate = await _prepare_proposed_candidate(setup, tmp_path)
            incident_id, candidate_id = inc.id, candidate.id
            repository_id = inc.repository_id
            generation = candidate.repository_trust_generation

        acceptance_committed = asyncio.Event()
        original_execute = original_testing.execute

        class _SignalAfterTesting(AgentProtocol):
            agent_type = AgentType.TESTING
            name = "signal_after_testing"
            owner = "test"
            responsibility = "test"
            inputs = []
            outputs = []

            async def execute(self, inp):
                result = await original_execute(inp)
                acceptance_committed.set()
                return result

        registry.register(_SignalAfterTesting())
        async with factory() as testing_session:
            accepted = await ManagerAgent(testing_session).run_testing_stage(incident_id)
        assert acceptance_committed.is_set()
        assert accepted["all_passed"] is True

        async with factory() as revoker:
            revoked = await ManagerAgent(revoker).revoke_repository(
                repository_id, expected_generation=generation, actor_id="test", reason="after Testing acceptance"
            )
        assert revoked.trust_generation == generation + 1

        async with factory() as reviewer:
            evidence = await reviewer.scalar(
                select(ValidationResult).where(ValidationResult.candidate_id == candidate_id)
            )
            assert evidence is not None and evidence.status == "passed"
            assert evidence.repository_trust_generation == generation
            with pytest.raises(CandidateStaleError):
                await ManagerAgent(reviewer).approve_candidate(
                    incident_id,
                    candidate_id,
                    candidate.patch_hash,
                    candidate.base_revision,
                    "approve",
                    "reviewer",
                    "old",
                )
            with pytest.raises(ControlledApplyDisabledError):
                await ManagerAgent(reviewer).apply_approved_patch(
                    incident_id, candidate_id, candidate.patch_hash, candidate.base_revision
                )
            assert (
                await reviewer.scalar(select(ApprovalDecision).where(ApprovalDecision.candidate_id == candidate_id))
                is None
            )

        # Ordering B: Testing is suspended after dispatch; independent revocation commits before Manager acceptance.
        async with factory() as setup:
            setup.add(
                Application(
                    id="app_demo_second",
                    name="Trust race second scenario",
                    description="independent old-generation candidate",
                    workspace_key="trust-race-second",
                    repository_revision="abc123",
                    monitoring_enabled=True,
                    status="degraded",
                    supported_errors='["NullReferenceError"]',
                )
            )
            await setup.commit()
            inc2, _, _, candidate2 = await _prepare_proposed_candidate(
                setup, tmp_path, application_id="app_demo_second"
            )
            incident2_id, candidate2_id = inc2.id, candidate2.id
            repository2_id = inc2.repository_id
            generation2 = candidate2.repository_trust_generation

        dispatched = asyncio.Event()
        resume_worker = asyncio.Event()

        class _PausedTesting(AgentProtocol):
            agent_type = AgentType.TESTING
            name = "paused_testing_for_repository_revoke"
            owner = "test"
            responsibility = "test"
            inputs = []
            outputs = []

            async def execute(self, inp):
                dispatched.set()
                await resume_worker.wait()
                return await original_execute(inp)

        registry.register(_PausedTesting())

        async def _accept_after_pause():
            async with factory() as acceptance_session:
                return await ManagerAgent(acceptance_session).run_testing_stage(incident2_id)

        acceptance_task = asyncio.create_task(_accept_after_pause())
        await dispatched.wait()
        async with factory() as revoker:
            revoked2 = await ManagerAgent(revoker).revoke_repository(
                repository2_id, expected_generation=generation2, actor_id="test", reason="before Testing acceptance"
            )
        assert revoked2.trust_generation == generation2 + 1
        resume_worker.set()
        rejected = await acceptance_task
        assert rejected["status"] == "manual_review"
        assert rejected["all_passed"] is False

        async with factory() as audit:
            stale_candidate = await audit.get(PatchCandidate, candidate2_id)
            assert stale_candidate.status == "stale"
            assert (
                await audit.scalar(select(ValidationResult).where(ValidationResult.candidate_id == candidate2_id))
                is None
            )
            rejected_event = await audit.scalar(
                select(IncidentEvent).where(
                    IncidentEvent.incident_id == incident2_id,
                    IncidentEvent.event_type == "testing_rejected_revoked",
                )
            )
            assert rejected_event is not None
            assert rejected_event.run_id == candidate2.run_id
            repository = await audit.get(Repository, repository2_id)
            assert repository.trust_generation == generation2 + 1
    finally:
        registry.register(original_testing)
        await engine.dispose()


async def test_repository_revocation_orders_human_approval_independent_sessions(tmp_path: Path, legacy_repair_adapter):
    """Approval and repository revocation serialize through Manager's trust checks."""
    from app.core.errors import ControlledApplyDisabledError
    from app.db.models import ApprovalDecision, PatchCandidate, Repository, ValidationResult

    engine, factory = await _make_file_session_factory(tmp_path)
    try:
        async with factory() as setup:
            setup.add(
                Application(
                    id="app_demo",
                    name="Approval trust race A",
                    description="file backed approval/revocation ordering",
                    workspace_key="approval-trust-race-a",
                    repository_revision="abc123",
                    monitoring_enabled=True,
                    status="degraded",
                    supported_errors='["NullReferenceError"]',
                )
            )
            await setup.commit()
            inc, _, _, candidate = await _prepare_proposed_candidate(setup, tmp_path)
            incident_id, candidate_id = inc.id, candidate.id
            repository_id = inc.repository_id
            generation = candidate.repository_trust_generation
            tested = await ManagerAgent(setup).run_testing_stage(incident_id)
            assert tested["all_passed"] is True

        approval_committed = asyncio.Event()

        async def _approve_then_signal() -> None:
            async with factory() as approver:
                await ManagerAgent(approver).approve_candidate(
                    incident_id,
                    candidate_id,
                    candidate.patch_hash,
                    candidate.base_revision,
                    "approve",
                    "reviewer_a",
                    "approved before revoke",
                )
                approval_committed.set()

        approval_task = asyncio.create_task(_approve_then_signal())
        await approval_committed.wait()
        async with factory() as revoker:
            revoked = await ManagerAgent(revoker).revoke_repository(
                repository_id, expected_generation=generation, actor_id="test", reason="after approval"
            )
        await approval_task
        assert revoked.trust_generation == generation + 1

        async with factory() as audit:
            approval = await audit.scalar(select(ApprovalDecision).where(ApprovalDecision.candidate_id == candidate_id))
            evidence = await audit.scalar(select(ValidationResult).where(ValidationResult.candidate_id == candidate_id))
            assert approval is not None
            assert approval.repository_trust_generation == generation
            assert evidence is not None and evidence.status == "passed"
            assert evidence.repository_trust_generation == generation
            with pytest.raises(ControlledApplyDisabledError):
                await ManagerAgent(audit).apply_approved_patch(
                    incident_id, candidate_id, candidate.patch_hash, candidate.base_revision
                )

        # Ordering B uses a distinct application/repository and commits revocation before approval starts.
        async with factory() as setup:
            setup.add(
                Application(
                    id="app_demo_second",
                    name="Approval trust race B",
                    description="old-generation approval rejected after revoke",
                    workspace_key="approval-trust-race-b",
                    repository_revision="abc123",
                    monitoring_enabled=True,
                    status="degraded",
                    supported_errors='["NullReferenceError"]',
                )
            )
            await setup.commit()
            inc2, _, _, candidate2 = await _prepare_proposed_candidate(
                setup, tmp_path, application_id="app_demo_second"
            )
            incident2_id, candidate2_id = inc2.id, candidate2.id
            repository2_id = inc2.repository_id
            generation2 = candidate2.repository_trust_generation
            tested2 = await ManagerAgent(setup).run_testing_stage(incident2_id)
            assert tested2["all_passed"] is True

        revocation_committed = asyncio.Event()

        async def _revoke_then_signal() -> None:
            async with factory() as revoker:
                await ManagerAgent(revoker).revoke_repository(
                    repository2_id,
                    expected_generation=generation2,
                    actor_id="test",
                    reason="before approval",
                )
                revocation_committed.set()

        revoke_task = asyncio.create_task(_revoke_then_signal())
        await revocation_committed.wait()
        await revoke_task
        async with factory() as approver:
            with pytest.raises(CandidateStaleError):
                await ManagerAgent(approver).approve_candidate(
                    incident2_id,
                    candidate2_id,
                    candidate2.patch_hash,
                    candidate2.base_revision,
                    "approve",
                    "reviewer_b",
                    "stale generation",
                )

        async with factory() as audit:
            assert (
                await audit.scalar(select(ApprovalDecision).where(ApprovalDecision.candidate_id == candidate2_id))
                is None
            )
            evidence2 = await audit.scalar(
                select(ValidationResult).where(ValidationResult.candidate_id == candidate2_id)
            )
            assert evidence2 is not None and evidence2.status == "passed"
            assert evidence2.repository_trust_generation == generation2
            repository = await audit.get(Repository, repository2_id)
            assert repository.trust_generation == generation2 + 1
            stale = await audit.get(PatchCandidate, candidate2_id)
            assert stale.status == "stale"
    finally:
        await engine.dispose()


async def test_stale_testing_worker_rejected_after_repository_generation_changes(tmp_path: Path, legacy_repair_adapter):
    from app.agents.registry import AgentProtocol, AgentType, get_registry
    from app.db.models import IncidentEvent, PatchCandidate, RegisteredRevision, Repository, ValidationResult
    from app.services.blob_store import ContentAddressedBlobStore

    engine, factory = await _make_file_session_factory(tmp_path)
    registry = get_registry()
    original_testing = registry.get(AgentType.TESTING)
    try:
        async with factory() as setup:
            setup.add(
                Application(
                    id="app_demo",
                    name="Stale generation worker",
                    description="old Testing context must not be accepted",
                    workspace_key="stale-generation-worker",
                    repository_revision="abc123",
                    monitoring_enabled=True,
                    status="healthy",
                    supported_errors='["NullReferenceError"]',
                )
            )
            await setup.commit()
            incident, _, _, candidate = await _prepare_proposed_candidate(setup, tmp_path)
            test_blob_store = ContentAddressedBlobStore(tmp_path / "blobs")
            incident_id, candidate_id = incident.id, candidate.id
            repository_id, revision_id = incident.repository_id, incident.revision_id
            old_generation = candidate.repository_trust_generation
            old_validation_id = candidate.revision_validation_id

        worker_started = asyncio.Event()
        release_worker = asyncio.Event()

        class _PausedOldGenerationWorker(AgentProtocol):
            agent_type = AgentType.TESTING
            name = "paused_old_generation_testing"
            owner = "test"
            responsibility = "test"
            inputs = []
            outputs = []

            async def execute(self, inp):
                assert inp.extra["trust_context"]["repository_trust_generation"] == old_generation
                assert inp.extra["trust_context"]["revision_validation_id"] == old_validation_id
                worker_started.set()
                await release_worker.wait()
                return await original_testing.execute(inp)

        registry.register(_PausedOldGenerationWorker())

        async def _submit_old_result():
            async with factory() as manager_session:
                return await ManagerAgent(manager_session).run_testing_stage(incident_id)

        worker_task = asyncio.create_task(_submit_old_result())
        await worker_started.wait()
        async with factory() as lifecycle:
            trust = ManagerAgent(lifecycle)
            revoked = await trust.revoke_repository(
                repository_id, expected_generation=old_generation, actor_id="test", reason="stale worker race"
            )
            active = await trust.reactivate_repository(
                repository_id, expected_generation=revoked.trust_generation, actor_id="test", reason="stale worker race"
            )
            fresh_context = await trust.revalidate_revision(
                revision_id,
                actor_id="test",
                reason="new generation validation",
                blob_store=test_blob_store,
            )
        assert active.trust_generation == old_generation + 2
        assert fresh_context.repository_trust_generation == old_generation + 2
        assert fresh_context.revision_validation_id != old_validation_id
        release_worker.set()
        rejected = await worker_task
        assert rejected["status"] == "manual_review"
        assert rejected["all_passed"] is False

        async with factory() as verify:
            row = await verify.get(RegisteredRevision, revision_id)
            repo = await verify.get(Repository, repository_id)
            stale_candidate = await verify.get(PatchCandidate, candidate_id)
            assert repo.trust_generation == old_generation + 2
            assert row.active_validation_id == fresh_context.revision_validation_id
            assert row.validation_epoch == fresh_context.revision_validation_epoch
            assert stale_candidate.status == "stale"
            assert (
                await verify.scalar(select(ValidationResult).where(ValidationResult.candidate_id == candidate_id))
                is None
            )
            audit = await verify.scalar(
                select(IncidentEvent).where(
                    IncidentEvent.incident_id == incident_id,
                    IncidentEvent.event_type == "testing_rejected_revoked",
                )
            )
            assert audit is not None
            assert audit.run_id == candidate.run_id
    finally:
        registry.register(original_testing)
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
