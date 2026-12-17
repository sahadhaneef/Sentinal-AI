from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.registry import AgentType, get_registry
from app.core.errors import ConflictError
from app.db.models import (
    AgentExecution,
    Application,
    Artifact,
    Diagnosis,
    DiagnosisInvocation,
    DiagnosisProvenance,
    DiagnosisReviewDecision,
    Incident,
    IncidentEvent,
    IncidentRun,
    RegisteredRevision,
    SourceManifestEntry,
    WorkflowJob,
)
from app.diagnosis.contracts import (
    ArtifactMetadataRequest,
    EvidenceCitationDTO,
    ManifestReadRequest,
    RegisteredRevisionRequest,
    ScopedSourceFileReadRequest,
    parse_source_manifest,
)
from app.diagnosis.repository import ManagerDiagnosisStore
from app.diagnosis.worker import (
    DiagnosisFailureKind,
    DiagnosisReadersBundle,
    RegisteredDiagnosisAgent,
    TrustedDiagnosisContext,
    TrustedDiagnosisOutcome,
)
from app.services.blob_store import ContentAddressedBlobStore
from app.services.diagnosis_supervisor import DiagnosisSupervisor
from app.services.manager import ManagerAgent
from app.trust.contracts import TrustContextDTO

pytestmark = pytest.mark.asyncio


class _Worker:
    worker_kind = "test_trusted_worker"

    def __init__(self, *, failures: int = 0, supervisor: DiagnosisSupervisor | None = None):
        self.failures = failures
        self.calls = 0
        self.supervisor = supervisor
        self.session_to_check = None

    async def diagnose(
        self,
        admission,
        readers: DiagnosisReadersBundle,
        context: TrustedDiagnosisContext,
        *,
        request_timeout_seconds: float | None = None,
    ) -> TrustedDiagnosisOutcome:
        self.calls += 1
        if self.session_to_check is not None:
            assert not self.session_to_check.in_transaction()
            assert self.session_to_check.sync_session.get_transaction() is None
        if self.supervisor is not None:
            await self.supervisor.cancel_run_invocations(admission.run_id, "test stale fence")
        if self.calls <= self.failures:
            return TrustedDiagnosisOutcome(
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
                failure_kind=DiagnosisFailureKind.NETWORK,
                error_code="TEMPORARY_NETWORK",
                error_message="temporary failure",
            )

        readers.revisions.resolve_registered_revision(
            RegisteredRevisionRequest(
                application_id=admission.application_id,
                repository_id=admission.repository_id,
                revision_id=admission.revision_id,
            )
        )
        manifest_request = ManifestReadRequest(
            application_id=admission.application_id,
            repository_id=admission.repository_id,
            revision_id=admission.revision_id,
            repository_revision=admission.repository_revision,
            snapshot_id=admission.snapshot_id,
        )
        manifest_response = readers.manifests.read_registered_manifest(manifest_request)
        manifest = parse_source_manifest(manifest_response.content_bytes)
        entry = manifest.files[0]
        source = readers.sources.read_scoped_source_file(
            ScopedSourceFileReadRequest(
                application_id=admission.application_id,
                incident_id=admission.incident_id,
                run_id=admission.run_id,
                execution_id=admission.execution_id,
                repository_id=admission.repository_id,
                revision_id=admission.revision_id,
                snapshot_id=admission.snapshot_id,
                path=entry.path,
                artifact_id=entry.artifact_id,
                expected_sha256=entry.sha256,
                expected_size_bytes=entry.size_bytes,
                max_bytes=max(1, entry.size_bytes),
            )
        )
        excerpt = source.content_bytes.decode("utf-8").splitlines()[0]
        return TrustedDiagnosisOutcome(
            status="completed",
            outcome="diagnosed",
            incident_id=context.incident_id,
            run_id=context.run_id,
            application_id=context.application_id,
            repository_revision=context.repository_revision,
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
            hypothesis="The test worker found the registered function.",
            confidence_label="high",
            uncertainty="Test fixture.",
            suggested_direction="Review the function.",
            evidence=[
                EvidenceCitationDTO(
                    repository_revision=admission.repository_revision,
                    file_path=entry.path,
                    artifact_id=entry.artifact_id,
                    start_line=1,
                    end_line=1,
                    excerpt=excerpt,
                )
            ],
        )


