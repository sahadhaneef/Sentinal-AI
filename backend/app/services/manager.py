"""Manager Agent ? persistent state machine coordinating the full workflow.

This is Delvin's core responsibility. It implements the full 15-state workflow
as a persistent, re-entrant state machine backed by the SQLite database.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..agents.registry import AgentInput, AgentOutput, AgentType, get_registry
from ..agents.repair.integrity import SnapshotError, digest, verified_sources
from ..agents.repair.manager_adapter import RegisteredRepairAgent
from ..agents.repair.models import DiagnosisInfo, RepairRequest, TestingFeedback
from ..agents.repair.patch_validation import changed_files as validate_patch
from ..core.errors import ConflictError, NotFoundError
from ..core.logging import get_logger
from ..db.models import (
    AgentExecution,
    ApplicationAttempt,
    Artifact,
    Diagnosis,
    DiagnosisInvocation,
    DiagnosisProvenance,
    DiagnosisReviewDecision,
    Incident,
    IncidentEvent,
    IncidentReport,
    IncidentRun,
    PatchCandidate,
    RegisteredRevision,
    Repository,
    ValidationResult,
    WorkflowJob,
)
from ..diagnosis.contracts import validate_manifest_path
from .apply import compute_patch_hash, extract_diff_files, split_diff_by_file
from .repair_snapshot import RepairSnapshotScope, read_repair_snapshot

if TYPE_CHECKING:
    pass

logger = get_logger(__name__)
_REPAIR_DIFF_STORAGE_PREFIX = "repair_diff_"

# Canonical run states
TERMINAL_STATES = {"resolved", "rejected", "manual_review", "unresolved", "error", "reported", "cancelled", "timed_out"}

ACTIVE_STATES = {
    "detected",
    "diagnosing",
    "awaiting_diagnosis_review",
    "diagnosis_approved",
    "generating_patch",
    "validating",
    "revision_requested",
    "awaiting_approval",
    "approved",
    "applying",
    "verifying",
    "restoring",
}

VALID_TRANSITIONS: dict[str, set[str]] = {
    "detected": {"diagnosing", "manual_review", "error", "cancelled", "timed_out"},
    "diagnosing": {"awaiting_diagnosis_review", "manual_review", "error", "cancelled", "timed_out"},
    "awaiting_diagnosis_review": {"diagnosis_approved", "manual_review", "cancelled", "timed_out"},
    "diagnosis_approved": {"generating_patch", "cancelled", "error"},
    "generating_patch": {"validating", "manual_review", "unresolved", "error", "cancelled", "timed_out"},
    "validating": {
        "awaiting_approval",
        "revision_requested",
        "manual_review",
        "unresolved",
        "error",
        "cancelled",
        "timed_out",
    },
    "revision_requested": {"generating_patch", "unresolved", "manual_review", "error", "cancelled", "timed_out"},
    "awaiting_approval": {"approved", "rejected", "manual_review", "error", "cancelled"},
    "approved": {"applying", "error", "cancelled"},
    "applying": {"verifying", "restoring", "unresolved", "manual_review", "error", "cancelled"},
    "verifying": {"resolved", "restoring", "unresolved", "manual_review", "error", "cancelled"},
    "restoring": {"unresolved", "manual_review", "error"},
    "resolved": {"reported"},
    "rejected": {"reported"},
    "unresolved": {"reported"},
    "manual_review": {"reported"},
    "error": {"reported"},
    "cancelled": {"reported"},
    "timed_out": {"reported"},
    "reported": set(),
}


def _ensure_aware_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _is_safe_relative_path(path: str) -> bool:
    """Check that a workspace-relative path cannot escape the repository root or use reserved names."""
    if not path or not isinstance(path, str):
        return False
    try:
        validate_manifest_path(path)
    except ValueError:
        return False
    return True


class ManagerAgent:
    """Persistent state machine that coordinates the SENTINEL AI workflow."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.registry = get_registry()

    def _repository_trust_service(self, blob_store=None):
        from .trust import RepositoryTrustService, _manager_trust_capability

        return RepositoryTrustService(
            self.session,
            blob_store,
            _manager_capability=_manager_trust_capability(),
        )

    async def register_repository(
        self,
        *,
        application_id: str,
        slug: str,
        repository_id: str | None = None,
        actor_id: str = "manager",
    ) -> Repository:
        """Register a repository through the authorized Manager trust boundary."""
        from ..diagnosis.repository import ManagerDiagnosisStore
        from .trust import _manager_trust_capability

        store = ManagerDiagnosisStore(self.session, _manager_capability=_manager_trust_capability())
        return await store.register_repository(
            application_id=application_id,
            slug=slug,
            repository_id=repository_id,
            actor_id=actor_id,
        )

    async def register_immutable_revision(
        self,
        *,
        application_id: str,
        repository_id: str,
        repository_revision: str,
        files,
        revision_id: str | None = None,
        snapshot_id: str | None = None,
        blob_store=None,
    ):
        """Register a source revision and issue its initial trust context."""
        from ..diagnosis.repository import ManagerDiagnosisStore
        from .trust import _manager_trust_capability

        store = ManagerDiagnosisStore(self.session, blob_store, _manager_capability=_manager_trust_capability())
        return await store.register_immutable_revision(
            application_id=application_id,
            repository_id=repository_id,
            repository_revision=repository_revision,
            files=files,
            revision_id=revision_id,
            snapshot_id=snapshot_id,
        )

    async def adopt_legacy_repository(self, repository_id: str, *, actor_id: str, reason: str):
        return await self._repository_trust_service().adopt_legacy_repository(
            repository_id, actor_id=actor_id, reason=reason
        )

    async def revoke_repository(self, repository_id: str, *, expected_generation: int, actor_id: str, reason: str):
        return await self._repository_trust_service().revoke_repository(
            repository_id, expected_generation=expected_generation, actor_id=actor_id, reason=reason
        )

    async def reactivate_repository(self, repository_id: str, *, expected_generation: int, actor_id: str, reason: str):
        return await self._repository_trust_service().reactivate_repository(
            repository_id, expected_generation=expected_generation, actor_id=actor_id, reason=reason
        )

    async def revoke_revision(self, revision_id: str, *, actor_id: str, reason: str):
        return await self._repository_trust_service().revoke_revision(revision_id, actor_id=actor_id, reason=reason)

    async def revalidate_revision(self, revision_id: str, *, actor_id: str, reason: str, blob_store=None):
        return await self._repository_trust_service(blob_store).revalidate_revision(
            revision_id, actor_id=actor_id, reason=reason
        )

    # ?? Incident Management ???????????????????????????????????????????????????

    async def create_or_deduplicate_incident(
        self,
        application_id: str,
        source_event_id: str,
        fingerprint: str,
        severity: str,
        error_type: str,
        message: str,
        source_log: str,
        repository_revision: str,
        repository_id: str | None = None,
        revision_id: str | None = None,
        snapshot_id: str | None = None,
        source_log_artifact_id: str | None = None,
    ) -> tuple[Incident, bool]:
        """Create a new incident or return existing one with same fingerprint."""
        from sqlalchemy import select

        existing = await self.session.scalar(select(Incident).where(Incident.fingerprint == fingerprint))
        if existing:
            logger.info("Duplicate incident detected", extra={"fingerprint": fingerprint, "id": existing.id})
            return existing, False

        incident = Incident(
            id=f"inc_{str(uuid.uuid4())[:8]}",
            application_id=application_id,
            source_event_id=source_event_id,
            fingerprint=fingerprint,
            severity=severity,
            error_type=error_type,
            message=message,
            source_log=source_log,
            repository_revision=repository_revision,
            repository_id=repository_id,
            revision_id=revision_id,
            snapshot_id=snapshot_id,
            source_log_artifact_id=source_log_artifact_id,
            status="detected",
            current_stage="detected",
        )
        self.session.add(incident)
        await self.session.flush()

        await self._emit_event(
            incident_id=incident.id,
            run_id=None,
            event_type="detected",
            actor_type="agent",
            actor_id="monitoring",
            payload={"message": "Incident detected and deduplicated.", "fingerprint": fingerprint},
        )
        try:
            await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            existing = await self.session.scalar(select(Incident).where(Incident.fingerprint == fingerprint))
            if existing:
                logger.info(
                    "Concurrent duplicate incident resolved via constraint",
                    extra={"fingerprint": fingerprint, "id": existing.id},
                )
                return existing, False
            raise
        logger.info("Incident created", extra={"id": incident.id})
        return incident, True

    async def start_run(self, incident_id: str, actor_id: str, idempotency_key: str | None = None) -> IncidentRun:
        """Start a new workflow run. Prevents duplicate active runs atomically."""
        from sqlalchemy import select

        incident = await self._get_incident(incident_id)

        # Check for active run
        existing_active = await self.session.scalar(
            select(IncidentRun).where(
                IncidentRun.incident_id == incident_id,
                IncidentRun.finished_at.is_(None),
            )
        )
        if existing_active and existing_active.state not in TERMINAL_STATES:
            raise ConflictError(f"An active run {existing_active.id} already exists for this incident.")

        # Determine attempt number
        all_runs = (await self.session.scalars(select(IncidentRun).where(IncidentRun.incident_id == incident_id))).all()
        attempt = len(all_runs) + 1

        run = IncidentRun(
            incident_id=incident_id,
            state="detected",
            attempt=attempt,
        )
        self.session.add(run)
        try:
            await self.session.flush()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("An active run already exists for this incident.") from exc

        incident.active_run_id = run.id
        incident.status = "detected"
        incident.current_stage = "detected"

        await self._emit_event(
            incident_id=incident_id,
            run_id=run.id,
            event_type="run_started",
            actor_type="human",
            actor_id=actor_id,
            payload={"attempt": attempt},
        )
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("An active run already exists for this incident.") from exc
        return run

    async def cancel_run(
        self, incident_id: str, actor_id: str = "human", reason: str = "Cancelled by user."
    ) -> dict[str, Any]:
        """Cancel an active workflow run and any queued/running jobs for the incident."""
        from sqlalchemy import update

        incident, run = await self._get_incident_and_run(incident_id)
        if run.state in TERMINAL_STATES:
            raise ConflictError(f"Cannot cancel run in terminal state '{run.state}'.")

        run.last_error = reason
        from .diagnosis_supervisor import DiagnosisSupervisor

        await DiagnosisSupervisor(self.session).cancel_run_invocations(run.id, reason)
        await self._transition(
            incident,
            run,
            "cancelled",
            actor_id=actor_id,
            payload={"reason": reason},
        )

        # Mark any active WorkflowJobs as cancelled
        await self.session.execute(
            update(WorkflowJob)
            .where(
                WorkflowJob.incident_id == incident_id,
                WorkflowJob.status.in_(["queued", "claimed", "running"]),
            )
            .values(
                cancel_requested=True,
                status="cancelled",
                last_error=reason,
                finished_at=datetime.now(UTC),
            )
        )
        await self.session.commit()
        return {"incident_id": incident_id, "run_id": run.id, "status": "cancelled", "reason": reason}

    # ?? State Machine ?????????????????????????????????????????????????????????

    async def _transition(
        self,
        incident: Incident,
        run: IncidentRun,
        new_state: str,
        actor_id: str = "manager",
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Atomically transition to a new state with validation."""
        current = run.state
        if new_state not in VALID_TRANSITIONS.get(current, set()):
            raise ConflictError(f"Invalid transition: {current} ? {new_state}")

        run.state = new_state
        incident.status = new_state
        incident.current_stage = new_state

        if new_state in {"resolved", "reported"}:
            incident.resolved_at = datetime.now(UTC)
        if new_state in TERMINAL_STATES:
            run.finished_at = datetime.now(UTC)

        await self._emit_event(
            incident_id=incident.id,
            run_id=run.id,
            event_type=new_state,
            actor_type="system" if actor_id == "manager" else "human",
            actor_id=actor_id,
            payload=payload or {},
        )
        await self.session.flush()

    async def _emit_event(
        self,
        incident_id: str,
        run_id: str | None,
        event_type: str,
        actor_type: str,
        actor_id: str,
        payload: dict[str, Any],
    ) -> None:
        event = IncidentEvent(
            incident_id=incident_id,
            run_id=run_id,
            event_type=event_type,
            actor_type=actor_type,
            actor_id=actor_id,
            payload_json=json.dumps(payload),
        )
        self.session.add(event)

    async def _record_execution(
        self,
        run: IncidentRun,
        agent_type: str,
        status: str,
        input_revision: str,
        error_json: str | None = None,
        output_artifact_id: str | None = None,
        duration_ms: int = 0,
    ) -> AgentExecution:
        execution = AgentExecution(
            run_id=run.id,
            agent_type=agent_type,
            status=status,
            input_revision=input_revision,
            completed_at=datetime.now(UTC),
            duration_ms=duration_ms,
            error_json=error_json,
            output_artifact_id=output_artifact_id,
        )
        self.session.add(execution)
        await self.session.flush()
        return execution

    # ?? Workflow Stages ???????????????????????????????????????????????????????

    async def run_diagnosis_stage(
        self,
        incident_id: str,
        *,
        lease_owner: str | None = None,
        job_id: str | None = None,
        lease_generation: int | None = None,
    ) -> dict[str, Any]:
        """Stage 1: Run the trusted Diagnosis Agent or fail closed when unconfigured."""
        from ..diagnosis.worker import RegisteredDiagnosisAgent

        trusted_agent = self.registry.get(AgentType.DIAGNOSIS)
        if isinstance(trusted_agent, RegisteredDiagnosisAgent):
            from .diagnosis_supervisor import DiagnosisSupervisor

            return await DiagnosisSupervisor(self.session).execute_diagnosis(
                incident_id=incident_id,
                worker=trusted_agent.worker,
                lease_owner=lease_owner,
                job_id=job_id,
                lease_generation=lease_generation,
            )

        incident, run = await self._get_incident_and_run(incident_id)
        if run.state != "diagnosing":
            await self._transition(incident, run, "diagnosing")

        message = "Trusted Diagnosis worker is not configured; refusing the legacy or stub execution path."
        run.last_error = message
        await self._transition(
            incident,
            run,
            "manual_review",
            payload={"reason": message, "worker_configured": False},
        )
        await self.session.commit()
        return {"stage": "diagnosing", "status": "manual_review", "error": message}

    async def review_diagnosis(
        self,
        *,
        incident_id: str,
        diagnosis_id: str,
        run_id: str,
        repository_revision: str,
        diagnosis_sha256: str,
        decision: str,
        actor_id: str,
        actor_role: str,
        reason: str | None = None,
    ) -> DiagnosisReviewDecision:
        """Record a human review bound to the exact accepted diagnosis and gate Repair."""
        from sqlalchemy import select, update

        from ..diagnosis.repository import compute_diagnosis_result_sha256

        if decision not in {"approve", "reject", "request_review"}:
            raise ConflictError("Unsupported diagnosis review decision.")
        incident, run = await self._get_incident_and_run(incident_id)
        diagnosis = await self.session.scalar(
            select(Diagnosis).where(
                Diagnosis.id == diagnosis_id,
                Diagnosis.incident_id == incident_id,
                Diagnosis.run_id == run_id,
            )
        )
        if diagnosis is None:
            raise NotFoundError("Diagnosis")
        if run.id != run_id or incident.active_run_id != run_id:
            raise ConflictError("Diagnosis review must target the active incident run.")
        if diagnosis.repository_revision != repository_revision:
            raise ConflictError("Repository revision does not match the diagnosis provenance.")
        canonical_digest = compute_diagnosis_result_sha256(
            incident_id=diagnosis.incident_id,
            run_id=diagnosis.run_id,
            repository_revision=diagnosis.repository_revision or "",
            status=diagnosis.status,
            hypothesis=diagnosis.hypothesis,
            confidence_label=diagnosis.confidence_label,
            uncertainty=diagnosis.uncertainty,
            suggested_direction=diagnosis.suggested_direction,
            evidence=json.loads(diagnosis.evidence_json),
        )
        if (
            not diagnosis.result_sha256
            or diagnosis.result_sha256 != diagnosis_sha256
            or canonical_digest != diagnosis_sha256
        ):
            raise ConflictError("Diagnosis digest no longer matches the accepted result.")

        existing_final = await self.session.scalar(
            select(DiagnosisReviewDecision).where(
                DiagnosisReviewDecision.diagnosis_id == diagnosis_id,
                DiagnosisReviewDecision.is_final.is_(True),
            )
        )
        if existing_final is not None:
            raise ConflictError("A final human decision already exists for this diagnosis.")
        if run.state != "awaiting_diagnosis_review" or diagnosis.status != "completed":
            raise ConflictError("Only a completed diagnosis awaiting review can be decided.")
        revision = await self._verify_active_registered_revision(
            incident, base_revision=incident.repository_revision, serialize=True
        )
        provenance = await self.session.scalar(
            select(DiagnosisProvenance).where(DiagnosisProvenance.diagnosis_id == diagnosis.id)
        )
        repo = await self.session.get(Repository, incident.repository_id) if incident.repository_id else None
        if (
            revision is None
            or provenance is None
            or repo is None
            or provenance.repository_trust_generation != repo.trust_generation
            or provenance.revision_validation_id != revision.active_validation_id
            or provenance.revision_validation_epoch != revision.validation_epoch
        ):
            await self.session.rollback()
            raise ConflictError("Registered revision was revoked before Diagnosis review or its trust context changed.")
        is_final = decision in {"approve", "reject"}
        target_state = {
            "approve": "diagnosis_approved",
            "reject": "manual_review",
            "request_review": "awaiting_diagnosis_review",
        }[decision]
        now = datetime.now(UTC)
        run_values: dict[str, Any] = {"state": target_state}
        if decision == "reject":
            run_values["finished_at"] = now
        run_cas = await self.session.execute(
            update(IncidentRun)
            .where(
                IncidentRun.id == run_id,
                IncidentRun.incident_id == incident_id,
                IncidentRun.state == "awaiting_diagnosis_review",
                IncidentRun.finished_at.is_(None),
            )
            .values(**run_values)
        )
        incident_cas = await self.session.execute(
            update(Incident)
            .where(
                Incident.id == incident_id,
                Incident.active_run_id == run_id,
                Incident.status == "awaiting_diagnosis_review",
            )
            .values(status=target_state, current_stage=target_state, updated_at=now)
        )
        if run_cas.rowcount != 1 or incident_cas.rowcount != 1:
            await self.session.rollback()
            raise ConflictError("Diagnosis review lost a race with cancellation or a newer workflow run.")

        record = DiagnosisReviewDecision(
            incident_id=incident_id,
            run_id=run_id,
            diagnosis_id=diagnosis_id,
            repository_revision=repository_revision,
            diagnosis_sha256=diagnosis_sha256,
            repository_trust_generation=provenance.repository_trust_generation,
            revision_validation_id=provenance.revision_validation_id,
            revision_validation_epoch=provenance.revision_validation_epoch,
            decision=decision,
            actor_id=actor_id,
            actor_role=actor_role,
            reason=reason,
            is_final=is_final,
        )
        self.session.add(record)
        diagnosis.review_status = (
            "approved" if decision == "approve" else ("rejected" if decision == "reject" else "pending_review")
        )
        await self._emit_event(
            incident_id=incident_id,
            run_id=run_id,
            event_type="diagnosis_review_requested" if decision == "request_review" else target_state,
            actor_type="human",
            actor_id=actor_id,
            payload={
                "diagnosis_id": diagnosis_id,
                "review_id": record.id,
                "decision": decision,
                "reason": reason,
            },
        )
        await self.session.commit()
        await self.session.refresh(record)
        return record

    async def _approved_diagnosis_for_active_run(self, incident_id: str) -> tuple[Incident, IncidentRun, Diagnosis]:
        """Return only the digest-approved Diagnosis whose full scope matches the active run."""
        from sqlalchemy import select

        from ..diagnosis.repository import compute_diagnosis_result_sha256

        incident, run = await self._get_incident_and_run(incident_id)
        if run.id != incident.active_run_id or run.finished_at is not None:
            raise ConflictError("Repair requires the current active workflow run.")
        if run.state == "awaiting_diagnosis_review":
            from ..core.errors import DiagnosisApprovalRequiredError

            raise DiagnosisApprovalRequiredError()
        if run.state not in {"diagnosis_approved", "revision_requested"}:
            raise ConflictError("Repair is not eligible in the current workflow state.")
        approval = await self.session.scalar(
            select(DiagnosisReviewDecision).where(
                DiagnosisReviewDecision.incident_id == incident_id,
                DiagnosisReviewDecision.run_id == run.id,
                DiagnosisReviewDecision.decision == "approve",
                DiagnosisReviewDecision.is_final.is_(True),
            )
        )
        diagnosis = (
            await self.session.scalar(
                select(Diagnosis).where(
                    Diagnosis.id == approval.diagnosis_id,
                    Diagnosis.incident_id == incident_id,
                    Diagnosis.run_id == run.id,
                )
            )
            if approval is not None
            else None
        )
        if diagnosis is None or diagnosis.review_status != "approved" or diagnosis.status != "completed":
            from ..core.errors import DiagnosisApprovalRequiredError

            raise DiagnosisApprovalRequiredError()

        provenance = await self.session.scalar(
            select(DiagnosisProvenance).where(
                DiagnosisProvenance.diagnosis_id == diagnosis.id,
                DiagnosisProvenance.run_id == run.id,
                DiagnosisProvenance.incident_id == incident.id,
                DiagnosisProvenance.application_id == incident.application_id,
                DiagnosisProvenance.repository_id == diagnosis.repository_id,
                DiagnosisProvenance.revision_id == diagnosis.revision_id,
                DiagnosisProvenance.repository_revision == incident.repository_revision,
                DiagnosisProvenance.snapshot_id == diagnosis.snapshot_id,
                DiagnosisProvenance.result_sha256 == diagnosis.result_sha256,
            )
        )
        invocation = await self.session.scalar(
            select(DiagnosisInvocation).where(
                DiagnosisInvocation.invocation_id == diagnosis.invocation_id,
                DiagnosisInvocation.run_id == run.id,
                DiagnosisInvocation.incident_id == incident.id,
                DiagnosisInvocation.application_id == incident.application_id,
                DiagnosisInvocation.repository_id == diagnosis.repository_id,
                DiagnosisInvocation.revision_id == diagnosis.revision_id,
                DiagnosisInvocation.repository_revision == diagnosis.repository_revision,
                DiagnosisInvocation.snapshot_id == diagnosis.snapshot_id,
                DiagnosisInvocation.status == "accepted",
                DiagnosisInvocation.cancel_requested.is_(False),
                DiagnosisInvocation.superseded_by_invocation_id.is_(None),
                DiagnosisInvocation.accepted_diagnosis_id == diagnosis.id,
            )
        )
        current_revision = await self._verify_active_registered_revision(
            incident, base_revision=incident.repository_revision
        )
        current_repo = await self.session.get(Repository, incident.repository_id) if incident.repository_id else None
        canonical_digest = compute_diagnosis_result_sha256(
            incident_id=diagnosis.incident_id,
            run_id=diagnosis.run_id,
            repository_revision=diagnosis.repository_revision or "",
            status=diagnosis.status,
            hypothesis=diagnosis.hypothesis,
            confidence_label=diagnosis.confidence_label,
            uncertainty=diagnosis.uncertainty,
            suggested_direction=diagnosis.suggested_direction,
            evidence=json.loads(diagnosis.evidence_json),
        )
        snapshot_matches = incident.snapshot_id is None or diagnosis.snapshot_id == incident.snapshot_id
        if (
            approval is None
            or approval.diagnosis_id != diagnosis.id
            or approval.repository_revision != diagnosis.repository_revision
            or approval.diagnosis_sha256 != diagnosis.result_sha256
            or provenance is None
            or invocation is None
            or current_revision is None
            or current_repo is None
            or approval.repository_trust_generation != current_repo.trust_generation
            or approval.revision_validation_id != current_revision.active_validation_id
            or approval.revision_validation_epoch != current_revision.validation_epoch
            or provenance.repository_trust_generation != current_repo.trust_generation
            or provenance.revision_validation_id != current_revision.active_validation_id
            or provenance.revision_validation_epoch != current_revision.validation_epoch
            or invocation.repository_trust_generation != current_repo.trust_generation
            or invocation.revision_validation_id != current_revision.active_validation_id
            or invocation.revision_validation_epoch != current_revision.validation_epoch
            or not snapshot_matches
            or diagnosis.application_id != incident.application_id
            or diagnosis.repository_revision != incident.repository_revision
            or not diagnosis.result_sha256
            or canonical_digest != diagnosis.result_sha256
            or diagnosis.invocation_id is None
        ):
            raise ConflictError("Diagnosis approval scope, provenance, or canonical digest is no longer valid.")
        return incident, run, diagnosis

    async def _verify_active_registered_revision(
        self,
        incident: Incident,
        *,
        base_revision: str | None = None,
        candidate: PatchCandidate | None = None,
        serialize: bool = False,
    ) -> RegisteredRevision | None:
        """Verify that any registered revision/snapshot bound to the incident/candidate is active."""
        from sqlalchemy import select, update

        expected_rev = base_revision or incident.repository_revision
        if not incident.repository_id or not incident.revision_id or not incident.snapshot_id:
            return None
        reg = await self.session.scalar(
            select(RegisteredRevision)
            .join(Repository, Repository.id == RegisteredRevision.repository_id)
            .where(
                RegisteredRevision.id == incident.revision_id,
                RegisteredRevision.application_id == incident.application_id,
                RegisteredRevision.repository_id == incident.repository_id,
                RegisteredRevision.snapshot_id == incident.snapshot_id,
                RegisteredRevision.repository_revision == expected_rev,
                RegisteredRevision.status == "active",
                RegisteredRevision.active_validation_id.is_not(None),
                RegisteredRevision.validation_epoch.is_not(None),
                Repository.application_id == incident.application_id,
                Repository.status == "active",
                Repository.trust_status == "active",
                Repository.trust_generation.is_not(None),
                RegisteredRevision.validation_trust_generation == Repository.trust_generation,
            )
            .execution_options(populate_existing=True)
        )
        if reg is None:
            return None
        repo = await self.session.scalar(
            select(Repository).where(Repository.id == incident.repository_id).execution_options(populate_existing=True)
        )
        if repo is None or repo.trust_generation is None:
            return None
        if candidate is not None and (
            candidate.revision_id != reg.id
            or candidate.snapshot_id != reg.snapshot_id
            or candidate.repository_id != repo.id
            or candidate.repository_trust_generation != repo.trust_generation
            or candidate.revision_validation_id != reg.active_validation_id
            or candidate.revision_validation_epoch != reg.validation_epoch
            or candidate.testing_run_id is None
        ):
            return None

        if not serialize:
            return reg

        # No-op conditional writes establish a common serialization point with revoke/reactivate.
        repo_cas = await self.session.execute(
            update(Repository)
            .where(
                Repository.id == repo.id,
                Repository.trust_status == "active",
                Repository.trust_generation == repo.trust_generation,
            )
            .values(updated_at=Repository.updated_at)
        )
        revision_cas = await self.session.execute(
            update(RegisteredRevision)
            .where(
                RegisteredRevision.id == reg.id,
                RegisteredRevision.status == "active",
                RegisteredRevision.active_validation_id == reg.active_validation_id,
                RegisteredRevision.validation_epoch == reg.validation_epoch,
                RegisteredRevision.validation_trust_generation == repo.trust_generation,
            )
            .values(status=RegisteredRevision.status)
        )
        return reg if repo_cas.rowcount == 1 and revision_cas.rowcount == 1 else None

    def _requires_registered_revision(self, incident: Incident, candidate: PatchCandidate | None = None) -> bool:
        return True

    async def _verify_job_lease(
        self,
        *,
        job_id: str | None,
        lease_owner: str | None,
        lease_generation: int | None,
        now: datetime,
    ) -> WorkflowJob | None:
        """Fail closed when a dispatcher job is supplied with missing, expired, or superseded lease."""
        from sqlalchemy import select

        if job_id is None:
            return None
        if lease_owner is None or lease_generation is None:
            raise ConflictError("Dispatcher lease_owner and lease_generation are required when job_id is supplied.")
        job = await self.session.scalar(select(WorkflowJob).where(WorkflowJob.id == job_id))
        if (
            job is None
            or job.cancel_requested
            or job.status not in ("claimed", "running")
            or job.worker_id != lease_owner
            or job.lease_generation != lease_generation
            or job.lease_expires_at is None
            or _ensure_aware_utc(job.lease_expires_at) <= now
        ):
            raise ConflictError("WorkflowJob lease lost, expired, superseded, or cancelled.")
        return job

    async def _fence_repair_result(
        self,
        *,
        incident_id: str,
        run_id: str,
        job_id: str | None,
        lease_owner: str | None,
        lease_generation: int | None,
        now: datetime,
    ) -> None:
        """Lock and revalidate the worker lease and active Repair run in the result transaction."""
        from sqlalchemy import update

        if job_id is not None:
            if lease_owner is None or lease_generation is None:
                raise ConflictError("Dispatcher lease credentials are required to accept a Repair result.")
            lease_cas = await self.session.execute(
                update(WorkflowJob)
                .where(
                    WorkflowJob.id == job_id,
                    WorkflowJob.incident_id == incident_id,
                    WorkflowJob.run_id == run_id,
                    WorkflowJob.worker_id == lease_owner,
                    WorkflowJob.lease_generation == lease_generation,
                    WorkflowJob.status.in_(["claimed", "running"]),
                    WorkflowJob.cancel_requested.is_(False),
                    WorkflowJob.lease_expires_at.is_not(None),
                    WorkflowJob.lease_expires_at > now,
                )
                .values(updated_at=WorkflowJob.updated_at)
            )
            if lease_cas.rowcount != 1:
                await self.session.rollback()
                raise ConflictError(
                    "WorkflowJob lease lost, expired, superseded, or cancelled before Repair acceptance."
                )

        run_cas = await self.session.execute(
            update(IncidentRun)
            .where(
                IncidentRun.id == run_id,
                IncidentRun.incident_id == incident_id,
                IncidentRun.state == "generating_patch",
                IncidentRun.finished_at.is_(None),
            )
            .values(state="generating_patch")
        )
        incident_cas = await self.session.execute(
            update(Incident)
            .where(
                Incident.id == incident_id,
                Incident.active_run_id == run_id,
                Incident.status == "generating_patch",
            )
            .values(status="generating_patch", current_stage="generating_patch", updated_at=now)
        )
        if run_cas.rowcount != 1 or incident_cas.rowcount != 1:
            await self.session.rollback()
            raise ConflictError("Repair result belongs to a superseded, cancelled, or changed workflow run.")

    async def _preserve_rejected_testing_audit(
        self,
        *,
        incident_id: str,
        run_id: str,
        candidate_id: str,
        patch_hash: str,
        reason: str,
        job_id: str | None,
        lease_owner: str | None,
        lease_generation: int | None,
        invocation_id: str,
        attempt: int,
    ) -> None:
        """Record the rejection without creating candidate validation evidence."""
        self.session.add(
            IncidentEvent(
                incident_id=incident_id,
                run_id=run_id,
                event_type="testing_result_rejected",
                actor_type="system",
                actor_id=lease_owner or "manager",
                payload_json=json.dumps(
                    {
                        "candidate_id": candidate_id,
                        "patch_hash": patch_hash,
                        "reason": reason,
                        "job_id": job_id,
                        "lease_owner": lease_owner,
                        "lease_generation": lease_generation,
                        "invocation_id": invocation_id,
                        "attempt": attempt,
                    }
                ),
            )
        )
        await self.session.commit()

    async def _is_verified_repair_candidate(self, candidate: PatchCandidate) -> bool:
        artifact = await self.session.get(Artifact, candidate.diff_artifact_id) if candidate.diff_artifact_id else None
        return artifact is not None and artifact.kind == "diff" and artifact.is_immutable

    @staticmethod
    def _repair_candidate_identity(candidate: PatchCandidate, application_id: str) -> dict[str, Any]:
        return {
            "candidate_id": candidate.id,
            "application_id": application_id,
            "artifact_id": candidate.diff_artifact_id,
            "base_revision": candidate.base_revision,
            "revision_id": candidate.revision_id,
            "snapshot_id": candidate.snapshot_id,
            "repository_id": candidate.repository_id,
            "repository_trust_generation": candidate.repository_trust_generation,
            "revision_validation_id": candidate.revision_validation_id,
            "revision_validation_epoch": candidate.revision_validation_epoch,
            "workflow_run_id": candidate.run_id,
            "testing_run_id": candidate.testing_run_id,
            "patch_hash": candidate.patch_hash,
            "changed_files_json": candidate.changed_files_json,
        }

    async def _check_repair_candidate_provenance(
        self, candidate: PatchCandidate, incident: Incident, run: IncidentRun
    ) -> bool:
        """Distinguish legacy candidates and verify Repair's durable identity."""
        from sqlalchemy import select

        artifact = (
            await self.session.get(Artifact, candidate.diff_artifact_id, populate_existing=True)
            if candidate.diff_artifact_id
            else None
        )
        diff_bytes = candidate.diff_content.encode("utf-8")
        exact_hash = digest(diff_bytes)
        error = ConflictError("Repair candidate provenance is missing or inconsistent.")
        records = await self.session.scalars(
            select(IncidentEvent.payload_json).where(
                IncidentEvent.incident_id == incident.id,
                IncidentEvent.run_id == run.id,
                IncidentEvent.event_type == "validating",
                IncidentEvent.actor_type == "system",
            )
        )
        expected = self._repair_candidate_identity(candidate, incident.application_id)
        identities = []
        for record in records:
            try:
                payload = json.loads(record)
            except (TypeError, ValueError) as exc:
                raise error from exc
            if (
                isinstance(payload, dict)
                and payload.get("candidate_id") == candidate.id
                and "repair_provenance" in payload
            ):
                identities.append(payload["repair_provenance"])

        legacy_hash = compute_patch_hash(candidate.diff_content)
        legacy_key = f"diff_{incident.id}_v{candidate.version}"
        repair_key = f"{_REPAIR_DIFF_STORAGE_PREFIX}{incident.id}_v{candidate.version}"
        is_repair = (
            bool(identities)
            or candidate.id.startswith("repair_")  # Pre-fix integration records.
            or (artifact is not None and (artifact.is_immutable or artifact.storage_key == repair_key))
            or (candidate.patch_hash == exact_hash and exact_hash != legacy_hash)
        )
        if (
            artifact is None
            or artifact.kind != "diff"
            or artifact.content != candidate.diff_content
            or artifact.size_bytes != len(diff_bytes)
        ):
            raise error
        if not is_repair:
            if (
                artifact.storage_key != legacy_key
                or candidate.patch_hash != legacy_hash
                or artifact.sha256 != legacy_hash
            ):
                raise error
            return False
        if (
            identities != [expected]
            or candidate.run_id != run.id
            or candidate.base_revision != incident.repository_revision
            or not artifact.is_immutable
            or artifact.storage_key != repair_key
            or artifact.sha256 != exact_hash
            or candidate.patch_hash != exact_hash
        ):
            raise error
        return True

    async def _prepare_repair_input(
        self,
        agent: RegisteredRepairAgent,
        scope: RepairSnapshotScope,
        diagnosis: Diagnosis,
        attempts: list[PatchCandidate],
    ) -> dict[str, Any]:
        from sqlalchemy import select

        from ..diagnosis.repository import compute_diagnosis_result_sha256

        evidence = json.loads(diagnosis.evidence_json)
        data = DiagnosisInfo.model_validate(
            {
                "incident_id": diagnosis.incident_id,
                "run_id": diagnosis.run_id,
                "status": diagnosis.status,
                "hypothesis": diagnosis.hypothesis,
                "confidence_label": diagnosis.confidence_label,
                "uncertainty": diagnosis.uncertainty,
                "suggested_direction": diagnosis.suggested_direction,
                "evidence": evidence,
            }
        )
        approved_hash = compute_diagnosis_result_sha256(
            **data.model_dump(exclude={"evidence"}),
            repository_revision=scope.repository_revision,
            evidence=evidence,
        )
        if (
            data.status != "completed"
            or not data.evidence
            or (
                diagnosis.application_id,
                diagnosis.repository_id,
                diagnosis.revision_id,
                diagnosis.repository_revision,
                diagnosis.snapshot_id,
                diagnosis.result_sha256,
            )
            != (
                scope.application_id,
                scope.repository_id,
                scope.revision_id,
                scope.repository_revision,
                scope.snapshot_id,
                approved_hash,
            )
        ):
            raise SnapshotError("Diagnosis does not match the approved snapshot")
        approval = await self.session.scalar(
            select(DiagnosisReviewDecision.id).where(
                DiagnosisReviewDecision.diagnosis_id == diagnosis.id,
                DiagnosisReviewDecision.incident_id == scope.incident_id,
                DiagnosisReviewDecision.run_id == scope.run_id,
                DiagnosisReviewDecision.repository_revision == scope.repository_revision,
                DiagnosisReviewDecision.diagnosis_sha256 == approved_hash,
                DiagnosisReviewDecision.is_final.is_(True),
                DiagnosisReviewDecision.decision == "approve",
            )
        )
        if approval is None:
            raise SnapshotError("Exact diagnosis approval required")

        feedback = None
        if attempts:
            prior = max(attempts, key=lambda candidate: candidate.version)
            incident, run = await self._get_incident_and_run(scope.incident_id)
            if (
                run.id != scope.run_id
                or not await self._check_repair_candidate_provenance(prior, incident, run)
                or await self._verify_active_registered_revision(
                    incident, base_revision=prior.base_revision, candidate=prior
                )
                is None
            ):
                raise SnapshotError("Retry requires current trusted Repair provenance")
            validation = await self.session.scalar(
                select(ValidationResult)
                .where(ValidationResult.candidate_id == prior.id)
                .order_by(ValidationResult.created_at.desc(), ValidationResult.id.desc())
                .limit(1)
            )
            if (
                prior.status != "failed"
                or prior.base_revision != scope.repository_revision
                or not await self._is_verified_repair_candidate(prior)
                or digest(prior.diff_content.encode("utf-8")) != prior.patch_hash
                or validation is None
                or validation.status != "failed"
                or validation.patch_hash != prior.patch_hash
                or validation.testing_run_id != prior.testing_run_id
                or validation.workflow_run_id != prior.run_id
                or validation.repository_id != prior.repository_id
                or validation.repository_trust_generation != prior.repository_trust_generation
                or validation.revision_id != prior.revision_id
                or validation.snapshot_id != prior.snapshot_id
                or validation.revision_validation_id != prior.revision_validation_id
                or validation.revision_validation_epoch != prior.revision_validation_epoch
                or not validation.is_final_attempt
            ):
                raise SnapshotError("Retry requires matching failed Testing feedback")

            # Forward structured outcomes only. Raw test evidence can contain secrets.
            raw_checks = json.loads(validation.checks_json)
            # Prioritize failed checks when the bounded handoff drops records.
            selected = sorted(enumerate(raw_checks, 1), key=lambda item: item[1]["status"] != "failed")[:4]
            checks = [
                {
                    "name": f"check_{index}",
                    "status": "not_run" if check["status"] == "skipped" else check["status"],
                    "exit_code": check["exit_code"],
                    "evidence": "",
                }
                for index, check in selected
            ]
            if not any(check["status"] == "failed" for check in checks):
                raise SnapshotError("Retry requires a recorded failed check")
            feedback = TestingFeedback(
                candidate_id=prior.id,
                patch_hash=prior.patch_hash,
                base_revision=prior.base_revision,
                status="failed",
                checks=checks,
            )

        source_context, snapshot = await read_repair_snapshot(self.session, scope, agent.snapshot_policy)
        request = RepairRequest(
            application_id=scope.application_id,
            incident_id=scope.incident_id,
            run_id=scope.run_id,
            diagnosis=data,
            source_context=source_context,
            revision_attempt=len(attempts),
            testing_feedback=feedback,
        )
        return {"repair_request": request, "repair_snapshot": snapshot}

    async def run_repair_stage(
        self,
        incident_id: str,
        *,
        lease_owner: str | None = None,
        job_id: str | None = None,
        lease_generation: int | None = None,
    ) -> dict[str, Any]:
        """Stage 2: Run the Repair Agent with timeout, hash verification, and diff validation."""
        import asyncio

        from sqlalchemy import select, update

        await self._verify_job_lease(
            job_id=job_id,
            lease_owner=lease_owner,
            lease_generation=lease_generation,
            now=datetime.now(UTC),
        )
        incident, run, latest_diag = await self._approved_diagnosis_for_active_run(incident_id)
        reg = await self._verify_active_registered_revision(incident, base_revision=incident.repository_revision)
        if reg is None:
            await self._transition(
                incident,
                run,
                "manual_review",
                payload={"reason": "Registered source revision or snapshot is revoked or invalid."},
            )
            await self.session.commit()
            return {
                "stage": "generating_patch",
                "status": "manual_review",
                "error": "Registered source revision or snapshot is revoked or invalid.",
            }
        repo = await self.session.get(Repository, reg.repository_id)
        if (
            repo is None
            or repo.trust_generation is None
            or reg.active_validation_id is None
            or reg.validation_epoch is None
        ):
            raise ConflictError("Manager trust context is incomplete before Repair dispatch.")
        trust_context = {
            "application_id": reg.application_id,
            "repository_id": reg.repository_id,
            "repository_trust_generation": repo.trust_generation,
            "revision_id": reg.id,
            "repository_revision": reg.repository_revision,
            "snapshot_id": reg.snapshot_id,
            "revision_validation_id": reg.active_validation_id,
            "revision_validation_epoch": reg.validation_epoch,
        }
        expected_state = run.state
        dispatch_time = datetime.now(UTC)
        if job_id is not None:
            if lease_owner is None or lease_generation is None:
                raise ConflictError("Dispatcher lease credentials are required to start Repair.")
            dispatch_lease = await self.session.execute(
                update(WorkflowJob)
                .where(
                    WorkflowJob.id == job_id,
                    WorkflowJob.incident_id == incident_id,
                    WorkflowJob.run_id == run.id,
                    WorkflowJob.worker_id == lease_owner,
                    WorkflowJob.lease_generation == lease_generation,
                    WorkflowJob.status.in_(["claimed", "running"]),
                    WorkflowJob.cancel_requested.is_(False),
                    WorkflowJob.lease_expires_at.is_not(None),
                    WorkflowJob.lease_expires_at > dispatch_time,
                )
                .values(updated_at=WorkflowJob.updated_at)
            )
            if dispatch_lease.rowcount != 1:
                await self.session.rollback()
                raise ConflictError("WorkflowJob lease lost, expired, superseded, or cancelled before Repair dispatch.")
        run_cas = await self.session.execute(
            update(IncidentRun)
            .where(
                IncidentRun.id == run.id,
                IncidentRun.incident_id == incident.id,
                IncidentRun.state == expected_state,
                IncidentRun.state.in_(["diagnosis_approved", "revision_requested"]),
                IncidentRun.finished_at.is_(None),
            )
            .values(state="generating_patch")
        )
        incident_cas = await self.session.execute(
            update(Incident)
            .where(
                Incident.id == incident.id,
                Incident.active_run_id == run.id,
                Incident.status == expected_state,
            )
            .values(status="generating_patch", current_stage="generating_patch", updated_at=dispatch_time)
        )
        if run_cas.rowcount != 1 or incident_cas.rowcount != 1:
            await self.session.rollback()
            raise ConflictError("Repair dispatch lost a race with cancellation or another dispatcher.")
        run.state = incident.status = incident.current_stage = "generating_patch"
        await self._emit_event(
            incident_id=incident.id,
            run_id=run.id,
            event_type="generating_patch",
            actor_type="system",
            actor_id="manager",
            payload={"diagnosis_id": latest_diag.id, "repair_dispatch": True},
        )
        await self.session.commit()

        # Check retry limit
        all_candidates = (
            await self.session.scalars(select(PatchCandidate).where(PatchCandidate.incident_id == incident_id))
        ).all()

        from ..core.config import get_settings

        settings = get_settings()
        agent = self.registry.get(AgentType.REPAIR)
        real_repair = isinstance(agent, RegisteredRepairAgent)
        attempts = (
            [candidate for candidate in all_candidates if candidate.run_id == run.id] if real_repair else all_candidates
        )
        if len(attempts) >= settings.max_candidate_revisions:
            await self._transition(
                incident,
                run,
                "unresolved",
                payload={"reason": f"Max {settings.max_candidate_revisions} candidate revisions reached."},
            )
            await self.session.commit()
            return {"stage": "generating_patch", "status": "unresolved", "reason": "Max retries reached."}

        diag_context: dict[str, Any] = {}
        if latest_diag:
            diag_context = {
                "hypothesis": latest_diag.hypothesis,
                "suggested_direction": latest_diag.suggested_direction,
                "evidence": json.loads(latest_diag.evidence_json),
            }

        run_id = run.id
        repair_invocation_id = f"repair_{uuid.uuid4().hex[:16]}"
        candidate_id = f"cand_{uuid.uuid4().hex[:16]}"
        testing_run_id = f"test_{uuid.uuid4().hex[:16]}"
        start = datetime.now(UTC)
        inp = AgentInput(
            incident_id=incident_id,
            run_id=run.id,
            repository_revision=incident.repository_revision,
            extra={
                "error_type": incident.error_type,
                "error_message": incident.message,
                "diagnosis": diag_context,
                "attempt": len(attempts) + 1,
                "accepted_diagnosis_id": latest_diag.id,
                "diagnosis_sha256": latest_diag.result_sha256,
                "candidate_id": candidate_id,
                "repair_invocation_id": repair_invocation_id,
                "incident_id": incident.id,
                "workflow_run_id": run.id,
                "testing_run_id": testing_run_id,
                "trust_context": dict(trust_context),
            },
        )
        timed_out = False
        scope = None
        try:
            if real_repair:
                scope = RepairSnapshotScope.from_incident(incident, run_id)
                from ..trust.contracts import TrustContextDTO

                issued_context = TrustContextDTO.model_validate(trust_context)
                inp.extra.update(await self._prepare_repair_input(agent, scope, latest_diag, attempts))
                # Keep the authoritative context and snapshot outside agent-produced data.
                trusted_request = inp.extra["repair_request"]
                trusted_snapshot = inp.extra["repair_snapshot"]
                if (
                    scope.application_id,
                    scope.repository_id,
                    scope.revision_id,
                    scope.repository_revision,
                    scope.snapshot_id,
                ) != (
                    issued_context.application_id,
                    issued_context.repository_id,
                    issued_context.revision_id,
                    issued_context.repository_revision,
                    issued_context.snapshot_id,
                ):
                    raise SnapshotError("Repair snapshot scope differs from issued trust.")
                current_revision = await self._verify_active_registered_revision(incident)
                current_repository = await self.session.get(
                    Repository, issued_context.repository_id, populate_existing=True
                )
                if current_revision is None or current_repository is None:
                    raise SnapshotError("Repair trust context expired during snapshot preparation.")
                if (
                    self._repository_trust_service()._trust_context(current_revision, current_repository)
                    != issued_context
                ):
                    raise SnapshotError("Repair trust context changed during snapshot preparation.")
                inp.extra["repair_snapshot_trust"] = issued_context
                inp.extra["repair_snapshot_scope"] = scope
                trusted_sources = verified_sources(trusted_request, trusted_snapshot)
            elif latest_diag.invocation_id and getattr(agent, "is_stub", False):
                raise SnapshotError("Trusted Diagnosis requires configured Repair.")
            await self.session.commit()
            output: AgentOutput = await asyncio.wait_for(
                agent.execute(inp),
                timeout=float(agent.timeout_seconds),
            )
        except TimeoutError:
            timed_out = True
            output = AgentOutput(
                success=False,
                error=f"Repair Agent timed out after {agent.timeout_seconds} seconds.",
            )
        except Exception:
            output = AgentOutput(success=False, error="Repair input or execution could not be verified.")

        duration_ms = int((datetime.now(UTC) - start).total_seconds() * 1000)
        incident = await self.session.scalar(
            select(Incident).where(Incident.id == incident_id).execution_options(populate_existing=True)
        )
        run = await self.session.scalar(
            select(IncidentRun).where(IncidentRun.id == run_id).execution_options(populate_existing=True)
        )

        if not output.success or not isinstance(output.data, dict):
            err_msg = output.error or "Repair Agent returned invalid output."
            await self._fence_repair_result(
                incident_id=incident_id,
                run_id=run_id,
                job_id=job_id,
                lease_owner=lease_owner,
                lease_generation=lease_generation,
                now=datetime.now(UTC),
            )
            run.last_error = err_msg
            await self._record_execution(
                run,
                "repair",
                "error",
                incident.repository_revision,
                error_json=json.dumps({"error": err_msg, "timed_out": timed_out}),
                duration_ms=duration_ms,
            )
            await self._transition(
                incident,
                run,
                "timed_out" if timed_out else "manual_review",
                payload={"reason": f"Repair agent error: {err_msg}"},
            )
            await self.session.commit()
            return {
                "stage": "generating_patch",
                "status": "timed_out" if timed_out else "manual_review",
                "error": err_msg,
            }

        data = output.data
        validation_errors: list[str] = []
        if data.get("repair_invocation_id") != repair_invocation_id:
            validation_errors.append("Repair invocation ID does not match the Manager reservation.")
        if data.get("incident_id") != incident_id or data.get("workflow_run_id") != run_id:
            validation_errors.append("Repair incident or workflow run does not match Manager state.")
        try:
            from ..trust.contracts import RepairCandidateDTO

            RepairCandidateDTO.model_validate(data)
        except Exception:
            validation_errors.append("Repair candidate does not satisfy the strict shared contract.")

        if data.get("candidate_id") != candidate_id:
            validation_errors.append("Repair candidate_id does not match the Manager reservation.")
        if data.get("testing_run_id") != testing_run_id:
            validation_errors.append("Repair testing_run_id does not match the Manager reservation.")
        if data.get("trust_context") != trust_context:
            validation_errors.append("Repair trust_context does not match the Manager-issued context.")
        if data.get("diff_artifact_id") is not None:
            validation_errors.append("Repair diff artifact identity is allocated only by Manager.")

        diff_text = data.get("diff", "")
        if not isinstance(diff_text, str) or not diff_text.strip():
            validation_errors.append("Repair Agent returned an empty diff.")
        elif not real_repair:
            has_hunk = any(line.startswith("@@ ") for line in diff_text.splitlines())
            has_change = any(
                (line.startswith("+") and not line.startswith("+++"))
                or (line.startswith("-") and not line.startswith("---"))
                for line in diff_text.splitlines()
            )
            if not has_hunk or not has_change:
                validation_errors.append("Repair Agent returned a malformed unified diff (missing hunks or changes).")

        base_revision = str(data.get("base_revision") or "").strip()
        if not base_revision:
            validation_errors.append("Repair Agent omitted base_revision.")
        elif base_revision != incident.repository_revision:
            validation_errors.append(
                f"Repair base_revision '{base_revision}' does not match incident revision '{incident.repository_revision}'."
            )

        changed_files = data.get("changed_files")
        if not isinstance(changed_files, list) or not changed_files:
            validation_errors.append("Repair Agent must return a non-empty changed_files list.")
            changed_files = []
        else:
            for cf in changed_files:
                if not _is_safe_relative_path(cf):
                    validation_errors.append(f"Unsafe or invalid changed_file path '{cf}'.")

        supplied_hash = str(data.get("patch_hash") or "").strip()
        if real_repair:
            computed_hash = digest(diff_text.encode("utf-8")) if isinstance(diff_text, str) else ""
            if not computed_hash or supplied_hash != computed_hash:
                validation_errors.append("Repair exact patch identity is missing.")
            else:
                try:
                    verified_paths = validate_patch(diff_text.encode("utf-8"), trusted_sources)
                    if tuple(changed_files) != verified_paths:
                        raise ValueError("Changed files mismatch")
                except ValueError:
                    validation_errors.append("Repair patch failed independent trusted-source verification.")
        else:
            computed_hash = compute_patch_hash(diff_text) if isinstance(diff_text, str) and diff_text.strip() else ""
        if not real_repair and supplied_hash and computed_hash:
            import hashlib

            raw_hash = "sha256:" + hashlib.sha256(diff_text.encode("utf-8")).hexdigest()
            if supplied_hash != computed_hash and supplied_hash != raw_hash:
                validation_errors.append(
                    f"Supplied patch_hash '{supplied_hash}' does not match computed hash '{computed_hash}'."
                )

        if not real_repair and isinstance(diff_text, str) and diff_text.strip() and not validation_errors:
            diff_files = extract_diff_files(diff_text)
            for df in diff_files:
                if not _is_safe_relative_path(df):
                    validation_errors.append(f"Unsafe path '{df}' found in diff headers.")
            if diff_files and set(diff_files) != set(changed_files):
                validation_errors.append(f"Diff file headers {diff_files} do not match changed_files {changed_files}.")
            sections = split_diff_by_file(diff_text)
            for cf in changed_files:
                if cf not in sections and "__single__" not in sections:
                    validation_errors.append(f"Missing diff hunks for changed file '{cf}'.")

        if validation_errors:
            err_summary = "; ".join(validation_errors)
            await self._fence_repair_result(
                incident_id=incident_id,
                run_id=run_id,
                job_id=job_id,
                lease_owner=lease_owner,
                lease_generation=lease_generation,
                now=datetime.now(UTC),
            )
            run.last_error = err_summary
            await self._record_execution(
                run,
                "repair",
                "error",
                incident.repository_revision,
                error_json=json.dumps({"errors": validation_errors}),
                duration_ms=duration_ms,
            )
            await self._transition(
                incident, run, "manual_review", payload={"reason": f"Repair validation failed: {err_summary}"}
            )
            await self.session.commit()
            return {"stage": "generating_patch", "status": "manual_review", "error": err_summary}

        version = max((candidate.version for candidate in all_candidates), default=0) + 1

        await self._fence_repair_result(
            incident_id=incident_id,
            run_id=run.id,
            job_id=job_id,
            lease_owner=lease_owner,
            lease_generation=lease_generation,
            now=datetime.now(UTC),
        )
        await self.session.refresh(incident)
        if real_repair and scope != RepairSnapshotScope.from_incident(incident, run_id):
            await self.session.rollback()
            raise ConflictError("Repair source scope changed before acceptance.")
        if self._requires_registered_revision(incident):
            reg = await self._verify_active_registered_revision(incident, base_revision=base_revision, serialize=True)
            current_repo = await self.session.scalar(
                select(Repository)
                .where(Repository.id == incident.repository_id)
                .execution_options(populate_existing=True)
            )
            trust_context_changed = (
                reg is None
                or current_repo is None
                or current_repo.trust_generation != trust_context["repository_trust_generation"]
                or reg.application_id != trust_context["application_id"]
                or reg.repository_id != trust_context["repository_id"]
                or reg.repository_revision != trust_context["repository_revision"]
                or reg.id != trust_context["revision_id"]
                or reg.snapshot_id != trust_context["snapshot_id"]
                or reg.active_validation_id != trust_context["revision_validation_id"]
                or reg.validation_epoch != trust_context["revision_validation_epoch"]
                or reg.validation_trust_generation != trust_context["repository_trust_generation"]
            )
            if trust_context_changed:
                reason = "Repository or revision trust context changed during Repair execution."
                await self._transition(
                    incident,
                    run,
                    "manual_review",
                    payload={"reason": reason},
                )
                await self.session.commit()
                return {
                    "stage": "generating_patch",
                    "status": "manual_review",
                    "error": reason,
                }

        # Persist diff evidence only after Manager confirms the issued trust context is still current.
        diff_artifact = Artifact(
            kind="diff",
            storage_key=f"{_REPAIR_DIFF_STORAGE_PREFIX if real_repair else 'diff_'}{incident_id}_v{version}",
            sha256=computed_hash,
            content_type="text/plain",
            size_bytes=len(diff_text.encode("utf-8")),
            content=diff_text,
            is_immutable=real_repair,
        )
        self.session.add(diff_artifact)
        await self.session.flush()

        candidate = PatchCandidate(
            id=candidate_id,
            incident_id=incident_id,
            run_id=run.id,
            version=version,
            base_revision=base_revision,
            revision_id=incident.revision_id,
            snapshot_id=incident.snapshot_id,
            repository_id=reg.repository_id,
            repository_trust_generation=trust_context["repository_trust_generation"],
            revision_validation_id=reg.active_validation_id,
            revision_validation_epoch=reg.validation_epoch,
            testing_run_id=testing_run_id,
            patch_hash=computed_hash,
            diff_artifact_id=diff_artifact.id,
            diff_content=diff_text,
            changed_files_json=json.dumps(changed_files),
            rationale=str(data.get("rationale", "")),
            status="proposed",
        )
        self.session.add(candidate)
        await self.session.flush()

        await self._record_execution(
            run,
            "repair",
            "completed",
            incident.repository_revision,
            output_artifact_id=diff_artifact.id,
            duration_ms=duration_ms,
        )
        payload: dict[str, Any] = {"candidate_id": candidate.id, "version": version, "patch_hash": computed_hash}
        if real_repair:
            payload["repair_provenance"] = self._repair_candidate_identity(candidate, incident.application_id)
            payload["repair_dispatch"] = {
                "repair_invocation_id": repair_invocation_id,
                "accepted_diagnosis_id": latest_diag.id,
                "diagnosis_sha256": latest_diag.result_sha256,
                "trust_context": trust_context,
            }
        await self._transition(incident, run, "validating", payload=payload)
        await self.session.commit()
        return {"stage": "generating_patch", "status": "validating", "candidate_id": candidate.id}

    @staticmethod
    def _testing_candidate_identity(candidate: PatchCandidate) -> tuple[Any, ...]:
        return (
            candidate.id,
            candidate.incident_id,
            candidate.run_id,
            candidate.version,
            candidate.status,
            candidate.base_revision,
            candidate.revision_id,
            candidate.snapshot_id,
            candidate.repository_id,
            candidate.repository_trust_generation,
            candidate.revision_validation_id,
            candidate.revision_validation_epoch,
            candidate.testing_run_id,
            candidate.patch_hash,
            candidate.diff_artifact_id,
            candidate.changed_files_json,
            candidate.diff_content,
        )

    async def _latest_run_candidate(self, incident_id: str, run_id: str) -> PatchCandidate | None:
        from sqlalchemy import select

        candidates = (
            await self.session.scalars(
                select(PatchCandidate)
                .where(PatchCandidate.incident_id == incident_id, PatchCandidate.run_id == run_id)
                .order_by(PatchCandidate.version.desc())
                .limit(2)
                .execution_options(populate_existing=True)
            )
        ).all()
        if len(candidates) == 2 and candidates[0].version == candidates[1].version:
            raise ConflictError("Current patch candidate version is ambiguous.")
        return candidates[0] if candidates else None

    async def run_testing_stage(
        self,
        incident_id: str,
        *,
        lease_owner: str | None = None,
        job_id: str | None = None,
        lease_generation: int | None = None,
    ) -> dict[str, Any]:
        """Stage 3: Run the Testing Agent with revision-revocation, lease fencing, and atomic acceptance."""
        import asyncio

        from sqlalchemy import select, update

        job = await self._verify_job_lease(
            job_id=job_id,
            lease_owner=lease_owner,
            lease_generation=lease_generation,
            now=datetime.now(UTC),
        )
        incident, run = await self._get_incident_and_run(incident_id)
        run_id = run.id
        managed_job = (
            select(WorkflowJob.id)
            .where(
                WorkflowJob.incident_id == incident_id,
                (WorkflowJob.run_id == run_id) | WorkflowJob.run_id.is_(None),
                WorkflowJob.status.in_(["queued", "claimed", "running"]),
            )
            .exists()
        )
        if job is not None and (job.incident_id != incident_id or job.run_id != run_id):
            raise ConflictError("Testing job is outside the active incident and run.")
        if job is None and await self.session.scalar(select(managed_job)):
            raise ConflictError("Testing requires the active dispatcher lease.")
        if run.state != "validating":
            await self._transition(incident, run, "validating")

        candidate = await self._latest_run_candidate(incident_id, run_id)
        if candidate is None:
            await self._transition(
                incident, run, "manual_review", payload={"reason": "No patch candidate available for testing."}
            )
            await self.session.commit()
            return {"stage": "validating", "status": "manual_review", "error": "No candidate."}

        run_id = run.id
        candidate_id = candidate.id
        candidate_patch_hash = candidate.patch_hash
        candidate_base_revision = candidate.base_revision
        if (
            candidate.testing_run_id is None
            or candidate.repository_id is None
            or candidate.repository_trust_generation is None
            or candidate.revision_validation_id is None
            or candidate.revision_validation_epoch is None
            or candidate.revision_id is None
            or candidate.snapshot_id is None
        ):
            raise ConflictError("Repair candidate is missing its immutable trust and Testing identity.")
        trust_context = {
            "application_id": incident.application_id,
            "repository_id": candidate.repository_id,
            "repository_trust_generation": candidate.repository_trust_generation,
            "revision_id": candidate.revision_id,
            "repository_revision": candidate.base_revision,
            "snapshot_id": candidate.snapshot_id,
            "revision_validation_id": candidate.revision_validation_id,
            "revision_validation_epoch": candidate.revision_validation_epoch,
        }
        if candidate.status != "proposed" or candidate.run_id != run_id:
            await self._transition(
                incident,
                run,
                "manual_review",
                payload={"reason": "Candidate is not in proposed state for the active run."},
            )
            await self.session.commit()
            return {"stage": "validating", "status": "manual_review", "error": "Candidate not proposed for active run."}

        if self._requires_registered_revision(incident, candidate):
            reg = await self._verify_active_registered_revision(
                incident, base_revision=candidate.base_revision, candidate=candidate
            )
            if reg is None:
                candidate.status = "stale"
                await self._transition(
                    incident,
                    run,
                    "manual_review",
                    payload={
                        "candidate_id": candidate.id,
                        "reason": "Registered source revision or snapshot is revoked or mismatched.",
                    },
                )
                await self.session.commit()
                return {
                    "stage": "validating",
                    "status": "manual_review",
                    "candidate_id": candidate.id,
                    "error": "Registered source revision or snapshot is revoked or mismatched.",
                }

        run_id = run.id
        start = datetime.now(UTC)
        from ..trust.contracts import TestingDispatchDTO

        invocation_id = str(uuid.uuid4())
        testing_dispatch = TestingDispatchDTO(
            testing_invocation_id=invocation_id,
            incident_id=incident_id,
            workflow_run_id=run_id,
            testing_run_id=candidate.testing_run_id,
            candidate_id=candidate.id,
            patch_hash=candidate.patch_hash,
            base_revision=candidate.base_revision,
            trust_context=trust_context,
        )
        inp = AgentInput(
            incident_id=incident_id,
            run_id=run.id,
            repository_revision=incident.repository_revision,
            extra={
                **testing_dispatch.model_dump(mode="json"),
                "diff": candidate.diff_content,
                "changed_files": json.loads(candidate.changed_files_json),
            },
        )
        agent = self.registry.get(AgentType.TESTING)
        try:
            exact_repair = await self._check_repair_candidate_provenance(candidate, incident, run)
            if exact_repair and getattr(agent, "is_stub", False):
                raise ConflictError("Verified Repair candidate requires real Testing.")
        except ConflictError as exc:
            await self._transition(incident, run, "manual_review", payload={"reason": exc.message})
            await self.session.commit()
            return {"stage": "validating", "status": "manual_review", "error": exc.message}
        submitted = self._testing_candidate_identity(candidate)
        submitted_scope = (
            incident.application_id,
            incident.repository_id,
            incident.revision_id,
            incident.snapshot_id,
            incident.repository_revision,
            run.attempt,
        )
        job_attempt = job.attempt if job is not None else None
        await self.session.commit()
        timed_out = False
        try:
            output: AgentOutput = await asyncio.wait_for(
                agent.execute(inp),
                timeout=float(agent.timeout_seconds),
            )
        except TimeoutError:
            timed_out = True
            output = AgentOutput(
                success=False,
                error=f"Testing Agent timed out after {agent.timeout_seconds} seconds.",
                data={"status": "timeout", "checks": []},
            )
        except Exception as exc:
            output = AgentOutput(
                success=False,
                error=str(exc),
                data={"status": "error", "checks": []},
            )

        duration_ms = int((datetime.now(UTC) - start).total_seconds() * 1000)
        incident = await self.session.scalar(
            select(Incident).where(Incident.id == incident_id).execution_options(populate_existing=True)
        )
        run = await self.session.scalar(
            select(IncidentRun).where(IncidentRun.id == run_id).execution_options(populate_existing=True)
        )

        data = output.data if isinstance(output.data, dict) else {}
        validation_errors: list[str] = []

        if not output.success:
            validation_errors.append(output.error or "Testing Agent reported execution failure.")

        returned_cid = data.get("candidate_id")
        if returned_cid is not None and returned_cid != candidate.id:
            validation_errors.append(f"Testing candidate_id '{returned_cid}' does not match '{candidate.id}'.")

        returned_hash = data.get("patch_hash")
        if returned_hash is not None and returned_hash != candidate.patch_hash:
            validation_errors.append(f"Testing patch_hash '{returned_hash}' does not match '{candidate.patch_hash}'.")

        returned_rev = data.get("base_revision")
        if returned_rev is not None and returned_rev != candidate.base_revision:
            validation_errors.append(
                f"Testing base_revision '{returned_rev}' does not match '{candidate.base_revision}'."
            )

        if exact_repair and (
            bool(data.get("stub"))
            or (returned_cid, returned_hash, returned_rev)
            != (candidate_id, candidate_patch_hash, candidate_base_revision)
        ):
            validation_errors.append("Testing must attest the exact candidate and must be non-simulated.")
        for key, expected in testing_dispatch.model_dump(mode="json").items():
            if data.get(key) != expected:
                validation_errors.append(f"Testing {key} does not match the Manager's durable candidate identity.")

        testing_attempt_number = data.get("testing_attempt_number")
        is_final_attempt = data.get("is_final_attempt")
        attempts = data.get("attempts")
        if (
            isinstance(testing_attempt_number, bool)
            or not isinstance(testing_attempt_number, int)
            or testing_attempt_number < 1
        ):
            validation_errors.append("Testing testing_attempt_number must be a positive integer.")
            testing_attempt_number = 1
        if is_final_attempt is not True:
            validation_errors.append("Only the final result for a Testing run can be accepted.")
        if not isinstance(attempts, list):
            validation_errors.append("Testing attempts must be a list of internal run attempts.")
            attempts = []
        else:
            try:
                from ..trust.contracts import TestingInternalAttemptDTO

                attempts = [TestingInternalAttemptDTO.model_validate(item).model_dump(mode="json") for item in attempts]
            except Exception as exc:
                validation_errors.append(f"Testing internal attempt metadata is invalid: {exc}")
                attempts = []

        test_status = str(data.get("status") or ("timeout" if timed_out else "error"))
        if test_status not in ("passed", "failed", "error", "timeout"):
            validation_errors.append(f"Invalid testing status '{test_status}'.")
            test_status = "error"

        raw_checks = data.get("checks")
        checks: list[dict[str, Any]] = []
        if not isinstance(raw_checks, list) or len(raw_checks) == 0:
            validation_errors.append("Testing Agent returned empty or missing checks list; cannot accept pass.")
        else:
            for idx, c in enumerate(raw_checks):
                if not isinstance(c, dict):
                    validation_errors.append(f"Check {idx} is not an object.")
                    continue
                c_name = str(c.get("name") or "").strip()
                c_status = str(c.get("status") or "").strip()
                c_exit = c.get("exit_code")
                c_evidence = str(c.get("evidence") or "").strip()
                c_art_id = str(c.get("evidence_artifact_id") or "").strip()
                try:
                    c_dur = int(c.get("duration_ms", 0))
                except (TypeError, ValueError):
                    c_dur = -1

                if not c_name:
                    validation_errors.append(f"Check {idx} missing name.")
                if c_status not in ("passed", "failed", "error", "timeout", "skipped"):
                    validation_errors.append(f"Check '{c_name or idx}' has invalid status '{c_status}'.")
                if c_dur < 0:
                    validation_errors.append(f"Check '{c_name or idx}' has invalid duration_ms.")
                if not c_evidence and not c_art_id:
                    validation_errors.append(f"Check '{c_name or idx}' missing test evidence.")
                if c_status == "passed" and c_exit != 0:
                    validation_errors.append(
                        f"Check '{c_name or idx}' reported passed but exit_code is {c_exit!r} (expected 0)."
                    )
                checks.append(
                    {
                        "name": c_name or f"check_{idx}",
                        "status": c_status or "error",
                        "exit_code": c_exit,
                        "duration_ms": max(0, c_dur),
                        "evidence_artifact_id": c_art_id or f"test_ev_{candidate.id}_{idx}",
                        "evidence": c_evidence,
                    }
                )

        if validation_errors and (exact_repair or test_status == "passed"):
            test_status = "timeout" if timed_out else "error"

        try:
            from ..trust.contracts import TestingResultDTO

            TestingResultDTO.model_validate(data)
        except Exception:
            validation_errors.append("Testing result does not satisfy the strict shared contract.")

        all_passed = (
            output.success
            and not validation_errors
            and test_status == "passed"
            and len(checks) > 0
            and all(c["status"] == "passed" and c["exit_code"] == 0 and bool(c["evidence"]) for c in checks)
        )

        if test_status == "passed" and not all_passed:
            test_status = "error"

        # Atomic acceptance in a single DB transaction
        accept_now = datetime.now(UTC)
        env_id = str(data.get("environment_id") or f"sandbox_{candidate_id}")
        recorded_duration_ms = int(data.get("duration_ms", duration_ms) or duration_ms)

        async def reject_completion(reason: str) -> None:
            await self.session.rollback()
            await self._preserve_rejected_testing_audit(
                incident_id=incident_id,
                run_id=run_id,
                candidate_id=candidate_id,
                patch_hash=candidate_patch_hash,
                reason=reason,
                job_id=job_id,
                lease_owner=lease_owner,
                lease_generation=lease_generation,
                invocation_id=invocation_id,
                attempt=job_attempt or submitted_scope[-1],
            )
            raise ConflictError(reason)

        if job_id is not None:
            job_cas = await self.session.execute(
                update(WorkflowJob)
                .where(
                    WorkflowJob.id == job_id,
                    WorkflowJob.incident_id == incident_id,
                    WorkflowJob.run_id == run_id,
                    WorkflowJob.worker_id == lease_owner,
                    WorkflowJob.lease_generation == lease_generation,
                    WorkflowJob.status.in_(["claimed", "running"]),
                    WorkflowJob.cancel_requested.is_(False),
                    WorkflowJob.lease_expires_at.is_not(None),
                )
                .values(updated_at=WorkflowJob.updated_at)
                .execution_options(synchronize_session=False)
            )
            job_row = await self.session.get(WorkflowJob, job_id, populate_existing=True)
            # Sample time after the write claim, which may have waited on another writer.
            accept_now = datetime.now(UTC)
            if (
                job_cas.rowcount != 1
                or job_row is None
                or job_row.lease_expires_at is None
                or _ensure_aware_utc(job_row.lease_expires_at) <= accept_now
            ):
                await reject_completion("WorkflowJob lease lost, expired, or cancelled before Testing acceptance.")
        else:
            direct_claim = await self.session.execute(
                update(Incident)
                .where(
                    Incident.id == incident_id,
                    Incident.active_run_id == run_id,
                    Incident.status == "validating",
                    ~managed_job,
                )
                .values(status="validating")
                .execution_options(synchronize_session=False)
            )
            if direct_claim.rowcount != 1:
                await reject_completion("Testing result has no lease for managed work or the run changed.")

        fresh_incident = await self.session.get(Incident, incident_id, populate_existing=True)
        fresh_run = await self.session.get(IncidentRun, run_id, populate_existing=True)
        try:
            fresh_candidate = await self._latest_run_candidate(incident_id, run_id)
        except ConflictError:
            await reject_completion("Current Testing candidate is ambiguous.")
        if (
            fresh_incident is None
            or fresh_run is None
            or fresh_candidate is None
            or fresh_incident.active_run_id != run_id
            or fresh_incident.status != "validating"
            or fresh_run.state != "validating"
            or fresh_run.finished_at is not None
            or self._testing_candidate_identity(fresh_candidate) != submitted
            or (
                fresh_incident.application_id,
                fresh_incident.repository_id,
                fresh_incident.revision_id,
                fresh_incident.snapshot_id,
                fresh_incident.repository_revision,
                fresh_run.attempt,
            )
            != submitted_scope
        ):
            await reject_completion("Testing result no longer matches the current patch candidate.")
        try:
            same_provenance = (
                await self._check_repair_candidate_provenance(fresh_candidate, fresh_incident, fresh_run)
                == exact_repair
            )
        except ConflictError:
            same_provenance = False
        if not same_provenance:
            await reject_completion("Testing candidate provenance changed before acceptance.")

        # 2. Revision / snapshot revocation check at acceptance
        if fresh_incident is not None and self._requires_registered_revision(fresh_incident, fresh_candidate):
            reg = await self._verify_active_registered_revision(
                fresh_incident,
                base_revision=candidate_base_revision,
                candidate=fresh_candidate,
                serialize=True,
            )
            if reg is None:
                cand_stale_cas = await self.session.execute(
                    update(PatchCandidate)
                    .where(
                        PatchCandidate.id == candidate_id,
                        PatchCandidate.incident_id == incident_id,
                        PatchCandidate.run_id == run_id,
                        PatchCandidate.status.in_(["proposed", "validated", "approved"]),
                    )
                    .values(status="stale", updated_at=accept_now)
                )
                run_mr_cas = await self.session.execute(
                    update(IncidentRun)
                    .where(
                        IncidentRun.id == run_id,
                        IncidentRun.incident_id == incident_id,
                        IncidentRun.state == "validating",
                        IncidentRun.finished_at.is_(None),
                    )
                    .values(
                        state="manual_review",
                        finished_at=accept_now,
                        last_error="Registered source revision or snapshot was revoked during testing.",
                    )
                )
                inc_mr_cas = await self.session.execute(
                    update(Incident)
                    .where(
                        Incident.id == incident_id,
                        Incident.active_run_id == run_id,
                        Incident.status == "validating",
                    )
                    .values(status="manual_review", current_stage="manual_review", updated_at=accept_now)
                )
                if cand_stale_cas.rowcount != 1 or run_mr_cas.rowcount != 1 or inc_mr_cas.rowcount != 1:
                    await reject_completion("Revision revoked and workflow state changed concurrently.")
                self.session.add(
                    IncidentEvent(
                        incident_id=incident_id,
                        run_id=run_id,
                        event_type="testing_rejected_revoked",
                        actor_type="system",
                        actor_id=lease_owner or "manager",
                        payload_json=json.dumps(
                            {
                                "candidate_id": candidate_id,
                                "patch_hash": candidate_patch_hash,
                                "reason": "Registered source revision or snapshot was revoked during testing.",
                                "checks": checks,
                                "environment_id": env_id,
                                "duration_ms": recorded_duration_ms,
                                "invocation_id": invocation_id,
                                "testing_run_id": fresh_candidate.testing_run_id,
                                "lease_owner": lease_owner,
                                "lease_generation": lease_generation,
                                "job_id": job_id,
                                "attempt": job_attempt or submitted_scope[-1],
                                "trust_context": trust_context,
                            }
                        ),
                    )
                )
                await self.session.commit()
                return {
                    "stage": "validating",
                    "status": "manual_review",
                    "all_passed": False,
                    "candidate_id": candidate_id,
                    "error": "Registered source revision or snapshot was revoked during testing.",
                }

        # 3. Determine target workflow state and run conditional CAS updates
        if all_passed:
            next_candidate_status = "validated"
            next_state = "awaiting_approval"
            retry_attempt = 0
        else:
            next_candidate_status = "failed"
            if timed_out:
                next_state = "timed_out"
                retry_attempt = 0
            elif exact_repair and test_status != "failed":
                next_state = "manual_review"
                retry_attempt = 0
            else:
                from ..core.config import get_settings

                settings = get_settings()
                existing_versions = (
                    await self.session.scalars(select(PatchCandidate).where(PatchCandidate.incident_id == incident_id))
                ).all()
                retry_attempt = (
                    sum(c.run_id == run_id for c in existing_versions) if exact_repair else len(existing_versions)
                )
                next_state = "revision_requested" if retry_attempt < settings.max_candidate_revisions else "unresolved"

        cand_conditions = [
            PatchCandidate.id == candidate_id,
            PatchCandidate.incident_id == incident_id,
            PatchCandidate.run_id == run_id,
            PatchCandidate.patch_hash == candidate_patch_hash,
            PatchCandidate.base_revision == candidate_base_revision,
            PatchCandidate.status == "proposed",
        ]
        if fresh_incident is not None and fresh_incident.revision_id is not None:
            cand_conditions.append(PatchCandidate.revision_id == fresh_incident.revision_id)
        if fresh_incident is not None and fresh_incident.snapshot_id is not None:
            cand_conditions.append(PatchCandidate.snapshot_id == fresh_incident.snapshot_id)

        cand_cas = await self.session.execute(
            update(PatchCandidate).where(*cand_conditions).values(status=next_candidate_status, updated_at=accept_now)
        )
        run_values: dict[str, Any] = {"state": next_state}
        if not all_passed:
            err_summary = "; ".join(validation_errors) if validation_errors else f"Testing failed: {test_status}"
            run_values["last_error"] = err_summary
        if next_state in TERMINAL_STATES:
            run_values["finished_at"] = accept_now

        run_cas = await self.session.execute(
            update(IncidentRun)
            .where(
                IncidentRun.id == run_id,
                IncidentRun.incident_id == incident_id,
                IncidentRun.state == "validating",
                IncidentRun.finished_at.is_(None),
            )
            .values(**run_values)
        )
        inc_cas = await self.session.execute(
            update(Incident)
            .where(
                Incident.id == incident_id,
                Incident.active_run_id == run_id,
                Incident.status == "validating",
            )
            .values(status=next_state, current_stage=next_state, updated_at=accept_now)
        )

        if (
            fresh_incident is None
            or fresh_run is None
            or cand_cas.rowcount != 1
            or run_cas.rowcount != 1
            or inc_cas.rowcount != 1
        ):
            await reject_completion(
                "Candidate identity, patch hash, run state, or active incident changed before Testing acceptance."
            )

        validation = ValidationResult(
            candidate_id=candidate_id,
            patch_hash=candidate_patch_hash,
            testing_run_id=fresh_candidate.testing_run_id,
            workflow_run_id=fresh_candidate.run_id,
            repository_id=fresh_candidate.repository_id,
            repository_trust_generation=fresh_candidate.repository_trust_generation,
            revision_id=fresh_candidate.revision_id,
            snapshot_id=fresh_candidate.snapshot_id,
            revision_validation_id=fresh_candidate.revision_validation_id,
            revision_validation_epoch=fresh_candidate.revision_validation_epoch,
            testing_attempt_number=testing_attempt_number,
            is_final_attempt=is_final_attempt is True,
            status="passed" if all_passed else test_status,
            checks_json=json.dumps(checks),
            attempts_json=json.dumps(attempts),
            environment_id=env_id,
            duration_ms=recorded_duration_ms,
        )
        self.session.add(validation)
        await self.session.flush()

        testing_audit_identity = {
            "candidate_id": candidate_id,
            "patch_hash": candidate_patch_hash,
            "testing_run_id": testing_dispatch.testing_run_id,
            "testing_invocation_id": invocation_id,
            "testing_attempt_number": testing_attempt_number,
            "trust_context": testing_dispatch.trust_context.model_dump(mode="json"),
        }
        if all_passed:
            await self._record_execution(
                fresh_run,
                "testing",
                "completed",
                fresh_incident.repository_revision,
                output_artifact_id=validation.id,
                duration_ms=duration_ms,
            )
            await self._emit_event(
                incident_id=incident_id,
                run_id=run_id,
                event_type=next_state,
                actor_type="system",
                actor_id=lease_owner or "manager",
                payload={**testing_audit_identity, "test_status": "passed"},
            )
        else:
            err_payload = {"status": test_status, "errors": validation_errors}
            await self._record_execution(
                fresh_run,
                "testing",
                "error",
                fresh_incident.repository_revision,
                error_json=json.dumps(err_payload),
                duration_ms=duration_ms,
            )
            if timed_out:
                ev_payload: dict[str, Any] = {"reason": output.error or "Testing timed out."}
            elif next_state == "manual_review":
                ev_payload = {"reason": run_values["last_error"]}
            elif next_state == "revision_requested":
                ev_payload = {"reason": run_values["last_error"], "attempt": retry_attempt}
            else:
                ev_payload = {"reason": "Max candidate revisions reached; testing still failing."}
            await self._emit_event(
                incident_id=incident_id,
                run_id=run_id,
                event_type=next_state,
                actor_type="system",
                actor_id=lease_owner or "manager",
                payload={**testing_audit_identity, **ev_payload},
            )

        await self.session.commit()
        return {
            "stage": "validating",
            "status": "passed" if all_passed else test_status,
            "all_passed": all_passed,
            "candidate_id": candidate_id,
            "validation_errors": validation_errors,
        }

    async def run_reporting_stage(self, incident_id: str, outcome: str, actor_id: str = "manager") -> dict[str, Any]:
        """Final stage: Generate a report from actual workflow outcomes."""
        from sqlalchemy import select

        incident, run = await self._get_incident_and_run(incident_id)

        run_id = run.id
        start = datetime.now(UTC)
        inp = AgentInput(
            incident_id=incident_id,
            run_id=run.id,
            repository_revision=incident.repository_revision,
            extra={"outcome": outcome},
        )
        output: AgentOutput = await self.registry.dispatch(AgentType.REPORTING, inp)
        duration_ms = int((datetime.now(UTC) - start).total_seconds() * 1000)
        incident = await self.session.scalar(
            select(Incident).where(Incident.id == incident_id).execution_options(populate_existing=True)
        )
        run = await self.session.scalar(
            select(IncidentRun).where(IncidentRun.id == run_id).execution_options(populate_existing=True)
        )

        data = output.data
        summary = data.get("summary", f"Incident {incident_id} outcome: {outcome}")
        limitations = data.get("limitations", ["STUB report ? limited evidence."])

        # Count existing reports
        existing_reports = (
            await self.session.scalars(select(IncidentReport).where(IncidentReport.incident_id == incident_id))
        ).all()
        version = len(existing_reports) + 1

        # Create report artifact
        report_artifact = Artifact(
            kind="report",
            storage_key=f"report_{incident_id}_v{version}",
            content_type="text/markdown",
            content=summary,
        )
        self.session.add(report_artifact)
        await self.session.flush()

        report = IncidentReport(
            incident_id=incident_id,
            version=version,
            outcome=outcome,
            report_artifact_id=report_artifact.id,
            summary_json=json.dumps({"summary": summary, "limitations": limitations}),
        )
        self.session.add(report)
        await self._record_execution(
            run, "reporting", "completed", incident.repository_revision, duration_ms=duration_ms
        )

        # Transition to reported
        try:
            await self._transition(incident, run, "reported", payload={"outcome": outcome, "version": version})
        except ConflictError:
            pass  # Already reported

        await self.session.commit()
        return {
            "stage": "reporting",
            "status": "reported",
            "outcome": outcome,
            "report_id": report.id,
        }

    # ?? Approval Gate ?????????????????????????????????????????????????????????

    async def approve_candidate(
        self,
        incident_id: str,
        candidate_id: str,
        patch_hash: str,
        base_revision: str,
        decision: str,
        actor_id: str,
        comment: str | None,
    ) -> dict[str, Any]:
        """Human approval gate ? enforces all security invariants."""
        from sqlalchemy import select, update

        from ..core.errors import (
            CandidateStaleError,
            TestsNotPassedError,
        )

        incident, run = await self._get_incident_and_run(incident_id)
        guard = await self.session.execute(
            update(Incident)
            .where(Incident.id == incident_id, Incident.active_run_id == run.id, Incident.status == "awaiting_approval")
            .values(status="awaiting_approval")
            .execution_options(synchronize_session=False)
        )
        if guard.rowcount != 1:
            await self.session.rollback()
            raise ConflictError("This incident is not awaiting an approval decision.")
        await self.session.refresh(incident)
        await self.session.refresh(run)

        try:
            # Retrieve and verify candidate
            candidate = await self.session.scalar(
                select(PatchCandidate)
                .where(
                    PatchCandidate.id == candidate_id,
                    PatchCandidate.incident_id == incident_id,
                )
                .execution_options(populate_existing=True)
            )
            if not candidate:
                raise NotFoundError("PatchCandidate")

            latest_candidate = await self._latest_run_candidate(incident_id, run.id)
            if candidate.run_id != run.id or latest_candidate is None or latest_candidate.id != candidate.id:
                raise CandidateStaleError()
            if incident.status != "awaiting_approval" or run.state != "awaiting_approval":
                raise ConflictError("This incident is not awaiting an approval decision.")
            if candidate.status != "validated":
                raise CandidateStaleError()

            # Security checks ? server enforces independently of frontend
            if candidate.patch_hash != patch_hash:
                raise CandidateStaleError()
            if candidate.base_revision != base_revision:
                raise CandidateStaleError()
            if candidate.status == "stale":
                raise CandidateStaleError()

            # Verify application revision hasn't changed
            from ..db.models import Application

            app = await self.session.get(Application, incident.application_id, populate_existing=True)
            if app and app.repository_revision != base_revision:
                candidate.status = "stale"
                await self.session.commit()
                raise CandidateStaleError()

            if self._requires_registered_revision(incident, candidate):
                reg = await self._verify_active_registered_revision(
                    incident, base_revision=base_revision, candidate=candidate, serialize=True
                )
                if reg is None:
                    candidate.status = "stale"
                    await self.session.commit()
                    raise CandidateStaleError()

            if decision == "approve":
                await self._check_repair_candidate_provenance(candidate, incident, run)
                results = (
                    await self.session.scalars(
                        select(ValidationResult)
                        .where(ValidationResult.candidate_id == candidate.id)
                        .order_by(ValidationResult.created_at.desc())
                        .limit(2)
                        .execution_options(populate_existing=True)
                    )
                ).all()
                if not results or (len(results) == 2 and results[0].created_at == results[1].created_at):
                    raise TestsNotPassedError()
                validation = results[0]
                from ..trust.contracts import EvidenceAuthorizationDTO

                # All current trust fields were checked under the Manager write guard.
                repo = await self.session.get(Repository, candidate.repository_id, populate_existing=True)
                try:
                    authorized = EvidenceAuthorizationDTO(
                        candidate_id=candidate.id,
                        patch_hash=candidate.patch_hash,
                        workflow_run_id=candidate.run_id,
                        testing_run_id=candidate.testing_run_id,
                        trust_context=self._repository_trust_service()._trust_context(reg, repo),
                    )
                    evidence = EvidenceAuthorizationDTO(
                        candidate_id=validation.candidate_id,
                        patch_hash=validation.patch_hash,
                        workflow_run_id=validation.workflow_run_id,
                        testing_run_id=validation.testing_run_id,
                        trust_context={
                            "application_id": incident.application_id,
                            "repository_id": validation.repository_id,
                            "repository_trust_generation": validation.repository_trust_generation,
                            "revision_id": validation.revision_id,
                            "repository_revision": candidate.base_revision,
                            "snapshot_id": validation.snapshot_id,
                            "revision_validation_id": validation.revision_validation_id,
                            "revision_validation_epoch": validation.revision_validation_epoch,
                        },
                    )
                except ValueError as exc:
                    raise TestsNotPassedError() from exc
                if (
                    validation.created_at < candidate.created_at
                    or validation.status != "passed"
                    or not validation.is_final_attempt
                    or evidence != authorized
                ):
                    raise TestsNotPassedError()
                try:
                    checks = json.loads(validation.checks_json)
                except (TypeError, ValueError) as exc:
                    raise TestsNotPassedError() from exc
                if (
                    not isinstance(checks, list)
                    or not checks
                    or not all(
                        isinstance(check, dict)
                        and check.get("status") == "passed"
                        and type(check.get("exit_code")) is int
                        and check["exit_code"] == 0
                        for check in checks
                    )
                ):
                    raise TestsNotPassedError()

        except (CandidateStaleError, ConflictError, NotFoundError, TestsNotPassedError):
            await self.session.rollback()
            raise

        # Atomic optimistic concurrency guard to prevent concurrent approval races
        target_status = "approved" if decision == "approve" else "rejected"
        claim_res = await self.session.execute(
            update(Incident)
            .where(
                Incident.id == incident_id,
                Incident.active_run_id == run.id,
                Incident.status == "awaiting_approval",
            )
            .values(status=target_status, current_stage=target_status)
            .execution_options(synchronize_session=False)
        )
        run_claim = await self.session.execute(
            update(IncidentRun)
            .where(
                IncidentRun.id == run.id,
                IncidentRun.incident_id == incident_id,
                IncidentRun.state == "awaiting_approval",
                IncidentRun.finished_at.is_(None),
            )
            .values(state=target_status)
            .execution_options(synchronize_session=False)
        )
        candidate_claim = await self.session.execute(
            update(PatchCandidate)
            .where(
                PatchCandidate.id == candidate_id,
                PatchCandidate.incident_id == incident_id,
                PatchCandidate.run_id == run.id,
                PatchCandidate.status == "validated",
                PatchCandidate.patch_hash == patch_hash,
                PatchCandidate.base_revision == base_revision,
            )
            .values(status=target_status)
            .execution_options(synchronize_session=False)
        )
        if claim_res.rowcount != 1 or run_claim.rowcount != 1 or candidate_claim.rowcount != 1:
            await self.session.rollback()
            raise ConflictError("Approval decision already processed or incident state changed concurrently.")

        from ..db.models import ApprovalDecision

        decision_record = ApprovalDecision(
            incident_id=incident_id,
            candidate_id=candidate_id,
            patch_hash=patch_hash,
            base_revision=base_revision,
            workflow_run_id=candidate.run_id,
            testing_run_id=candidate.testing_run_id,
            repository_id=candidate.repository_id,
            repository_trust_generation=candidate.repository_trust_generation,
            revision_id=candidate.revision_id,
            snapshot_id=candidate.snapshot_id,
            revision_validation_id=candidate.revision_validation_id,
            revision_validation_epoch=candidate.revision_validation_epoch,
            decision=decision,
            actor_id=actor_id,
            comment=comment,
        )
        self.session.add(decision_record)

        if decision == "approve":
            candidate.status = "approved"
            await self._transition(
                incident, run, "approved", actor_id=actor_id, payload={"candidate_id": candidate_id, "actor": actor_id}
            )
        else:
            candidate.status = "rejected"
            await self._transition(
                incident,
                run,
                "rejected",
                actor_id=actor_id,
                payload={"reason": comment or "Reviewer rejected candidate."},
            )
            # Generate rejection report immediately
            await self.session.commit()
            await self.run_reporting_stage(incident_id, "rejected", actor_id)
            await self.session.refresh(decision_record)
            return {
                "id": decision_record.id,
                "incident_id": incident_id,
                "candidate_id": candidate_id,
                "patch_hash": patch_hash,
                "base_revision": base_revision,
                "decision": decision,
                "actor_id": actor_id,
                "comment": comment,
                "decided_at": decision_record.decided_at.isoformat(),
            }

        await self.session.commit()
        await self.session.refresh(decision_record)
        return {
            "id": decision_record.id,
            "incident_id": incident_id,
            "candidate_id": candidate_id,
            "patch_hash": patch_hash,
            "base_revision": base_revision,
            "decision": decision,
            "actor_id": actor_id,
            "comment": comment,
            "decided_at": decision_record.decided_at.isoformat(),
        }

    async def apply_approved_patch(
        self,
        incident_id: str,
        candidate_id: str,
        patch_hash: str,
        base_revision: str,
    ) -> dict[str, Any]:
        """Controlled local application – enforces all safety invariants and concurrency locks."""
        from sqlalchemy import select, update

        from ..core.config import get_settings
        from ..core.errors import (
            ApprovalRequiredError,
            CandidateStaleError,
            ControlledApplyDisabledError,
            TestsNotPassedError,
        )
        from ..db.models import Application, ApprovalDecision
        from ..services.apply import PatchApplicationService

        if not get_settings().controlled_apply_enabled:
            raise ControlledApplyDisabledError("Controlled Apply is disabled by backend configuration.")

        incident, run = await self._get_incident_and_run(incident_id)

        candidate = await self.session.scalar(
            select(PatchCandidate).where(
                PatchCandidate.id == candidate_id,
                PatchCandidate.incident_id == incident_id,
            )
        )
        if not candidate:
            raise NotFoundError("PatchCandidate")

        latest_candidate = await self.session.scalar(
            select(PatchCandidate)
            .where(PatchCandidate.incident_id == incident_id, PatchCandidate.run_id == run.id)
            .order_by(PatchCandidate.version.desc())
        )
        if candidate.run_id != run.id or latest_candidate is None or latest_candidate.id != candidate.id:
            raise CandidateStaleError()
        if incident.status != "approved" or run.state != "approved":
            raise ApprovalRequiredError()

        if await self._check_repair_candidate_provenance(candidate, incident, run):
            raise ConflictError("Controlled Apply support for verified Repair candidates is pending review.")

        # Security re-verification
        if candidate.patch_hash != patch_hash:
            raise CandidateStaleError()
        if candidate.base_revision != base_revision:
            raise CandidateStaleError()
        if candidate.status not in ("approved",):
            raise ApprovalRequiredError()

        # Re-verify application repository revision hasn't drifted since approval
        app = await self.session.scalar(select(Application).where(Application.id == incident.application_id))
        if app and app.repository_revision != base_revision:
            candidate.status = "stale"
            await self.session.commit()
            raise CandidateStaleError()

        reg = await self._verify_active_registered_revision(
            incident, base_revision=base_revision, candidate=candidate, serialize=True
        )
        if reg is None:
            candidate.status = "stale"
            await self.session.commit()
            raise CandidateStaleError()

        # Verify approval decision exists
        approval = await self.session.scalar(
            select(ApprovalDecision).where(
                ApprovalDecision.incident_id == incident_id,
                ApprovalDecision.candidate_id == candidate_id,
                ApprovalDecision.patch_hash == patch_hash,
                ApprovalDecision.base_revision == base_revision,
                ApprovalDecision.decision == "approve",
                ApprovalDecision.workflow_run_id == candidate.run_id,
                ApprovalDecision.testing_run_id == candidate.testing_run_id,
                ApprovalDecision.repository_id == candidate.repository_id,
                ApprovalDecision.repository_trust_generation == candidate.repository_trust_generation,
                ApprovalDecision.revision_id == candidate.revision_id,
                ApprovalDecision.snapshot_id == candidate.snapshot_id,
                ApprovalDecision.revision_validation_id == candidate.revision_validation_id,
                ApprovalDecision.revision_validation_epoch == candidate.revision_validation_epoch,
            )
        )
        if not approval:
            raise ApprovalRequiredError()

        # Re-verify tests passed
        latest_validation = await self.session.scalar(
            select(ValidationResult)
            .join(PatchCandidate, PatchCandidate.id == ValidationResult.candidate_id)
            .where(
                ValidationResult.candidate_id == candidate_id,
                ValidationResult.patch_hash == candidate.patch_hash,
                ValidationResult.testing_run_id == candidate.testing_run_id,
                ValidationResult.workflow_run_id == candidate.run_id,
                ValidationResult.repository_id == candidate.repository_id,
                ValidationResult.repository_trust_generation == candidate.repository_trust_generation,
                ValidationResult.revision_id == candidate.revision_id,
                ValidationResult.snapshot_id == candidate.snapshot_id,
                ValidationResult.revision_validation_id == candidate.revision_validation_id,
                ValidationResult.revision_validation_epoch == candidate.revision_validation_epoch,
                ValidationResult.is_final_attempt.is_(True),
                ValidationResult.status == "passed",
                PatchCandidate.incident_id == incident_id,
                PatchCandidate.run_id == run.id,
                PatchCandidate.revision_id == incident.revision_id,
                PatchCandidate.snapshot_id == incident.snapshot_id,
            )
            .order_by(ValidationResult.created_at.desc())
        )
        if not latest_validation or latest_validation.status != "passed":
            raise TestsNotPassedError()

        # Atomic optimistic lock to prevent concurrent patch application races
        claim_res = await self.session.execute(
            update(Incident)
            .where(
                Incident.id == incident_id,
                Incident.active_run_id == run.id,
                Incident.status == "approved",
            )
            .values(status="applying", current_stage="applying")
            .execution_options(synchronize_session=False)
        )
        run_claim = await self.session.execute(
            update(IncidentRun)
            .where(
                IncidentRun.id == run.id,
                IncidentRun.incident_id == incident_id,
                IncidentRun.state == "approved",
                IncidentRun.finished_at.is_(None),
            )
            .values(state="applying")
            .execution_options(synchronize_session=False)
        )
        candidate_claim = await self.session.execute(
            update(PatchCandidate)
            .where(
                PatchCandidate.id == candidate_id,
                PatchCandidate.incident_id == incident_id,
                PatchCandidate.run_id == run.id,
                PatchCandidate.status == "approved",
            )
            .values(status="approved")
            .execution_options(synchronize_session=False)
        )
        if claim_res.rowcount != 1 or run_claim.rowcount != 1 or candidate_claim.rowcount != 1:
            await self.session.rollback()
            raise ConflictError("Patch application already in progress or incident state changed.")

        await self._transition(incident, run, "applying", payload={"candidate_id": candidate_id})

        # Delegate to PatchApplicationService
        apply_service = PatchApplicationService(self.session)
        attempt_data = await apply_service.apply(
            incident=incident,
            run=run,
            candidate=candidate,
        )

        attempt_id = attempt_data["attempt_id"]
        attempt = await self.session.scalar(select(ApplicationAttempt).where(ApplicationAttempt.id == attempt_id))

        # Record verifying transition accurately
        await self._transition(incident, run, "verifying", payload={"attempt_id": attempt_id})

        if attempt_data["status"] == "resolved":
            candidate.status = "applied"
            await self._transition(
                incident, run, "resolved", payload={"after_revision": attempt.after_revision if attempt else None}
            )
            await self.session.commit()
            await self.run_reporting_stage(incident_id, "resolved")
        else:
            candidate.status = "failed"
            restore_status = attempt_data.get("restore_status", "manual_action")
            await self._transition(
                incident,
                run,
                "restoring",
                payload={"restore_status": restore_status, "error": attempt_data.get("error", "")},
            )
            if restore_status == "restored":
                await self._transition(
                    incident,
                    run,
                    "unresolved",
                    payload={"reason": f"Verification failed; snapshot restored. {attempt_data.get('error', '')}"},
                )
                await self.session.commit()
                await self.run_reporting_stage(incident_id, "unresolved")
            else:
                run.last_error = f"Rollback failed (restore_status={restore_status}): {attempt_data.get('error', '')}"
                await self._transition(
                    incident,
                    run,
                    "manual_review",
                    payload={"reason": run.last_error, "restore_status": restore_status},
                )
                await self.session.commit()
                await self.run_reporting_stage(incident_id, "manual_review")

        return attempt_data

    # ?? Interrupted Workflow Recovery ?????????????????????????????????????????

    async def resume_interrupted_workflows(self) -> list[dict[str, Any]]:
        """Scan DB for active non-terminal runs and resume or transition them safely."""
        from sqlalchemy import select

        active_incidents = (
            await self.session.scalars(select(Incident).where(Incident.status.in_(list(ACTIVE_STATES))))
        ).all()

        resumed: list[dict[str, Any]] = []
        for inc in active_incidents:
            if not inc.active_run_id:
                continue
            run = await self.session.scalar(select(IncidentRun).where(IncidentRun.id == inc.active_run_id))
            if not run or run.state in TERMINAL_STATES:
                continue

            logger.info("Resuming interrupted workflow", extra={"incident_id": inc.id, "state": run.state})
            await self._emit_event(
                incident_id=inc.id,
                run_id=run.id,
                event_type="workflow_resumed",
                actor_type="system",
                actor_id="manager",
                payload={"resumed_from_state": run.state, "reason": "Server restarted or workflow recovered."},
            )

            # Depending on state, resume appropriately
            if run.state in ("detected", "diagnosing"):
                res = await self.run_diagnosis_stage(inc.id)
                resumed.append({"incident_id": inc.id, "action": "diagnosed", "result": res})
            elif run.state in ("generating_patch", "revision_requested"):
                res = await self.run_repair_stage(inc.id)
                resumed.append({"incident_id": inc.id, "action": "repaired", "result": res})
            elif run.state == "diagnosis_approved":
                res = await self.run_repair_stage(inc.id)
                resumed.append({"incident_id": inc.id, "action": "repaired_after_diagnosis_approval", "result": res})
            elif run.state == "awaiting_diagnosis_review":
                resumed.append({"incident_id": inc.id, "action": "preserved_awaiting_diagnosis_review"})
            elif run.state == "validating":
                res = await self.run_testing_stage(inc.id)
                resumed.append({"incident_id": inc.id, "action": "tested", "result": res})
            elif run.state == "awaiting_approval":
                # Preserved safely – wait for human decision
                resumed.append({"incident_id": inc.id, "action": "preserved_awaiting_approval"})
            elif run.state == "approved":
                # Preserved safely – wait for human/operator apply
                resumed.append({"incident_id": inc.id, "action": "preserved_approved"})
            elif run.state in ("applying", "verifying", "restoring"):
                # System crashed during apply/verify/restore – safely mark unresolved with audit event
                await self._transition(
                    inc,
                    run,
                    "unresolved",
                    payload={
                        "reason": "Interrupted during patch application/verification; marked unresolved for safety."
                    },
                )
                await self.session.commit()
                await self.run_reporting_stage(inc.id, "unresolved")
                resumed.append({"incident_id": inc.id, "action": "recovered_unresolved"})

        await self.session.commit()
        return resumed

    # ?? Helper Methods ????????????????????????????????????????????????????????

    async def _get_incident(self, incident_id: str) -> Incident:
        from sqlalchemy import select

        incident = await self.session.scalar(select(Incident).where(Incident.id == incident_id))
        if not incident:
            raise NotFoundError("Incident")
        return incident

    async def _get_incident_and_run(self, incident_id: str) -> tuple[Incident, IncidentRun]:
        from sqlalchemy import select

        incident = await self._get_incident(incident_id)
        if not incident.active_run_id:
            raise ConflictError("No active run for this incident. Start a run first.")
        run = await self.session.scalar(select(IncidentRun).where(IncidentRun.id == incident.active_run_id))
        if not run:
            raise NotFoundError("IncidentRun")
        return incident, run
