"""Trusted Diagnosis invocation supervisor: admission, fencing, retries, and atomic acceptance."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import get_settings
from ..core.errors import ConflictError, NotFoundError, ValidationError
from ..core.logging import get_logger
from ..db.models import (
    AgentExecution,
    Diagnosis,
    DiagnosisInvocation,
    DiagnosisProvenance,
    Incident,
    IncidentEvent,
    IncidentRun,
    RegisteredRevision,
    Repository,
    WorkflowJob,
)
from ..diagnosis.contracts import (
    InvocationAdmissionDTO,
    ManifestReadRequest,
    RegisteredRevisionRequest,
    ScopedSourceFileReadRequest,
    verify_evidence_citation,
    verify_manifest_response,
)
from ..diagnosis.repository import (
    ManagerDiagnosisStore,
    compute_diagnosis_result_sha256,
)
from ..diagnosis.worker import (
    DiagnosisFailureKind,
    DiagnosisReadersBundle,
    TrustedDiagnosisContext,
    TrustedDiagnosisOutcome,
    TrustedDiagnosisWorker,
)
from ..services.blob_store import ContentAddressedBlobStore
from ..trust.contracts import TrustContextDTO

logger = get_logger(__name__)

_MOVING_REVISIONS = {"head", "main", "master", "develop", "latest"}
_ACTIVE_INVOCATION_STATUSES = ("admitted", "running")


def _ensure_aware_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


class DiagnosisSupervisor:
    """Coordinates Manager-owned Diagnosis admission, retries, fencing, and atomic acceptance."""

    def __init__(
        self,
        session: AsyncSession,
        blob_store: ContentAddressedBlobStore | None = None,
    ) -> None:
        self.session = session
        self.blob_store = blob_store or ContentAddressedBlobStore()
        self.store = ManagerDiagnosisStore(session, self.blob_store)

    async def resolve_incident_registration(self, incident: Incident) -> RegisteredRevision:
        """Resolve the single active immutable RegisteredRevision bound to an incident."""
        rev_str = (incident.repository_revision or "").strip()
        if not rev_str or rev_str != incident.repository_revision or rev_str.casefold() in _MOVING_REVISIONS:
            raise ValidationError("Incident repository_revision must be an immutable registered revision.")

        if incident.revision_id and incident.repository_id:
            reg = await self.session.scalar(
                select(RegisteredRevision)
                .join(Repository, Repository.id == RegisteredRevision.repository_id)
                .where(
                    RegisteredRevision.id == incident.revision_id,
                    RegisteredRevision.application_id == incident.application_id,
                    RegisteredRevision.repository_id == incident.repository_id,
                    RegisteredRevision.repository_revision == rev_str,
                    RegisteredRevision.status == "active",
                    RegisteredRevision.active_validation_id.is_not(None),
                    Repository.trust_status == "active",
                    Repository.trust_generation.is_not(None),
                    RegisteredRevision.validation_trust_generation == Repository.trust_generation,
                )
            )
            if reg is None:
                raise ConflictError("Incident references missing or revoked immutable revision registration.")
            if incident.snapshot_id and reg.snapshot_id != incident.snapshot_id:
                raise ConflictError("Incident snapshot_id conflicts with registered revision snapshot.")
            return reg

        matches = (
            await self.session.scalars(
                select(RegisteredRevision)
                .join(Repository, Repository.id == RegisteredRevision.repository_id)
                .where(
                    RegisteredRevision.application_id == incident.application_id,
                    RegisteredRevision.repository_revision == rev_str,
                    RegisteredRevision.status == "active",
                    RegisteredRevision.active_validation_id.is_not(None),
                    Repository.trust_status == "active",
                    Repository.trust_generation.is_not(None),
                    RegisteredRevision.validation_trust_generation == Repository.trust_generation,
                )
            )
        ).all()
        if len(matches) != 1:
            raise ConflictError(
                f"Expected exactly 1 active registered revision for ({incident.application_id}, {rev_str}), "
                f"found {len(matches)}."
            )
        return matches[0]

    async def admit_invocation(
        self,
        *,
        incident_id: str,
        worker_kind: str,
        actor_id: str = "manager",
        idempotency_key: str | None = None,
        attempt_number: int = 1,
        deadline_at: datetime | None = None,
        lease_owner: str | None = None,
        supersede_invocation_id: str | None = None,
    ) -> InvocationAdmissionDTO:
        """Authorize, persist, and commit a trusted DiagnosisInvocation before worker launch."""
        if attempt_number not in (1, 2):
            raise ValidationError("Diagnosis allows at most attempt 1 and one transient retry attempt 2.")

        incident = await self.session.scalar(select(Incident).where(Incident.id == incident_id))
        if incident is None:
            raise NotFoundError("Incident")
        if not incident.active_run_id:
            raise ConflictError("No active run for this incident.")
        run = await self.session.scalar(select(IncidentRun).where(IncidentRun.id == incident.active_run_id))
        if run is None:
            raise NotFoundError("IncidentRun")
        if run.finished_at is not None or run.state not in {"detected", "diagnosing"}:
            raise ConflictError(f"Cannot admit Diagnosis invocation while run is in state '{run.state}'.")

        accepted = await self.session.scalar(
            select(DiagnosisInvocation).where(
                DiagnosisInvocation.run_id == run.id,
                DiagnosisInvocation.status == "accepted",
            )
        )
        if accepted is not None:
            raise ConflictError("An accepted Diagnosis invocation already exists for this run.")

        if idempotency_key:
            existing_idem = await self.session.scalar(
                select(DiagnosisInvocation).where(DiagnosisInvocation.idempotency_key == idempotency_key)
            )
            if existing_idem is not None:
                if existing_idem.run_id != run.id or existing_idem.incident_id != incident.id:
                    raise ConflictError("Diagnosis idempotency_key cannot be reused across runs or incidents.")
                if not existing_idem.is_current or existing_idem.cancel_requested:
                    raise ConflictError("Idempotent Diagnosis invocation is no longer current.")
                return self._to_admission_dto(existing_idem)

        reg = await self.resolve_incident_registration(incident)
        repo = await self.session.get(Repository, reg.repository_id)
        if (
            repo is None
            or repo.trust_status != "active"
            or repo.trust_generation is None
            or reg.active_validation_id is None
            or reg.validation_epoch is None
            or reg.validation_trust_generation != repo.trust_generation
        ):
            raise ConflictError("Repository trust context or revision validation is missing or stale.")
        trust_context = TrustContextDTO(
            application_id=reg.application_id,
            repository_id=reg.repository_id,
            repository_trust_generation=repo.trust_generation,
            revision_id=reg.id,
            repository_revision=reg.repository_revision,
            snapshot_id=reg.snapshot_id,
            revision_validation_id=reg.active_validation_id,
            revision_validation_epoch=reg.validation_epoch,
        )
        repo_guard = await self.session.execute(
            update(Repository)
            .where(
                Repository.id == repo.id,
                Repository.trust_status == "active",
                Repository.trust_generation == trust_context.repository_trust_generation,
            )
            .values(updated_at=Repository.updated_at)
        )
        revision_guard = await self.session.execute(
            update(RegisteredRevision)
            .where(
                RegisteredRevision.id == reg.id,
                RegisteredRevision.snapshot_id == reg.snapshot_id,
                RegisteredRevision.status == "active",
                RegisteredRevision.active_validation_id == trust_context.revision_validation_id,
                RegisteredRevision.validation_epoch == trust_context.revision_validation_epoch,
                RegisteredRevision.validation_trust_generation == trust_context.repository_trust_generation,
            )
            .values(status=RegisteredRevision.status)
        )
        if repo_guard.rowcount != 1 or revision_guard.rowcount != 1:
            await self.session.rollback()
            raise ConflictError("Trust context changed before Diagnosis admission.")
        now = datetime.now(UTC)
        settings = get_settings()
        stage_deadline = _ensure_aware_utc(
            deadline_at or (now + timedelta(seconds=float(settings.diagnosis_stage_timeout_seconds)))
        )
        if stage_deadline <= now:
            raise ConflictError("Diagnosis stage deadline has already expired.")

        invocation_id = f"inv_{uuid.uuid4().hex[:12]}"
        execution_id = f"exec_{uuid.uuid4().hex[:12]}"
        idem = idempotency_key or f"diag_{run.id}_a{attempt_number}_{uuid.uuid4().hex[:8]}"

        if supersede_invocation_id:
            await self.session.execute(
                update(DiagnosisInvocation)
                .where(
                    DiagnosisInvocation.invocation_id == supersede_invocation_id,
                    DiagnosisInvocation.run_id == run.id,
                    DiagnosisInvocation.is_current.is_(True),
                )
                .values(
                    is_current=False,
                    status="superseded",
                    superseded_by_invocation_id=invocation_id,
                    updated_at=now,
                )
            )

        if run.state == "detected":
            run.state = "diagnosing"
            incident.status = "diagnosing"
            incident.current_stage = "diagnosing"
            self.session.add(
                IncidentEvent(
                    incident_id=incident.id,
                    run_id=run.id,
                    event_type="diagnosing",
                    actor_type="system" if actor_id == "manager" else "human",
                    actor_id=actor_id,
                    payload_json=json.dumps({"invocation_id": invocation_id, "attempt_number": attempt_number}),
                )
            )

        inv = DiagnosisInvocation(
            invocation_id=invocation_id,
            execution_id=execution_id,
            run_id=run.id,
            incident_id=incident.id,
            application_id=reg.application_id,
            repository_id=reg.repository_id,
            revision_id=reg.id,
            repository_revision=reg.repository_revision,
            snapshot_id=reg.snapshot_id,
            repository_trust_generation=trust_context.repository_trust_generation,
            revision_validation_id=trust_context.revision_validation_id,
            revision_validation_epoch=trust_context.revision_validation_epoch,
            attempt_number=attempt_number,
            idempotency_key=idem,
            worker_kind=worker_kind,
            status="admitted",
            is_current=True,
            cancel_requested=False,
            lease_owner=lease_owner,
            deadline_at=stage_deadline,
            admitted_at=now,
            updated_at=now,
        )
        execution = AgentExecution(
            id=execution_id,
            run_id=run.id,
            agent_type="diagnosis",
            status="running",
            input_revision=reg.repository_revision,
            started_at=now,
            invocation_id=invocation_id,
        )
        self.session.add(inv)
        self.session.add(execution)
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("Concurrent active Diagnosis invocation already exists for this run.") from exc

        admission = self._to_admission_dto(inv)
        # Admission is durable before authoritative manifest/artifact loading.
        # If metadata validation fails, fence the invocation and workflow through
        # the same terminal path used for worker failures.
        try:
            await self.store.read_registered_manifest(
                ManifestReadRequest(
                    application_id=admission.application_id,
                    repository_id=admission.repository_id,
                    revision_id=admission.revision_id,
                    repository_revision=admission.repository_revision,
                    snapshot_id=admission.snapshot_id,
                )
            )
        except Exception as exc:
            await self.mark_invocation_failed(
                admission,
                status="failed",
                failure_kind=DiagnosisFailureKind.CONTEXT,
                error_code="REGISTERED_MANIFEST_INVALID",
                error_message="Registered Diagnosis manifest failed integrity validation.",
            )
            await self._transition_failure_state(
                admission,
                target_state="manual_review",
                reason="Registered Diagnosis manifest failed integrity validation.",
            )
            raise ConflictError("Registered Diagnosis manifest failed integrity validation.") from exc
        return admission

    @staticmethod
    def _to_admission_dto(inv: DiagnosisInvocation) -> InvocationAdmissionDTO:
        return InvocationAdmissionDTO(
            execution_id=inv.execution_id,
            run_id=inv.run_id,
            incident_id=inv.incident_id,
            application_id=inv.application_id,
            repository_id=inv.repository_id,
            revision_id=inv.revision_id,
            repository_revision=inv.repository_revision,
            snapshot_id=inv.snapshot_id,
            repository_trust_generation=inv.repository_trust_generation,
            revision_validation_id=inv.revision_validation_id,
            revision_validation_epoch=inv.revision_validation_epoch,
            attempt_number=inv.attempt_number,
            invocation_id=inv.invocation_id,
            idempotency_key=inv.idempotency_key,
            deadline_at=_ensure_aware_utc(inv.deadline_at),
        )

    async def is_invocation_current(
        self,
        admission: InvocationAdmissionDTO,
        *,
        lease_owner: str | None = None,
        job_id: str | None = None,
        lease_generation: int | None = None,
    ) -> bool:
        """Check authoritative DB state for active, uncancelled, unexpired, un-superseded admission."""
        now = datetime.now(UTC)
        inv = await self.session.scalar(
            select(DiagnosisInvocation).where(DiagnosisInvocation.invocation_id == admission.invocation_id)
        )
        if inv is None:
            return False
        if (
            inv.execution_id != admission.execution_id
            or inv.run_id != admission.run_id
            or inv.incident_id != admission.incident_id
            or inv.application_id != admission.application_id
            or inv.repository_id != admission.repository_id
            or inv.revision_id != admission.revision_id
            or inv.repository_revision != admission.repository_revision
            or inv.snapshot_id != admission.snapshot_id
            or inv.attempt_number != admission.attempt_number
        ):
            return False
        if not inv.is_current or inv.cancel_requested or inv.status not in _ACTIVE_INVOCATION_STATUSES:
            return False
        if now >= _ensure_aware_utc(inv.deadline_at):
            return False

        run = await self.session.scalar(select(IncidentRun).where(IncidentRun.id == admission.run_id))
        incident = await self.session.scalar(select(Incident).where(Incident.id == admission.incident_id))
        if (
            run is None
            or incident is None
            or run.finished_at is not None
            or run.state != "diagnosing"
            or incident.active_run_id != run.id
            or incident.status != "diagnosing"
        ):
            return False

        if job_id is not None:
            if lease_owner is None or lease_generation is None:
                return False
            job = await self.session.scalar(select(WorkflowJob).where(WorkflowJob.id == job_id))
            if (
                job is None
                or job.cancel_requested
                or job.status not in {"claimed", "running"}
                or job.worker_id != lease_owner
                or job.lease_expires_at is None
                or _ensure_aware_utc(job.lease_expires_at) <= now
                or job.lease_generation != lease_generation
            ):
                return False

        return True

    async def mark_running(self, admission: InvocationAdmissionDTO) -> bool:
        now = datetime.now(UTC)
        res = await self.session.execute(
            update(DiagnosisInvocation)
            .where(
                DiagnosisInvocation.invocation_id == admission.invocation_id,
                DiagnosisInvocation.execution_id == admission.execution_id,
                DiagnosisInvocation.is_current.is_(True),
                DiagnosisInvocation.cancel_requested.is_(False),
                DiagnosisInvocation.status == "admitted",
            )
            .values(status="running", updated_at=now)
        )
        await self.session.commit()
        return res.rowcount == 1

    async def cancel_run_invocations(self, run_id: str, reason: str = "Cancelled by user.") -> int:
        now = datetime.now(UTC)
        invocation_ids = list(
            (
                await self.session.scalars(
                    select(DiagnosisInvocation.invocation_id).where(
                        DiagnosisInvocation.run_id == run_id,
                        DiagnosisInvocation.status.in_(list(_ACTIVE_INVOCATION_STATUSES)),
                    )
                )
            ).all()
        )
        if not invocation_ids:
            return 0
        res = await self.session.execute(
            update(DiagnosisInvocation)
            .where(
                DiagnosisInvocation.invocation_id.in_(invocation_ids),
                DiagnosisInvocation.is_current.is_(True),
                DiagnosisInvocation.status.in_(list(_ACTIVE_INVOCATION_STATUSES)),
            )
            .values(
                status="cancelled",
                is_current=False,
                cancel_requested=True,
                cancel_reason=reason,
                updated_at=now,
            )
        )
        cancelled_ids = invocation_ids if res.rowcount == len(invocation_ids) else []
        if cancelled_ids:
            await self.session.execute(
                update(AgentExecution)
                .where(
                    AgentExecution.invocation_id.in_(cancelled_ids),
                    AgentExecution.run_id == run_id,
                    AgentExecution.status == "running",
                )
                .values(
                    status="error",
                    completed_at=now,
                    error_json=json.dumps({"failure_kind": "cancelled", "error": reason}),
                )
            )
        await self.session.flush()
        return int(res.rowcount or 0)

    async def mark_invocation_failed(
        self,
        admission: InvocationAdmissionDTO,
        *,
        status: str = "failed",
        failure_kind: DiagnosisFailureKind | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        duration_ms: int = 0,
        cancel_requested: bool = False,
    ) -> None:
        now = datetime.now(UTC)
        inv_result = await self.session.execute(
            update(DiagnosisInvocation)
            .where(
                DiagnosisInvocation.invocation_id == admission.invocation_id,
                DiagnosisInvocation.execution_id == admission.execution_id,
                DiagnosisInvocation.run_id == admission.run_id,
                DiagnosisInvocation.incident_id == admission.incident_id,
                DiagnosisInvocation.application_id == admission.application_id,
                DiagnosisInvocation.repository_id == admission.repository_id,
                DiagnosisInvocation.revision_id == admission.revision_id,
                DiagnosisInvocation.repository_revision == admission.repository_revision,
                DiagnosisInvocation.snapshot_id == admission.snapshot_id,
                DiagnosisInvocation.attempt_number == admission.attempt_number,
                DiagnosisInvocation.is_current.is_(True),
                DiagnosisInvocation.status.in_(list(_ACTIVE_INVOCATION_STATUSES)),
            )
            .values(
                status=status,
                is_current=False,
                failure_kind=failure_kind.value if failure_kind else None,
                error_code=error_code,
                error_message=error_message,
                cancel_requested=cancel_requested,
                updated_at=now,
            )
        )
        if inv_result.rowcount != 1:
            existing_inv = await self.session.scalar(
                select(DiagnosisInvocation).where(DiagnosisInvocation.invocation_id == admission.invocation_id)
            )
            if existing_inv is not None and existing_inv.status in {"cancelled", "superseded"}:
                await self.session.execute(
                    update(AgentExecution)
                    .where(
                        AgentExecution.id == admission.execution_id,
                        AgentExecution.invocation_id == admission.invocation_id,
                        AgentExecution.status == "running",
                    )
                    .values(
                        status="error",
                        completed_at=now,
                        duration_ms=duration_ms,
                        error_json=json.dumps(
                            {
                                "failure_kind": existing_inv.status,
                                "error_code": error_code,
                                "error": error_message or existing_inv.status,
                            }
                        ),
                    )
                )
                await self.session.commit()
            return
        execution_cas = await self.session.execute(
            update(AgentExecution)
            .where(
                AgentExecution.id == admission.execution_id,
                AgentExecution.invocation_id == admission.invocation_id,
                AgentExecution.status == "running",
            )
            .values(
                status="error",
                completed_at=now,
                duration_ms=duration_ms,
                error_json=json.dumps(
                    {
                        "failure_kind": failure_kind.value if failure_kind else status,
                        "error_code": error_code,
                        "error": error_message or status,
                    }
                ),
            )
        )
        if execution_cas.rowcount != 1:
            await self.session.rollback()
            return
        await self.session.commit()

    async def accept_diagnosis_atomically(
        self,
        *,
        admission: InvocationAdmissionDTO,
        outcome: TrustedDiagnosisOutcome,
        manifest_artifact_id: str,
        manifest_sha256: str,
        lease_owner: str | None = None,
        job_id: str | None = None,
        lease_generation: int | None = None,
        deadline_monotonic: float | None = None,
    ) -> Diagnosis:
        """Atomically CAS-accept a verified Diagnosis result, provenance, execution, and state."""
        now = datetime.now(UTC)
        if deadline_monotonic is not None and monotonic() >= deadline_monotonic:
            raise ConflictError("Diagnosis deadline expired before atomic acceptance.")
        if now >= _ensure_aware_utc(admission.deadline_at):
            raise ConflictError("Diagnosis invocation deadline expired before acceptance.")
        if outcome.used_test_fallback or outcome.audit_event_id is not None:
            raise ConflictError("Integrated Diagnosis cannot use test fallback or emit independent audits.")
        if (
            outcome.incident_id != admission.incident_id
            or outcome.run_id != admission.run_id
            or outcome.application_id != admission.application_id
            or outcome.repository_revision != admission.repository_revision
            or outcome.snapshot_id != admission.snapshot_id
            or outcome.invocation_id != admission.invocation_id
            or outcome.execution_id != admission.execution_id
            or outcome.trust_context.repository_trust_generation != admission.repository_trust_generation
            or outcome.trust_context.revision_validation_id != admission.revision_validation_id
            or outcome.trust_context.revision_validation_epoch != admission.revision_validation_epoch
            or outcome.trust_context.repository_id != admission.repository_id
            or outcome.trust_context.revision_id != admission.revision_id
            or outcome.trust_context.application_id != admission.application_id
            or outcome.trust_context.repository_revision != admission.repository_revision
            or outcome.trust_context.snapshot_id != admission.snapshot_id
        ):
            raise ConflictError("Diagnosis outcome scope does not match trusted admission.")

        target_state = "awaiting_diagnosis_review" if outcome.status == "completed" else "manual_review"
        evidence_list: list[dict[str, Any]] = []
        for ev in outcome.evidence:
            key = f"{ev.file_path}:{ev.artifact_id}:{ev.start_line}:{ev.end_line}"
            evidence_list.append(
                {
                    "file_path": ev.file_path,
                    "symbol": outcome.symbols.get(key, ""),
                    "start_line": ev.start_line,
                    "end_line": ev.end_line,
                    "repository_revision": ev.repository_revision,
                    "artifact_id": ev.artifact_id,
                    "excerpt": ev.excerpt,
                }
            )

        diagnosis_id = f"diag_{uuid.uuid4().hex[:12]}"
        result_sha256 = compute_diagnosis_result_sha256(
            incident_id=admission.incident_id,
            run_id=admission.run_id,
            repository_revision=admission.repository_revision,
            status=outcome.status,
            hypothesis=outcome.hypothesis,
            confidence_label=outcome.confidence_label,
            uncertainty=outcome.uncertainty,
            suggested_direction=outcome.suggested_direction,
            evidence=evidence_list,
        )

        try:
            # 1. Conditional CAS on current DiagnosisInvocation
            inv_cas = await self.session.execute(
                update(DiagnosisInvocation)
                .where(
                    DiagnosisInvocation.invocation_id == admission.invocation_id,
                    DiagnosisInvocation.execution_id == admission.execution_id,
                    DiagnosisInvocation.run_id == admission.run_id,
                    DiagnosisInvocation.incident_id == admission.incident_id,
                    DiagnosisInvocation.application_id == admission.application_id,
                    DiagnosisInvocation.repository_id == admission.repository_id,
                    DiagnosisInvocation.revision_id == admission.revision_id,
                    DiagnosisInvocation.repository_revision == admission.repository_revision,
                    DiagnosisInvocation.snapshot_id == admission.snapshot_id,
                    DiagnosisInvocation.repository_trust_generation == admission.repository_trust_generation,
                    DiagnosisInvocation.revision_validation_id == admission.revision_validation_id,
                    DiagnosisInvocation.revision_validation_epoch == admission.revision_validation_epoch,
                    DiagnosisInvocation.attempt_number == admission.attempt_number,
                    DiagnosisInvocation.is_current.is_(True),
                    DiagnosisInvocation.cancel_requested.is_(False),
                    DiagnosisInvocation.status.in_(list(_ACTIVE_INVOCATION_STATUSES)),
                    DiagnosisInvocation.deadline_at > now,
                )
                .values(
                    status="accepted",
                    is_current=False,
                    accepted_diagnosis_id=diagnosis_id,
                    accepted_at=now,
                    updated_at=now,
                )
            )
            if inv_cas.rowcount != 1:
                raise ConflictError("Diagnosis invocation is no longer current, cancelled, or expired.")

            # 2. Lease fence check if dispatched by WorkflowDispatcher
            if job_id is not None:
                if lease_owner is None or lease_generation is None:
                    raise ConflictError(
                        "WorkflowJob lease_owner and lease_generation are required when job_id is supplied."
                    )
                job_conditions = [
                    WorkflowJob.id == job_id,
                    WorkflowJob.cancel_requested.is_(False),
                    WorkflowJob.status.in_(["claimed", "running"]),
                    WorkflowJob.worker_id == lease_owner,
                    WorkflowJob.lease_expires_at.is_not(None),
                ]
                job_conditions.append(WorkflowJob.lease_generation == lease_generation)
                job_cas = await self.session.execute(update(WorkflowJob).where(*job_conditions).values(updated_at=now))
                if job_cas.rowcount != 1:
                    raise ConflictError("WorkflowJob lease lost or cancelled before Diagnosis acceptance.")
                lease_expires_at = await self.session.scalar(
                    select(WorkflowJob.lease_expires_at).where(WorkflowJob.id == job_id)
                )
                if lease_expires_at is None or _ensure_aware_utc(lease_expires_at) <= now:
                    raise ConflictError("WorkflowJob lease expired before Diagnosis acceptance.")

            # Serialize acceptance with revision revocation. This no-op UPDATE
            # on both authority rows serializes acceptance with repo and pair revocation.
            repo_cas = await self.session.execute(
                update(Repository)
                .where(
                    Repository.id == admission.repository_id,
                    Repository.application_id == admission.application_id,
                    Repository.trust_status == "active",
                    Repository.trust_generation == admission.repository_trust_generation,
                )
                .values(updated_at=Repository.updated_at)
            )
            if repo_cas.rowcount != 1:
                raise ConflictError("Repository trust changed before Diagnosis acceptance.")
            revision_cas = await self.session.execute(
                update(RegisteredRevision)
                .where(
                    RegisteredRevision.id == admission.revision_id,
                    RegisteredRevision.application_id == admission.application_id,
                    RegisteredRevision.repository_id == admission.repository_id,
                    RegisteredRevision.repository_revision == admission.repository_revision,
                    RegisteredRevision.snapshot_id == admission.snapshot_id,
                    RegisteredRevision.status == "active",
                    RegisteredRevision.active_validation_id == admission.revision_validation_id,
                    RegisteredRevision.validation_epoch == admission.revision_validation_epoch,
                    RegisteredRevision.validation_trust_generation == admission.repository_trust_generation,
                )
                .values(status=RegisteredRevision.status)
            )
            if revision_cas.rowcount != 1:
                raise ConflictError("Registered revision was revoked or superseded before Diagnosis acceptance.")

            # 3. Conditional CAS on active IncidentRun and Incident
            run_values: dict[str, Any] = {"state": target_state}
            if target_state == "manual_review":
                run_values["finished_at"] = now
                if outcome.error_message:
                    run_values["last_error"] = outcome.error_message
            run_cas = await self.session.execute(
                update(IncidentRun)
                .where(
                    IncidentRun.id == admission.run_id,
                    IncidentRun.incident_id == admission.incident_id,
                    IncidentRun.state == "diagnosing",
                    IncidentRun.finished_at.is_(None),
                )
                .values(**run_values)
            )
            if run_cas.rowcount != 1:
                raise ConflictError("IncidentRun is no longer active in diagnosing state.")

            inc_cas = await self.session.execute(
                update(Incident)
                .where(
                    Incident.id == admission.incident_id,
                    Incident.active_run_id == admission.run_id,
                    Incident.status == "diagnosing",
                )
                .values(status=target_state, current_stage=target_state, updated_at=now)
            )
            if inc_cas.rowcount != 1:
                raise ConflictError("Incident state changed concurrently before Diagnosis acceptance.")

            # 4. Persist Diagnosis, Provenance, Execution completion, and Audit Event atomically
            diag = Diagnosis(
                id=diagnosis_id,
                incident_id=admission.incident_id,
                run_id=admission.run_id,
                hypothesis=outcome.hypothesis,
                confidence_label=outcome.confidence_label,
                uncertainty=outcome.uncertainty,
                suggested_direction=outcome.suggested_direction,
                evidence_json=json.dumps(evidence_list),
                status=outcome.status,
                application_id=admission.application_id,
                repository_id=admission.repository_id,
                revision_id=admission.revision_id,
                repository_revision=admission.repository_revision,
                snapshot_id=admission.snapshot_id,
                execution_id=admission.execution_id,
                invocation_id=admission.invocation_id,
                result_sha256=result_sha256,
                outcome=outcome.outcome,
                provider=outcome.provider,
                review_status="pending_review" if outcome.status == "completed" else "manual_review",
            )
            provenance = DiagnosisProvenance(
                diagnosis_id=diagnosis_id,
                invocation_id=admission.invocation_id,
                execution_id=admission.execution_id,
                run_id=admission.run_id,
                incident_id=admission.incident_id,
                application_id=admission.application_id,
                repository_id=admission.repository_id,
                revision_id=admission.revision_id,
                repository_revision=admission.repository_revision,
                snapshot_id=admission.snapshot_id,
                repository_trust_generation=admission.repository_trust_generation,
                revision_validation_id=admission.revision_validation_id,
                revision_validation_epoch=admission.revision_validation_epoch,
                manifest_artifact_id=manifest_artifact_id,
                manifest_sha256=manifest_sha256,
                provider=outcome.provider,
                used_test_fallback=outcome.used_test_fallback,
                query_hash=outcome.query_hash,
                embedding_profile=outcome.embedding_profile,
                retrieval_status=outcome.retrieval_status,
                retrieval_reason=outcome.retrieval_reason,
                semantic_used=outcome.semantic_used,
                hypotheses_json=json.dumps(outcome.hypotheses),
                facts_json=json.dumps(outcome.facts),
                citations_json=json.dumps(outcome.citations or evidence_list),
                quality_issues_json=json.dumps(outcome.quality_issues),
                verified_evidence_ids_json=json.dumps(outcome.verified_evidence_ids),
                result_sha256=result_sha256,
            )
            self.session.add(diag)
            self.session.add(provenance)

            execution_cas = await self.session.execute(
                update(AgentExecution)
                .where(
                    AgentExecution.id == admission.execution_id,
                    AgentExecution.run_id == admission.run_id,
                    AgentExecution.invocation_id == admission.invocation_id,
                    AgentExecution.status == "running",
                )
                .values(
                    status="completed" if outcome.status == "completed" else "error",
                    completed_at=now,
                    duration_ms=outcome.duration_ms,
                    output_artifact_id=manifest_artifact_id,
                    error_json=(
                        json.dumps({"error_code": outcome.error_code, "error": outcome.error_message})
                        if outcome.error_message
                        else None
                    ),
                )
            )
            if execution_cas.rowcount != 1:
                raise ConflictError("Diagnosis execution changed before result acceptance.")
            self.session.add(
                IncidentEvent(
                    incident_id=admission.incident_id,
                    run_id=admission.run_id,
                    event_type=target_state,
                    actor_type="system",
                    actor_id="manager",
                    payload_json=json.dumps(
                        {
                            "diagnosis_id": diagnosis_id,
                            "invocation_id": admission.invocation_id,
                            "execution_id": admission.execution_id,
                            "repository_revision": admission.repository_revision,
                            "result_sha256": result_sha256,
                            "hypothesis": outcome.hypothesis,
                        }
                    ),
                )
            )

            if (deadline_monotonic is not None and monotonic() >= deadline_monotonic) or datetime.now(
                UTC
            ) >= _ensure_aware_utc(admission.deadline_at):
                raise TimeoutError("Diagnosis stage deadline expired before atomic commit.")
            await self.session.commit()
            await self.session.refresh(diag)
            return diag
        except BaseException:
            await self.session.rollback()
            raise

    async def execute_diagnosis(
        self,
        *,
        incident_id: str,
        worker: TrustedDiagnosisWorker,
        actor_id: str = "manager",
        lease_owner: str | None = None,
        job_id: str | None = None,
        lease_generation: int | None = None,
    ) -> dict[str, Any]:
        """Run full supervised Diagnosis lifecycle: admission -> detached reads -> single retry -> CAS accept."""
        # Start the one stage budget before admission. The persisted UTC deadline
        # is for cross-process fencing; this monotonic deadline governs elapsed
        # time locally and is never reset for the retry.
        stage_started_monotonic = monotonic()
        stage_started_at = datetime.now(UTC)
        settings = get_settings()
        stage_budget = float(settings.diagnosis_stage_timeout_seconds)
        llm_request_timeout = float(settings.diagnosis_llm_timeout_seconds)
        deadline_monotonic = stage_started_monotonic + stage_budget
        deadline_at = stage_started_at + timedelta(seconds=stage_budget)
        admission = await asyncio.wait_for(
            self.admit_invocation(
                incident_id=incident_id,
                worker_kind=getattr(worker, "worker_kind", "diagnosis_trusted_v1"),
                actor_id=actor_id,
                lease_owner=lease_owner,
                deadline_at=deadline_at,
            ),
            timeout=self._remaining(deadline_monotonic),
        )

        last_failure_kind: DiagnosisFailureKind | None = None
        last_error_msg: str | None = None

        for attempt in (1, 2):
            if attempt == 2:
                try:
                    admission = await asyncio.wait_for(
                        self.admit_invocation(
                            incident_id=incident_id,
                            worker_kind=getattr(worker, "worker_kind", "diagnosis_trusted_v1"),
                            actor_id=actor_id,
                            attempt_number=2,
                            deadline_at=admission.deadline_at,
                            lease_owner=lease_owner,
                            supersede_invocation_id=admission.invocation_id,
                        ),
                        timeout=self._remaining(deadline_monotonic),
                    )
                except TimeoutError:
                    return await self._transition_failure_state(
                        admission,
                        target_state="timed_out",
                        reason="Diagnosis stage deadline expired while admitting the retry.",
                    )

            try:
                invocation_current = await asyncio.wait_for(
                    self.is_invocation_current(
                        admission,
                        lease_owner=lease_owner,
                        job_id=job_id,
                        lease_generation=lease_generation,
                    ),
                    timeout=self._remaining(deadline_monotonic),
                )
            except TimeoutError:
                await self.mark_invocation_failed(
                    admission,
                    status="timed_out",
                    failure_kind=DiagnosisFailureKind.DEADLINE,
                    error_message="Diagnosis stage deadline expired before reader preparation.",
                )
                return await self._transition_failure_state(
                    admission,
                    target_state="timed_out",
                    reason="Diagnosis stage deadline expired before reader preparation.",
                )
            if not invocation_current:
                expired = datetime.now(UTC) >= _ensure_aware_utc(admission.deadline_at)
                terminal_status = "timed_out" if expired else "cancelled"
                await self.mark_invocation_failed(
                    admission,
                    status=terminal_status,
                    failure_kind=DiagnosisFailureKind.DEADLINE if expired else DiagnosisFailureKind.CANCELLED,
                    error_message="Diagnosis invocation was cancelled or superseded before dispatch.",
                )
                if expired:
                    return await self._transition_failure_state(
                        admission,
                        target_state="timed_out",
                        reason="Diagnosis deadline expired before dispatch.",
                    )
                return {"stage": "diagnosing", "status": "cancelled", "invocation_id": admission.invocation_id}

            try:
                marked_running = await asyncio.wait_for(
                    self.mark_running(admission), timeout=self._remaining(deadline_monotonic)
                )
            except TimeoutError:
                await self.mark_invocation_failed(
                    admission,
                    status="timed_out",
                    failure_kind=DiagnosisFailureKind.DEADLINE,
                    error_message="Diagnosis stage deadline expired before reader preparation.",
                )
                return await self._transition_failure_state(
                    admission,
                    target_state="timed_out",
                    reason="Diagnosis stage deadline expired before reader preparation.",
                )
            if not marked_running:
                return {"stage": "diagnosing", "status": "cancelled", "invocation_id": admission.invocation_id}

            try:
                detached_readers = await asyncio.wait_for(
                    self.store.build_detached_readers(admission),
                    timeout=self._remaining(deadline_monotonic),
                )
            except asyncio.CancelledError:
                await self._mark_cancelled(admission, "Diagnosis cancelled during detached-reader preparation.")
                raise
            except TimeoutError:
                await self.mark_invocation_failed(
                    admission,
                    status="timed_out",
                    failure_kind=DiagnosisFailureKind.DEADLINE,
                    error_message="Diagnosis stage deadline expired during detached-reader preparation.",
                )
                return await self._transition_failure_state(
                    admission,
                    target_state="timed_out",
                    reason="Diagnosis stage deadline expired during preparation.",
                )
            bundle = DiagnosisReadersBundle(
                revisions=detached_readers,
                manifests=detached_readers,
                sources=detached_readers,
                artifact_metadata=detached_readers,
                artifacts=detached_readers,
            )
            if monotonic() >= deadline_monotonic:
                raise TimeoutError("Diagnosis deadline expired before registered revision lookup.")
            registration = detached_readers.resolve_registered_revision(
                RegisteredRevisionRequest(
                    application_id=admission.application_id,
                    repository_id=admission.repository_id,
                    revision_id=admission.revision_id,
                )
            )
            if monotonic() >= deadline_monotonic:
                raise TimeoutError("Diagnosis deadline expired before manifest lookup.")
            manifest_resp = detached_readers.read_registered_manifest(
                ManifestReadRequest(
                    application_id=admission.application_id,
                    repository_id=admission.repository_id,
                    revision_id=admission.revision_id,
                    repository_revision=admission.repository_revision,
                    snapshot_id=admission.snapshot_id,
                )
            )
            manifest = verify_manifest_response(
                admission,
                ManifestReadRequest(
                    application_id=admission.application_id,
                    repository_id=admission.repository_id,
                    revision_id=admission.revision_id,
                    repository_revision=admission.repository_revision,
                    snapshot_id=admission.snapshot_id,
                ),
                registration,
                manifest_resp,
            )
            if monotonic() >= deadline_monotonic:
                raise TimeoutError("Diagnosis deadline expired after manifest verification.")

            try:
                incident = await asyncio.wait_for(
                    self.session.scalar(select(Incident).where(Incident.id == incident_id)),
                    timeout=self._remaining(deadline_monotonic),
                )
            except asyncio.CancelledError:
                await self._mark_cancelled(admission, "Diagnosis cancelled while loading trusted context.")
                raise
            except TimeoutError:
                await self.mark_invocation_failed(
                    admission,
                    status="timed_out",
                    failure_kind=DiagnosisFailureKind.DEADLINE,
                    error_message="Diagnosis stage deadline expired while loading trusted context.",
                )
                return await self._transition_failure_state(
                    admission,
                    target_state="timed_out",
                    reason="Diagnosis stage deadline expired while loading trusted context.",
                )
            if incident is None:
                raise NotFoundError("Incident")
            context = TrustedDiagnosisContext(
                incident_id=incident.id,
                run_id=admission.run_id,
                application_id=incident.application_id,
                repository_revision=admission.repository_revision,
                error_type=incident.error_type,
                error_message=incident.message,
                source_log=incident.source_log,
                source_log_artifact_id=incident.source_log_artifact_id,
            )

            # Reader construction and context loading may open an operational read
            # transaction. End it before handing control to model inference.
            try:
                await asyncio.wait_for(self.session.commit(), timeout=self._remaining(deadline_monotonic))
            except asyncio.CancelledError:
                await self._mark_cancelled(admission, "Diagnosis cancelled while closing reader transaction.")
                raise
            except TimeoutError:
                await self.mark_invocation_failed(
                    admission,
                    status="timed_out",
                    failure_kind=DiagnosisFailureKind.DEADLINE,
                    error_message="Diagnosis stage deadline expired while closing the reader transaction.",
                )
                return await self._transition_failure_state(
                    admission,
                    target_state="timed_out",
                    reason="Diagnosis stage deadline expired while closing the reader transaction.",
                )

            remaining = self._remaining(deadline_monotonic)
            if remaining <= 0:
                await self.mark_invocation_failed(
                    admission,
                    status="timed_out",
                    failure_kind=DiagnosisFailureKind.DEADLINE,
                    error_message="Diagnosis stage deadline expired before worker execution.",
                )
                return await self._transition_failure_state(
                    admission,
                    target_state="timed_out",
                    reason="Diagnosis stage deadline expired.",
                )

            started = datetime.now(UTC)
            try:
                outcome = await asyncio.wait_for(
                    worker.diagnose(
                        admission,
                        bundle,
                        context,
                        request_timeout_seconds=min(llm_request_timeout, remaining),
                    ),
                    timeout=remaining,
                )
            except asyncio.CancelledError:
                await self.mark_invocation_failed(
                    admission,
                    status="cancelled",
                    failure_kind=DiagnosisFailureKind.CANCELLED,
                    error_message="Diagnosis invocation cancelled during execution.",
                    duration_ms=int((datetime.now(UTC) - started).total_seconds() * 1000),
                )
                raise
            except TimeoutError:
                if monotonic() < deadline_monotonic:
                    outcome = TrustedDiagnosisOutcome(
                        status="manual_review",
                        outcome="manual_review",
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
                        failure_kind=DiagnosisFailureKind.PROVIDER_TIMEOUT,
                        error_code="PROVIDER_TIMEOUT",
                        error_message="Diagnosis provider timed out before the stage deadline.",
                        duration_ms=int((datetime.now(UTC) - started).total_seconds() * 1000),
                    )
                else:
                    duration_ms = int((datetime.now(UTC) - started).total_seconds() * 1000)
                    await self.mark_invocation_failed(
                        admission,
                        status="timed_out",
                        failure_kind=DiagnosisFailureKind.DEADLINE,
                        error_message="Diagnosis worker exceeded stage deadline.",
                        duration_ms=duration_ms,
                    )
                    return await self._transition_failure_state(
                        admission,
                        target_state="timed_out",
                        reason="Diagnosis stage deadline expired during worker execution.",
                    )
            except Exception as exc:
                duration_ms = int((datetime.now(UTC) - started).total_seconds() * 1000)
                await self.mark_invocation_failed(
                    admission,
                    status="failed",
                    failure_kind=DiagnosisFailureKind.WORKER,
                    error_message=str(exc),
                    duration_ms=duration_ms,
                )
                return await self._transition_failure_state(
                    admission,
                    target_state="manual_review",
                    reason=f"Diagnosis worker failure: {exc}",
                )

            try:
                invocation_current = await asyncio.wait_for(
                    self.is_invocation_current(
                        admission,
                        lease_owner=lease_owner,
                        job_id=job_id,
                        lease_generation=lease_generation,
                    ),
                    timeout=self._remaining(deadline_monotonic),
                )
            except TimeoutError:
                await self.mark_invocation_failed(
                    admission,
                    status="timed_out",
                    failure_kind=DiagnosisFailureKind.DEADLINE,
                    error_message="Diagnosis result arrived after the stage deadline.",
                    duration_ms=outcome.duration_ms,
                )
                return await self._transition_failure_state(
                    admission,
                    target_state="timed_out",
                    reason="Diagnosis result arrived after the stage deadline.",
                )
            if not invocation_current:
                expired = datetime.now(UTC) >= _ensure_aware_utc(admission.deadline_at)
                terminal_status = "timed_out" if expired else "cancelled"
                await self.mark_invocation_failed(
                    admission,
                    status=terminal_status,
                    failure_kind=DiagnosisFailureKind.DEADLINE if expired else DiagnosisFailureKind.CANCELLED,
                    error_message="Diagnosis invocation became stale or cancelled during execution.",
                    duration_ms=outcome.duration_ms,
                )
                if expired:
                    return await self._transition_failure_state(
                        admission,
                        target_state="timed_out",
                        reason="Diagnosis deadline expired before result acceptance.",
                    )
                return {"stage": "diagnosing", "status": "cancelled", "invocation_id": admission.invocation_id}

            if outcome.failure_kind is not None:
                last_failure_kind = outcome.failure_kind
                last_error_msg = outcome.error_message or outcome.error_code or outcome.failure_kind.value
                await self.mark_invocation_failed(
                    admission,
                    status="failed",
                    failure_kind=outcome.failure_kind,
                    error_code=outcome.error_code,
                    error_message=last_error_msg,
                    duration_ms=outcome.duration_ms,
                )
                stage_expired = monotonic() >= deadline_monotonic
                if attempt == 1 and outcome.failure_kind.retry_eligible and not stage_expired:
                    logger.info(
                        "Retrying eligible transient Diagnosis failure within original deadline",
                        extra={"incident_id": incident_id, "failure_kind": outcome.failure_kind.value},
                    )
                    continue
                target_state = (
                    "timed_out"
                    if outcome.failure_kind == DiagnosisFailureKind.DEADLINE or stage_expired
                    else "manual_review"
                )
                return await self._transition_failure_state(
                    admission,
                    target_state=target_state,
                    reason=f"Diagnosis failed ({outcome.failure_kind.value}): {last_error_msg}",
                )

            # Verify every citation strictly against verified manifest & source bytes before CAS acceptance.
            citation_errors = self._verify_outcome_citations(
                admission=admission,
                manifest=manifest,
                outcome=outcome,
                source_reader=detached_readers,
            )
            if monotonic() >= deadline_monotonic:
                await self.mark_invocation_failed(
                    admission,
                    status="timed_out",
                    failure_kind=DiagnosisFailureKind.DEADLINE,
                    error_message="Diagnosis deadline expired during citation verification.",
                    duration_ms=outcome.duration_ms,
                )
                return await self._transition_failure_state(
                    admission,
                    target_state="timed_out",
                    reason="Diagnosis deadline expired during citation verification.",
                )
            if citation_errors:
                reason = "; ".join(citation_errors)
                await self.mark_invocation_failed(
                    admission,
                    status="failed",
                    failure_kind=DiagnosisFailureKind.CITATION,
                    error_code="CITATION_VERIFICATION_FAILED",
                    error_message=reason,
                    duration_ms=outcome.duration_ms,
                )
                return await self._transition_failure_state(
                    admission,
                    target_state="manual_review",
                    reason=f"Citation verification failed: {reason}",
                )

            try:
                diag = await asyncio.wait_for(
                    self.accept_diagnosis_atomically(
                        admission=admission,
                        outcome=outcome,
                        manifest_artifact_id=registration.manifest_artifact_id,
                        manifest_sha256=registration.manifest_sha256,
                        lease_owner=lease_owner,
                        job_id=job_id,
                        lease_generation=lease_generation,
                    ),
                    timeout=self._remaining(deadline_monotonic),
                )
            except asyncio.CancelledError:
                await self._mark_cancelled(admission, "Diagnosis cancelled during result acceptance.")
                raise
            except TimeoutError:
                await self.mark_invocation_failed(
                    admission,
                    status="timed_out",
                    failure_kind=DiagnosisFailureKind.DEADLINE,
                    error_message="Diagnosis stage deadline expired during atomic result acceptance.",
                )
                return await self._transition_failure_state(
                    admission,
                    target_state="timed_out",
                    reason="Diagnosis stage deadline expired during result acceptance.",
                )
            except ConflictError as exc:
                await self.session.rollback()
                reason = str(exc)
                failure_kind = (
                    DiagnosisFailureKind.REVISION if "Registered revision" in reason else DiagnosisFailureKind.CONFLICT
                )
                await self.mark_invocation_failed(
                    admission,
                    status="failed",
                    failure_kind=failure_kind,
                    error_code=(
                        "REGISTERED_REVISION_INACTIVE"
                        if failure_kind == DiagnosisFailureKind.REVISION
                        else "ACCEPTANCE_FENCE_REJECTED"
                    ),
                    error_message=reason,
                    duration_ms=outcome.duration_ms,
                )
                self.session.add(
                    IncidentEvent(
                        incident_id=admission.incident_id,
                        run_id=admission.run_id,
                        event_type="diagnosis_result_rejected",
                        actor_type="system",
                        actor_id="manager",
                        payload_json=json.dumps(
                            {
                                "invocation_id": admission.invocation_id,
                                "execution_id": admission.execution_id,
                                "attempt_number": admission.attempt_number,
                                "job_id": job_id,
                                "lease_owner": lease_owner,
                                "lease_generation": lease_generation,
                                "failure_kind": failure_kind.value,
                                "reason": reason,
                            }
                        ),
                    )
                )
                await self.session.commit()
                return {
                    "stage": "diagnosing",
                    "status": "rejected",
                    "reason": reason,
                    "invocation_id": admission.invocation_id,
                }
            return {
                "stage": "diagnosing",
                "status": "awaiting_diagnosis_review" if diag.status == "completed" else "manual_review",
                "diagnosis_id": diag.id,
                "diagnosis_sha256": diag.result_sha256,
                "invocation_id": admission.invocation_id,
                "attempt_number": admission.attempt_number,
            }

        return await self._transition_failure_state(
            admission,
            target_state="manual_review",
            reason=last_error_msg or (last_failure_kind.value if last_failure_kind else "Diagnosis failed."),
        )

    @staticmethod
    def _remaining(deadline_monotonic: float) -> float:
        remaining = deadline_monotonic - monotonic()
        if remaining <= 0:
            raise TimeoutError("Diagnosis stage deadline expired.")
        return remaining

    async def _mark_cancelled(self, admission: InvocationAdmissionDTO, reason: str) -> None:
        await self.session.rollback()
        await self.mark_invocation_failed(
            admission,
            status="cancelled",
            failure_kind=DiagnosisFailureKind.CANCELLED,
            error_message=reason,
            cancel_requested=True,
        )

    @staticmethod
    def _verify_outcome_citations(
        *,
        admission: InvocationAdmissionDTO,
        manifest: Any,
        outcome: TrustedDiagnosisOutcome,
        source_reader: Any,
    ) -> list[str]:
        errors: list[str] = []
        if outcome.used_test_fallback or outcome.audit_event_id is not None:
            errors.append("Integrated Diagnosis cannot use test fallback or independent audit writes.")
        if outcome.status == "completed":
            if not outcome.hypothesis.strip():
                errors.append("Completed diagnosis missing hypothesis.")
            if not outcome.evidence:
                errors.append("Completed diagnosis has no verified code evidence citations.")

        manifest_entries = {item.path: item for item in manifest.files}
        for idx, citation in enumerate(outcome.evidence):
            entry = manifest_entries.get(citation.file_path)
            if entry is None:
                errors.append(f"Citation {idx} path '{citation.file_path}' is not in verified manifest.")
                continue
            try:
                source_req = ScopedSourceFileReadRequest(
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
                source_resp = source_reader.read_scoped_source_file(source_req)
                verify_evidence_citation(
                    citation,
                    admission=admission,
                    manifest=manifest,
                    source_request=source_req,
                    source_response=source_resp,
                )
            except Exception as exc:
                errors.append(f"Citation {idx} ({citation.file_path}) failed verification: {exc}")
        return errors

    async def _transition_failure_state(
        self,
        admission: InvocationAdmissionDTO,
        *,
        target_state: str,
        reason: str,
    ) -> dict[str, Any]:
        now = datetime.now(UTC)
        expected_invocation_status = {
            "timed_out": "timed_out",
            "cancelled": "cancelled",
        }.get(target_state, "failed")
        invocation_cas = await self.session.execute(
            update(DiagnosisInvocation)
            .where(
                DiagnosisInvocation.invocation_id == admission.invocation_id,
                DiagnosisInvocation.execution_id == admission.execution_id,
                DiagnosisInvocation.run_id == admission.run_id,
                DiagnosisInvocation.incident_id == admission.incident_id,
                DiagnosisInvocation.attempt_number == admission.attempt_number,
                DiagnosisInvocation.application_id == admission.application_id,
                DiagnosisInvocation.revision_id == admission.revision_id,
                DiagnosisInvocation.repository_revision == admission.repository_revision,
                DiagnosisInvocation.snapshot_id == admission.snapshot_id,
                DiagnosisInvocation.status == expected_invocation_status,
                DiagnosisInvocation.is_current.is_(False),
                DiagnosisInvocation.superseded_by_invocation_id.is_(None),
            )
            .values(updated_at=now)
        )
        if invocation_cas.rowcount != 1:
            await self.session.rollback()
            return {"stage": "diagnosing", "status": "stale", "invocation_id": admission.invocation_id}
        run_cas = await self.session.execute(
            update(IncidentRun)
            .where(
                IncidentRun.id == admission.run_id,
                IncidentRun.incident_id == admission.incident_id,
                IncidentRun.state == "diagnosing",
                IncidentRun.finished_at.is_(None),
            )
            .values(state=target_state, finished_at=now, last_error=reason)
        )
        incident_cas = await self.session.execute(
            update(Incident)
            .where(
                Incident.id == admission.incident_id,
                Incident.active_run_id == admission.run_id,
                Incident.status == "diagnosing",
            )
            .values(status=target_state, current_stage=target_state, updated_at=now)
        )
        if run_cas.rowcount != 1 or incident_cas.rowcount != 1:
            await self.session.rollback()
            return {"stage": "diagnosing", "status": "stale", "invocation_id": admission.invocation_id}
        self.session.add(
            IncidentEvent(
                incident_id=admission.incident_id,
                run_id=admission.run_id,
                event_type=target_state,
                actor_type="system",
                actor_id="manager",
                payload_json=json.dumps({"reason": reason, "invocation_id": admission.invocation_id}),
            )
        )
        await self.session.commit()
        return {
            "stage": "diagnosing",
            "status": target_state,
            "error": reason,
            "invocation_id": admission.invocation_id,
        }