async def _registered_incident(
    session: AsyncSession,
    tmp_path: Path,
    *,
    application_id: str | None = None,
    start_run: bool = True,
) -> tuple[Incident, str, ManagerDiagnosisStore, ContentAddressedBlobStore]:
    if application_id is None:
        application_id = f"app_{uuid.uuid4().hex[:10]}"
        session.add(
            Application(
                id=application_id,
                name="Phase 6 test",
                description="",
                workspace_key="test",
                repository_revision="a" * 40,
            )
        )
        await session.commit()
    else:
        app = await session.get(Application, application_id)
        if app is None:
            session.add(
                Application(
                    id=application_id,
                    name="Phase 6 test",
                    description="",
                    workspace_key="test",
                    repository_revision="a" * 40,
                )
            )
        else:
            app.repository_revision = "a" * 40
        await session.commit()
    blob_store = ContentAddressedBlobStore(tmp_path / "blobs")
    store = ManagerDiagnosisStore(session, blob_store)
    manager = ManagerAgent(session)
    repository = await manager.register_repository(application_id=application_id, slug="test-repo")
    revision = await manager.register_immutable_revision(
        application_id=application_id,
        repository_id=repository.id,
        repository_revision="a" * 40,
        files={"src/example.py": b"def example():\n    return 1\n"},
        blob_store=store.blob_store,
    )
    incident, _ = await manager.create_or_deduplicate_incident(
        application_id=application_id,
        source_event_id=f"evt_{uuid.uuid4().hex[:8]}",
        fingerprint=f"fp_{uuid.uuid4().hex[:12]}",
        severity="medium",
        error_type="TestError",
        message="Phase 6 test incident",
        source_log="",
        repository_revision=revision.repository_revision,
        repository_id=repository.id,
        revision_id=revision.revision_id,
        snapshot_id=revision.snapshot_id,
    )
    if start_run:
        await manager.start_run(incident.id, "test")
    return incident, revision.revision_id, store, blob_store


async def test_admission_is_durable_idempotent_and_blocks_duplicate_current_invocation(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    supervisor = DiagnosisSupervisor(db_session, blob_store)
    first = await supervisor.admit_invocation(
        incident_id=incident.id,
        worker_kind="test_trusted_worker",
        idempotency_key="phase6-same-key",
    )
    replay = await supervisor.admit_invocation(
        incident_id=incident.id,
        worker_kind="test_trusted_worker",
        idempotency_key="phase6-same-key",
    )
    assert replay.invocation_id == first.invocation_id
    assert (
        await db_session.scalar(
            select(DiagnosisInvocation).where(DiagnosisInvocation.invocation_id == first.invocation_id)
        )
        is not None
    )
    with pytest.raises(ConflictError):
        await supervisor.admit_invocation(
            incident_id=incident.id,
            worker_kind="test_trusted_worker",
            idempotency_key="phase6-different-key",
        )


async def test_successful_worker_result_is_atomically_accepted_with_provenance(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    worker = _Worker()
    worker.session_to_check = db_session
    result = await DiagnosisSupervisor(db_session, blob_store).execute_diagnosis(
        incident_id=incident.id,
        worker=worker,
    )
    assert result["status"] == "awaiting_diagnosis_review"
    diagnosis = await db_session.scalar(select(Diagnosis).where(Diagnosis.id == result["diagnosis_id"]))
    assert diagnosis is not None and diagnosis.result_sha256 == result["diagnosis_sha256"]
    assert diagnosis.review_status == "pending_review"
    provenance = await db_session.scalar(
        select(DiagnosisProvenance).where(DiagnosisProvenance.diagnosis_id == diagnosis.id)
    )
    invocation = await db_session.scalar(
        select(DiagnosisInvocation).where(DiagnosisInvocation.invocation_id == result["invocation_id"])
    )
    execution = await db_session.scalar(select(AgentExecution).where(AgentExecution.id == invocation.execution_id))
    assert provenance is not None and provenance.manifest_sha256
    assert invocation.status == "accepted" and invocation.accepted_diagnosis_id == diagnosis.id
    assert execution.status == "completed"

    manager = ManagerAgent(db_session)
    review_args = {
        "incident_id": incident.id,
        "diagnosis_id": diagnosis.id,
        "run_id": diagnosis.run_id,
        "repository_revision": diagnosis.repository_revision,
        "decision": "approve",
        "actor_id": "test_reviewer",
        "actor_role": "reviewer",
    }
    with pytest.raises(ConflictError, match="digest"):
        await manager.review_diagnosis(diagnosis_sha256="0" * 64, **review_args)
    await manager.review_diagnosis(diagnosis_sha256=diagnosis.result_sha256, **review_args)
    with pytest.raises(ConflictError, match="final human decision"):
        await manager.review_diagnosis(diagnosis_sha256=diagnosis.result_sha256, **review_args)


async def test_revision_revoked_after_acceptance_blocks_diagnosis_review(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    incident, revision_id, _, blob_store = await _registered_incident(db_session, tmp_path)
    result = await DiagnosisSupervisor(db_session, blob_store).execute_diagnosis(
        incident_id=incident.id,
        worker=_Worker(),
    )
    diagnosis = await db_session.get(Diagnosis, result["diagnosis_id"])
    factory = async_sessionmaker(bind=db_session.bind, expire_on_commit=False)
    async with factory() as revocation_session:
        revision = await revocation_session.get(RegisteredRevision, revision_id)
        revision.status = "revoked"
        await revocation_session.commit()

    manager = ManagerAgent(db_session)
    with pytest.raises(ConflictError, match="revoked before Diagnosis review"):
        await manager.review_diagnosis(
            incident_id=incident.id,
            diagnosis_id=diagnosis.id,
            run_id=diagnosis.run_id,
            repository_revision=diagnosis.repository_revision,
            diagnosis_sha256=diagnosis.result_sha256,
            decision="approve",
            actor_id="test_reviewer",
            actor_role="reviewer",
        )

    await db_session.refresh(incident)
    await db_session.refresh(diagnosis)
    assert incident.status == "awaiting_diagnosis_review"
    assert diagnosis.review_status == "pending_review"
    assert (
        await db_session.scalar(
            select(DiagnosisReviewDecision).where(DiagnosisReviewDecision.diagnosis_id == diagnosis.id)
        )
        is None
    )


async def test_registry_worker_is_used_by_manager_supervised_stage(
    db_session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    monkeypatch.setattr("app.services.diagnosis_supervisor.ContentAddressedBlobStore", lambda: blob_store)
    registry = get_registry()
    original = registry.get(AgentType.DIAGNOSIS)
    try:
        registry.register_diagnosis_worker(_Worker())
        result = await ManagerAgent(db_session).run_diagnosis_stage(incident.id)
        assert result["status"] == "awaiting_diagnosis_review"
        assert result["invocation_id"]
        assert await db_session.scalar(select(Diagnosis).where(Diagnosis.incident_id == incident.id)) is not None
    finally:
        registry.register(original)


async def test_transient_failure_retries_once_with_new_fenced_invocation(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    worker = _Worker(failures=1)
    result = await DiagnosisSupervisor(db_session, blob_store).execute_diagnosis(
        incident_id=incident.id,
        worker=worker,
    )
    invocations = (
        await db_session.scalars(
            select(DiagnosisInvocation).where(DiagnosisInvocation.run_id == incident.active_run_id)
        )
    ).all()
    assert result["status"] == "awaiting_diagnosis_review"
    assert worker.calls == 2
    assert {item.attempt_number for item in invocations} == {1, 2}
    assert {item.status for item in invocations} == {"failed", "accepted"}


async def test_retry_keeps_original_stage_deadline(
    db_session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    monkeypatch.setattr(
        "app.services.diagnosis_supervisor.get_settings",
        lambda: type("Settings", (), {"diagnosis_stage_timeout_seconds": 5, "diagnosis_llm_timeout_seconds": 30.0})(),
    )
    worker = _Worker(failures=1)
    deadlines = []
    original = worker.diagnose

    async def record_deadline(admission, readers, context, *, request_timeout_seconds=None):
        deadlines.append(admission.deadline_at)
        return await original(admission, readers, context, request_timeout_seconds=request_timeout_seconds)

    worker.diagnose = record_deadline
    result = await DiagnosisSupervisor(db_session, blob_store).execute_diagnosis(
        incident_id=incident.id,
        worker=worker,
    )
    assert result["status"] == "awaiting_diagnosis_review"
    assert len(deadlines) == 2
    assert deadlines[0] == deadlines[1]


async def test_supervisor_propagates_configured_request_timeout_through_registered_agent(
    db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    monkeypatch.setattr(
        "app.services.diagnosis_supervisor.get_settings",
        lambda: type("Settings", (), {"diagnosis_stage_timeout_seconds": 120, "diagnosis_llm_timeout_seconds": 17.5})(),
    )
    worker = _Worker()
    received: list[float | None] = []
    original = worker.diagnose

    async def captures(admission, readers, context, *, request_timeout_seconds=None):
        received.append(request_timeout_seconds)
        return await original(admission, readers, context)

    worker.diagnose = captures
    registered = RegisteredDiagnosisAgent(worker)
    result = await DiagnosisSupervisor(db_session, blob_store).execute_diagnosis(
        incident_id=incident.id, worker=registered
    )
    assert result["status"] == "awaiting_diagnosis_review"
    assert received == [17.5]


async def test_provider_timeout_is_retry_eligible_while_stage_budget_remains(
    db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    monkeypatch.setattr(
        "app.services.diagnosis_supervisor.get_settings",
        lambda: type("Settings", (), {"diagnosis_stage_timeout_seconds": 5, "diagnosis_llm_timeout_seconds": 0.01})(),
    )

    class ProviderTimeoutWorker(_Worker):
        async def diagnose(self, admission, readers, context, *, request_timeout_seconds=None):
            if self.calls == 0:
                self.calls += 1
                raise TimeoutError("provider socket timeout")
            return await super().diagnose(admission, readers, context, request_timeout_seconds=request_timeout_seconds)

    worker = ProviderTimeoutWorker()
    result = await DiagnosisSupervisor(db_session, blob_store).execute_diagnosis(incident_id=incident.id, worker=worker)
    assert result["status"] == "awaiting_diagnosis_review"
    assert worker.calls == 2
    invocations = (
        await db_session.scalars(
            select(DiagnosisInvocation).where(DiagnosisInvocation.run_id == incident.active_run_id)
        )
    ).all()
    assert {item.status for item in invocations} == {"failed", "accepted"}
    assert {item.attempt_number for item in invocations} == {1, 2}


async def test_revision_revoked_during_worker_execution_cannot_be_accepted(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    incident, revision_id, _, blob_store = await _registered_incident(db_session, tmp_path)
    incident_id = incident.id
    run_id = incident.active_run_id

    class RevokingWorker(_Worker):
        async def diagnose(self, admission, readers, context, *, request_timeout_seconds=None):
            result = await super().diagnose(
                admission, readers, context, request_timeout_seconds=request_timeout_seconds
            )
            factory = async_sessionmaker(bind=db_session.bind, expire_on_commit=False)
            async with factory() as revocation_session:
                revision = await revocation_session.get(RegisteredRevision, revision_id)
                revision.status = "revoked"
                await revocation_session.commit()
            return result

    result = await DiagnosisSupervisor(db_session, blob_store).execute_diagnosis(
        incident_id=incident_id, worker=RevokingWorker()
    )
    assert result["status"] != "awaiting_diagnosis_review"
    assert await db_session.scalar(select(Diagnosis).where(Diagnosis.incident_id == incident_id)) is None
    invocation = await db_session.scalar(select(DiagnosisInvocation).where(DiagnosisInvocation.run_id == run_id))
    run = await db_session.get(IncidentRun, run_id)
    assert invocation.status == "failed"
    assert invocation.failure_kind == DiagnosisFailureKind.REVISION.value
    assert run.state == "diagnosing"


async def test_worker_currentness_requires_matching_unexpired_lease_generation(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    incident_id = incident.id
    supervisor = DiagnosisSupervisor(db_session, blob_store)
    admission = await supervisor.admit_invocation(incident_id=incident_id, worker_kind="test_trusted_worker")
    job = WorkflowJob(
        id="job_fenced_test",
        incident_id=incident_id,
        run_id=admission.run_id,
        status="claimed",
        worker_id="worker-a",
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=1),
        lease_generation=4,
    )
    db_session.add(job)
    await db_session.commit()

    assert not await supervisor.is_invocation_current(admission, lease_owner="worker-a", job_id=job.id)
    assert not await supervisor.is_invocation_current(
        admission, lease_owner="worker-a", job_id=job.id, lease_generation=3
    )
    assert await supervisor.is_invocation_current(admission, lease_owner="worker-a", job_id=job.id, lease_generation=4)
    job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()
    assert not await supervisor.is_invocation_current(
        admission, lease_owner="worker-a", job_id=job.id, lease_generation=4
    )


@pytest.mark.parametrize("lease_race", ["expired", "reclaimed", "missing_generation"])
async def test_diagnosis_acceptance_fence_rejects_late_result_with_audit(
    db_session: AsyncSession,
    tmp_path: Path,
    lease_race: str,
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    incident_id = incident.id
    run_id = incident.active_run_id
    job = WorkflowJob(
        id=f"diagnosis_acceptance_{lease_race}",
        incident_id=incident_id,
        run_id=run_id,
        status="running",
        worker_id="diagnosis-worker-a",
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=1),
        lease_generation=3,
    )
    db_session.add(job)
    await db_session.commit()

    supervisor = DiagnosisSupervisor(db_session, blob_store)
    accept = supervisor.accept_diagnosis_atomically
    factory = async_sessionmaker(bind=db_session.bind, expire_on_commit=False)

    async def fenced_accept(**kwargs):
        if lease_race in {"expired", "reclaimed"}:
            async with factory() as leaser:
                values = (
                    {"lease_expires_at": datetime.now(UTC) - timedelta(seconds=1)}
                    if lease_race == "expired"
                    else {
                        "worker_id": "diagnosis-worker-b",
                        "lease_generation": 4,
                        "lease_expires_at": datetime.now(UTC) + timedelta(minutes=1),
                    }
                )
                await leaser.execute(update(WorkflowJob).where(WorkflowJob.id == job.id).values(**values))
                await leaser.commit()
        if lease_race == "missing_generation":
            kwargs["lease_generation"] = None
        return await accept(**kwargs)

    supervisor.accept_diagnosis_atomically = fenced_accept
    result = await supervisor.execute_diagnosis(
        incident_id=incident_id,
        worker=_Worker(),
        lease_owner="diagnosis-worker-a",
        job_id=job.id,
        lease_generation=3,
    )

    assert result["status"] == "rejected"
    assert await db_session.scalar(select(Diagnosis).where(Diagnosis.incident_id == incident_id)) is None
    invocation = await db_session.scalar(select(DiagnosisInvocation).where(DiagnosisInvocation.run_id == run_id))
    run = await db_session.get(IncidentRun, run_id)
    refreshed_incident = await db_session.get(Incident, incident_id)
    event = await db_session.scalar(
        select(IncidentEvent).where(
            IncidentEvent.incident_id == incident_id,
            IncidentEvent.event_type == "diagnosis_result_rejected",
        )
    )
    assert invocation.status == "failed"
    assert run.state == "diagnosing"
    assert refreshed_incident.status == "diagnosing"
    assert event is not None and "lease_generation" in event.payload_json


async def test_diagnosis_result_with_mismatched_trust_generation_is_not_accepted(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    incident_id = incident.id
    run_id = incident.active_run_id

    class StaleTrustGenerationWorker(_Worker):
        async def diagnose(self, admission, readers, context, *, request_timeout_seconds=None):
            outcome = await super().diagnose(
                admission, readers, context, request_timeout_seconds=request_timeout_seconds
            )
            assert outcome.trust_context.repository_trust_generation == admission.repository_trust_generation
            return outcome.model_copy(
                update={
                    "trust_context": outcome.trust_context.model_copy(
                        update={
                            "repository_trust_generation": admission.repository_trust_generation + 1,
                        }
                    )
                }
            )

    result = await DiagnosisSupervisor(db_session, blob_store).execute_diagnosis(
        incident_id=incident_id,
        worker=StaleTrustGenerationWorker(),
    )

    assert result["status"] == "rejected"
    assert await db_session.scalar(select(Diagnosis).where(Diagnosis.incident_id == incident_id)) is None
    assert await db_session.scalar(select(DiagnosisProvenance).where(DiagnosisProvenance.run_id == run_id)) is None
    invocation = await db_session.scalar(select(DiagnosisInvocation).where(DiagnosisInvocation.run_id == run_id))
    assert invocation is not None and invocation.status == "failed"
    assert invocation.accepted_diagnosis_id is None


async def test_diagnosis_result_with_mismatched_validation_id_is_not_accepted(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    incident_id = incident.id
    run_id = incident.active_run_id

    class IncorrectValidationIdWorker(_Worker):
        async def diagnose(self, admission, readers, context, *, request_timeout_seconds=None):
            outcome = await super().diagnose(
                admission, readers, context, request_timeout_seconds=request_timeout_seconds
            )
            assert outcome.trust_context.revision_validation_id == admission.revision_validation_id
            return outcome.model_copy(
                update={
                    "trust_context": outcome.trust_context.model_copy(
                        update={"revision_validation_id": "incorrect_validation_id"}
                    )
                }
            )

    result = await DiagnosisSupervisor(db_session, blob_store).execute_diagnosis(
        incident_id=incident_id,
        worker=IncorrectValidationIdWorker(),
    )

    assert result["status"] == "rejected"
    assert await db_session.scalar(select(Diagnosis).where(Diagnosis.incident_id == incident_id)) is None
    assert await db_session.scalar(select(DiagnosisProvenance).where(DiagnosisProvenance.run_id == run_id)) is None
    invocation = await db_session.scalar(select(DiagnosisInvocation).where(DiagnosisInvocation.run_id == run_id))
    assert invocation is not None and invocation.status == "failed"
    assert invocation.accepted_diagnosis_id is None


async def test_diagnosis_result_with_mismatched_validation_epoch_is_not_accepted(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    incident_id = incident.id
    run_id = incident.active_run_id

    class IncorrectValidationEpochWorker(_Worker):
        async def diagnose(self, admission, readers, context, *, request_timeout_seconds=None):
            outcome = await super().diagnose(
                admission, readers, context, request_timeout_seconds=request_timeout_seconds
            )
            assert outcome.trust_context.revision_validation_epoch == admission.revision_validation_epoch
            return outcome.model_copy(
                update={
                    "trust_context": outcome.trust_context.model_copy(
                        update={"revision_validation_epoch": admission.revision_validation_epoch + 1}
                    )
                }
            )

    result = await DiagnosisSupervisor(db_session, blob_store).execute_diagnosis(
        incident_id=incident_id,
        worker=IncorrectValidationEpochWorker(),
    )

    assert result["status"] == "rejected"
    assert await db_session.scalar(select(Diagnosis).where(Diagnosis.incident_id == incident_id)) is None
    assert await db_session.scalar(select(DiagnosisProvenance).where(DiagnosisProvenance.run_id == run_id)) is None
    invocation = await db_session.scalar(select(DiagnosisInvocation).where(DiagnosisInvocation.run_id == run_id))
    assert invocation is not None and invocation.status == "failed"
    assert invocation.accepted_diagnosis_id is None


async def test_diagnosis_result_with_mismatched_snapshot_id_is_not_accepted(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    incident_id = incident.id
    run_id = incident.active_run_id

    class IncorrectSnapshotIdWorker(_Worker):
        async def diagnose(self, admission, readers, context, *, request_timeout_seconds=None):
            outcome = await super().diagnose(
                admission, readers, context, request_timeout_seconds=request_timeout_seconds
            )
            assert outcome.trust_context.snapshot_id == admission.snapshot_id
            return outcome.model_copy(
                update={
                    "trust_context": outcome.trust_context.model_copy(update={"snapshot_id": "incorrect_snapshot_id"})
                }
            )

    result = await DiagnosisSupervisor(db_session, blob_store).execute_diagnosis(
        incident_id=incident_id,
        worker=IncorrectSnapshotIdWorker(),
    )

    assert result["status"] == "rejected"
    assert await db_session.scalar(select(Diagnosis).where(Diagnosis.incident_id == incident_id)) is None
    assert await db_session.scalar(select(DiagnosisProvenance).where(DiagnosisProvenance.run_id == run_id)) is None
    invocation = await db_session.scalar(select(DiagnosisInvocation).where(DiagnosisInvocation.run_id == run_id))
    assert invocation is not None and invocation.status == "failed"
    assert invocation.accepted_diagnosis_id is None


async def test_diagnosis_result_with_mismatched_invocation_id_is_not_accepted(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    incident_id = incident.id
    run_id = incident.active_run_id

    class IncorrectInvocationIdWorker(_Worker):
        async def diagnose(self, admission, readers, context, *, request_timeout_seconds=None):
            outcome = await super().diagnose(
                admission, readers, context, request_timeout_seconds=request_timeout_seconds
            )
            assert outcome.invocation_id == admission.invocation_id
            return outcome.model_copy(update={"invocation_id": "incorrect_invocation_id"})

    result = await DiagnosisSupervisor(db_session, blob_store).execute_diagnosis(
        incident_id=incident_id,
        worker=IncorrectInvocationIdWorker(),
    )

    assert result["status"] == "rejected"
    assert await db_session.scalar(select(Diagnosis).where(Diagnosis.incident_id == incident_id)) is None
    assert await db_session.scalar(select(DiagnosisProvenance).where(DiagnosisProvenance.run_id == run_id)) is None
    invocation = await db_session.scalar(select(DiagnosisInvocation).where(DiagnosisInvocation.run_id == run_id))
    assert invocation is not None and invocation.status == "failed"
    assert invocation.accepted_diagnosis_id is None


async def test_diagnosis_result_with_mismatched_workflow_run_id_is_not_accepted(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    incident_id = incident.id
    run_id = incident.active_run_id

    class IncorrectWorkflowRunIdWorker(_Worker):
        async def diagnose(self, admission, readers, context, *, request_timeout_seconds=None):
            outcome = await super().diagnose(
                admission, readers, context, request_timeout_seconds=request_timeout_seconds
            )
            # TrustedDiagnosisOutcome calls this workflow run identifier `run_id`.
            assert outcome.run_id == admission.run_id
            return outcome.model_copy(update={"run_id": "incorrect_workflow_run_id"})

    result = await DiagnosisSupervisor(db_session, blob_store).execute_diagnosis(
        incident_id=incident_id,
        worker=IncorrectWorkflowRunIdWorker(),
    )

    assert result["status"] == "rejected"
    assert await db_session.scalar(select(Diagnosis).where(Diagnosis.incident_id == incident_id)) is None
    assert await db_session.scalar(select(DiagnosisProvenance).where(DiagnosisProvenance.run_id == run_id)) is None
    invocation = await db_session.scalar(select(DiagnosisInvocation).where(DiagnosisInvocation.run_id == run_id))
    assert invocation is not None and invocation.status == "failed"
    assert invocation.accepted_diagnosis_id is None


async def test_deadline_expiry_during_reader_preparation_is_timed_out(
    db_session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    monkeypatch.setattr(
        "app.services.diagnosis_supervisor.get_settings",
        lambda: type("Settings", (), {"diagnosis_stage_timeout_seconds": 1.0, "diagnosis_llm_timeout_seconds": 30.0})(),
    )
    supervisor = DiagnosisSupervisor(db_session, blob_store)
    preparation_cancelled = asyncio.Event()

    async def slow_prepare(admission):
        try:
            await asyncio.sleep(2.0)
        except asyncio.CancelledError:
            preparation_cancelled.set()
            raise

    monkeypatch.setattr(supervisor.store, "build_detached_readers", slow_prepare)
    result = await supervisor.execute_diagnosis(incident_id=incident.id, worker=_Worker())
    assert result["status"] == "timed_out"
    assert preparation_cancelled.is_set()
    invocation = await db_session.scalar(
        select(DiagnosisInvocation).where(DiagnosisInvocation.run_id == incident.active_run_id)
    )
    assert invocation.status == "timed_out"


async def test_cancellation_during_reader_preparation_is_persisted(
    db_session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    monkeypatch.setattr(
        "app.services.diagnosis_supervisor.get_settings",
        lambda: type("Settings", (), {"diagnosis_stage_timeout_seconds": 5, "diagnosis_llm_timeout_seconds": 30.0})(),
    )
    supervisor = DiagnosisSupervisor(db_session, blob_store)
    preparation_started = asyncio.Event()
    preparation_cancelled = asyncio.Event()

    async def blocked_prepare(admission):
        preparation_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            preparation_cancelled.set()
            raise

    monkeypatch.setattr(supervisor.store, "build_detached_readers", blocked_prepare)
    task = asyncio.create_task(supervisor.execute_diagnosis(incident_id=incident.id, worker=_Worker()))
    await preparation_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    invocation = await db_session.scalar(
        select(DiagnosisInvocation).where(DiagnosisInvocation.run_id == incident.active_run_id)
    )
    assert preparation_cancelled.is_set()
    assert invocation.status == "cancelled" and invocation.cancel_requested


async def test_cancelled_worker_cannot_commit_a_stale_result(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    supervisor = DiagnosisSupervisor(db_session, blob_store)
    result = await supervisor.execute_diagnosis(
        incident_id=incident.id,
        worker=_Worker(supervisor=supervisor),
    )
    assert result["status"] == "cancelled"
    assert await db_session.scalar(select(Diagnosis).where(Diagnosis.incident_id == incident.id)) is None
    invocation = await db_session.scalar(
        select(DiagnosisInvocation).where(DiagnosisInvocation.run_id == incident.active_run_id)
    )
    assert invocation.status == "cancelled" and invocation.cancel_requested


async def test_manager_cancellation_marks_durable_invocation_cancelled(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    supervisor = DiagnosisSupervisor(db_session, blob_store)
    admission = await supervisor.admit_invocation(incident_id=incident.id, worker_kind="test_trusted_worker")
    result = await ManagerAgent(db_session).cancel_run(incident.id, actor_id="test")
    invocation = await db_session.scalar(
        select(DiagnosisInvocation).where(DiagnosisInvocation.invocation_id == admission.invocation_id)
    )
    assert result["status"] == "cancelled"
    assert invocation.status == "cancelled" and invocation.cancel_requested


async def test_manifest_scope_and_blob_integrity_fail_closed(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    incident, revision_id, store, blob_store = await _registered_incident(db_session, tmp_path)
    revision = await db_session.get(RegisteredRevision, revision_id)
    with pytest.raises(ValueError, match="scope"):
        await store.read_registered_manifest(
            ManifestReadRequest(
                application_id=incident.application_id,
                repository_id=revision.repository_id,
                revision_id=revision.id,
                repository_revision=revision.repository_revision,
                snapshot_id="wrong-snapshot",
            )
        )
    manifest_artifact = await db_session.get(Artifact, revision.manifest_artifact_id)
    blob_path = blob_store.root / manifest_artifact.blob_key
    blob_path.write_bytes(b"x" * manifest_artifact.size_bytes)
    with pytest.raises(ValueError, match="SHA-256"):
        await store.read_registered_manifest(
            ManifestReadRequest(
                application_id=incident.application_id,
                repository_id=revision.repository_id,
                revision_id=revision.id,
                repository_revision=revision.repository_revision,
                snapshot_id=revision.snapshot_id,
            )
        )


async def test_missing_registered_source_blob_fails_reader_closed(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    incident, _, store, blob_store = await _registered_incident(db_session, tmp_path)
    supervisor = DiagnosisSupervisor(db_session, blob_store)
    admission = await supervisor.admit_invocation(incident_id=incident.id, worker_kind="test_trusted_worker")
    entry = await db_session.scalar(
        select(SourceManifestEntry).where(SourceManifestEntry.snapshot_id == admission.snapshot_id)
    )
    artifact = await db_session.get(Artifact, entry.artifact_id)
    (blob_store.root / artifact.blob_key).unlink()
    with pytest.raises(ValueError, match="missing"):
        await store.build_detached_readers(admission)


async def test_authoritative_artifact_metadata_rejects_persisted_hash_conflict(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    incident, revision_id, store, blob_store = await _registered_incident(db_session, tmp_path)
    revision = await db_session.get(RegisteredRevision, revision_id)
    run = await db_session.scalar(select(IncidentRun).where(IncidentRun.id == incident.active_run_id))
    artifact = await store.register_scoped_incident_artifact(
        application_id=incident.application_id,
        incident_id=incident.id,
        repository_id=revision.repository_id,
        revision_id=revision.id,
        snapshot_id=revision.snapshot_id,
        content_bytes=b"incident trace bytes",
        run_id=run.id,
        kind="incident_log",
    )
    supervisor = DiagnosisSupervisor(db_session, blob_store)
    admission = await supervisor.admit_invocation(incident_id=incident.id, worker_kind="test_trusted_worker")
    request = ArtifactMetadataRequest(
        application_id=admission.application_id,
        incident_id=admission.incident_id,
        run_id=admission.run_id,
        execution_id=admission.execution_id,
        repository_id=admission.repository_id,
        revision_id=admission.revision_id,
        snapshot_id=admission.snapshot_id,
        artifact_id=artifact.id,
        max_bytes=1024,
    )
    metadata = await store.get_authoritative_artifact_metadata(request)
    assert metadata.sha256 == artifact.sha256
    artifact.sha256 = "0" * 64
    await db_session.commit()
    with pytest.raises(ValueError, match="metadata"):
        await store.get_authoritative_artifact_metadata(request)


async def test_admission_rejects_expired_deadline_and_requires_registered_revision(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    incident, _, _, blob_store = await _registered_incident(db_session, tmp_path)
    supervisor = DiagnosisSupervisor(db_session, blob_store)
    with pytest.raises(ConflictError, match="expired"):
        await supervisor.admit_invocation(
            incident_id=incident.id,
            worker_kind="test_trusted_worker",
            deadline_at=datetime.now(UTC) - timedelta(seconds=1),
        )

    incident.revision_id = "missing_revision"
    await db_session.commit()
    with pytest.raises(ConflictError, match="registration"):
        await supervisor.admit_invocation(incident_id=incident.id, worker_kind="test_trusted_worker")
