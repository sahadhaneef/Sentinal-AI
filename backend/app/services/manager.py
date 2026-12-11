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
from ..agents.repair.integrity import SnapshotError, digest
from ..agents.repair.manager_adapter import RegisteredRepairAgent
from ..agents.repair.models import DiagnosisInfo, RepairRequest, TestingFeedback
from ..core.errors import ConflictError, NotFoundError
from ..core.logging import get_logger
from ..db.models import (
    AgentExecution,
    ApplicationAttempt,
    Artifact,
    Diagnosis,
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
    ) -> dict[str, Any]:
        """Stage 1: Run the Diagnosis Agent with timeout and schema normalization."""
        import asyncio

        from ..diagnosis.worker import RegisteredDiagnosisAgent

        trusted_agent = self.registry.get(AgentType.DIAGNOSIS)
        if isinstance(trusted_agent, RegisteredDiagnosisAgent):
            from .diagnosis_supervisor import DiagnosisSupervisor

            return await DiagnosisSupervisor(self.session).execute_diagnosis(
                incident_id=incident_id,
                worker=trusted_agent.worker,
                lease_owner=lease_owner,
                job_id=job_id,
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

        start = datetime.now(UTC)
        inp = AgentInput(
            incident_id=incident_id,
            run_id=run.id,
            repository_revision=incident.repository_revision,
            extra={
                "source_log": incident.source_log,
                "error_type": incident.error_type,
                "error_message": incident.message,
                "application_id": incident.application_id,
            },
        )

        agent = self.registry.get(AgentType.DIAGNOSIS)
        try:
            output: AgentOutput = await asyncio.wait_for(
                agent.execute(inp),
                timeout=float(agent.timeout_seconds),
            )
        except TimeoutError:
            output = AgentOutput(
                success=False,
                error=f"Diagnosis Agent timed out after {agent.timeout_seconds} seconds.",
            )
        except Exception as exc:
            output = AgentOutput(success=False, error=str(exc))

        duration_ms = int((datetime.now(UTC) - start).total_seconds() * 1000)

        if not output.success or not isinstance(output.data, dict):
            err_msg = output.error or "Diagnosis Agent returned invalid output."
            run.last_error = err_msg
            await self._record_execution(
                run,
                "diagnosis",
                "error",
                incident.repository_revision,
                error_json=json.dumps({"error": err_msg}),
                duration_ms=duration_ms,
            )
            await self._transition(
                incident, run, "manual_review", payload={"reason": f"Diagnosis agent error: {err_msg}"}
            )
            await self.session.commit()
            return {"stage": "diagnosing", "status": "manual_review", "error": err_msg}

        data = output.data
        diagnosis_status = data.get("status", "completed")
        if diagnosis_status not in ("completed", "manual_review"):
            diagnosis_status = "manual_review"

        # Schema normalization for Sahad's module (supports hypothesis or root_cause)
        hypothesis = str(data.get("hypothesis") or data.get("root_cause") or "").strip()
        suggested_dir = str(data.get("suggested_direction") or data.get("suggested_fix") or "").strip()
        confidence_label = str(data.get("confidence_label", "low")).lower()
        if confidence_label not in ("low", "medium", "high"):
            confidence_label = "low"
        uncertainty = str(data.get("uncertainty", "")).strip()
        raw_evidence = data.get("evidence") if "evidence" in data else data.get("affected_files", [])

        normalized_evidence: list[dict[str, Any]] = []
        validation_errors: list[str] = []

        if not isinstance(raw_evidence, list):
            validation_errors.append("Diagnosis evidence must be a list.")
            raw_evidence = []

        for idx, e in enumerate(raw_evidence):
            if not isinstance(e, dict):
                validation_errors.append(f"Evidence item {idx} is not an object.")
                continue
            file_path = str(e.get("file_path", "")).strip()
            if not _is_safe_relative_path(file_path):
                validation_errors.append(f"Unsafe or missing evidence file_path '{file_path}'.")
                continue
            try:
                start_line = int(e.get("start_line", 1))
                end_line = int(e.get("end_line", start_line))
            except (TypeError, ValueError):
                validation_errors.append(f"Invalid line numbers in evidence item {idx}.")
                continue
            if start_line < 1 or end_line < start_line:
                validation_errors.append(f"Invalid line range {start_line}..{end_line} in '{file_path}'.")
                continue

            ev_rev = str(e.get("repository_revision") or incident.repository_revision).strip()
            if ev_rev != incident.repository_revision:
                validation_errors.append(
                    f"Evidence revision '{ev_rev}' does not match incident revision '{incident.repository_revision}'."
                )
                continue

            excerpt = str(e.get("excerpt") or "").strip() or f"Code evidence in {file_path}:{start_line}"
            normalized_evidence.append(
                {
                    "file_path": file_path,
                    "symbol": str(e.get("symbol", "")),
                    "start_line": start_line,
                    "end_line": end_line,
                    "repository_revision": ev_rev,
                    "artifact_id": str(e.get("artifact_id") or f"art_code_{incident_id}_{idx}"),
                    "excerpt": excerpt,
                }
            )

        if diagnosis_status == "completed":
            if not hypothesis:
                validation_errors.append("Completed diagnosis missing hypothesis/root_cause.")
            if not normalized_evidence:
                validation_errors.append("Completed diagnosis has no valid revision-matched code evidence.")

        if validation_errors:
            diagnosis_status = "manual_review"
            reason = "; ".join(validation_errors)
            uncertainty = f"{uncertainty} Validation gate: {reason}".strip()
            run.last_error = reason

        # Persist diagnosis
        diag = Diagnosis(
            incident_id=incident_id,
            run_id=run.id,
            hypothesis=hypothesis,
            confidence_label=confidence_label,
            uncertainty=uncertainty,
            suggested_direction=suggested_dir,
            evidence_json=json.dumps(normalized_evidence),
            status=diagnosis_status,
        )
        self.session.add(diag)

        await self._record_execution(
            run,
            "diagnosis",
            "error" if validation_errors else "completed",
            incident.repository_revision,
            error_json=json.dumps({"errors": validation_errors}) if validation_errors else None,
            duration_ms=duration_ms,
        )

        if diagnosis_status == "manual_review":
            await self._transition(
                incident,
                run,
                "manual_review",
                payload={
                    "reason": "; ".join(validation_errors)
                    if validation_errors
                    else "No supported evidence found or uncertainty too high."
                },
            )
        else:
            await self._transition(
                incident, run, "awaiting_diagnosis_review", payload={"hypothesis": hypothesis, "review_required": True}
            )

        await self.session.commit()
        return {
            "stage": "diagnosing",
            "status": "awaiting_diagnosis_review" if diagnosis_status == "completed" else "manual_review",
            "data": data,
            "validation_errors": validation_errors,
        }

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
        from sqlalchemy import select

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
        is_final = decision in {"approve", "reject"}
        record = DiagnosisReviewDecision(
            incident_id=incident_id,
            run_id=run_id,
            diagnosis_id=diagnosis_id,
            repository_revision=repository_revision,
            diagnosis_sha256=diagnosis_sha256,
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
        if decision == "approve":
            await self._transition(
                incident,
                run,
                "diagnosis_approved",
                actor_id=actor_id,
                payload={"diagnosis_id": diagnosis_id, "review_id": record.id},
            )
        elif decision == "reject":
            await self._transition(
                incident,
                run,
                "manual_review",
                actor_id=actor_id,
                payload={
                    "diagnosis_id": diagnosis_id,
                    "review_id": record.id,
                    "reason": reason or "Diagnosis rejected by reviewer.",
                },
            )
        else:
            await self._emit_event(
                incident_id=incident_id,
                run_id=run_id,
                event_type="diagnosis_review_requested",
                actor_type="human",
                actor_id=actor_id,
                payload={"diagnosis_id": diagnosis_id, "review_id": record.id, "reason": reason},
            )
        await self.session.commit()
        await self.session.refresh(record)
        return record

    async def _is_verified_repair_candidate(self, candidate: PatchCandidate) -> bool:
        artifact = await self.session.get(Artifact, candidate.diff_artifact_id) if candidate.diff_artifact_id else None
        return artifact is not None and artifact.kind == "diff" and artifact.is_immutable

    @staticmethod
    def _repair_candidate_identity(candidate: PatchCandidate) -> dict[str, Any]:
        return {
            "candidate_id": candidate.id,
            "artifact_id": candidate.diff_artifact_id,
            "base_revision": candidate.base_revision,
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
        expected = self._repair_candidate_identity(candidate)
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
            if artifact.storage_key != legacy_key or candidate.patch_hash != legacy_hash or artifact.sha256 != legacy_hash:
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
        data = DiagnosisInfo.model_validate({
            "incident_id": diagnosis.incident_id, "run_id": diagnosis.run_id,
            "status": diagnosis.status, "hypothesis": diagnosis.hypothesis,
            "confidence_label": diagnosis.confidence_label, "uncertainty": diagnosis.uncertainty,
            "suggested_direction": diagnosis.suggested_direction, "evidence": evidence,
        })
        approved_hash = compute_diagnosis_result_sha256(
            **data.model_dump(exclude={"evidence"}),
            repository_revision=scope.repository_revision,
            evidence=evidence,
        )
        if (
            data.status != "completed" or not data.evidence
            or (diagnosis.application_id, diagnosis.repository_id, diagnosis.revision_id,
                diagnosis.repository_revision, diagnosis.snapshot_id, diagnosis.result_sha256)
            != (scope.application_id, scope.repository_id, scope.revision_id,
                scope.repository_revision, scope.snapshot_id, approved_hash)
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
            validation = await self.session.scalar(
                select(ValidationResult).where(ValidationResult.candidate_id == prior.id)
                .order_by(ValidationResult.created_at.desc(), ValidationResult.id.desc()).limit(1)
            )
            if (
                prior.status != "failed"
                or prior.base_revision != scope.repository_revision
                or not await self._is_verified_repair_candidate(prior)
                or digest(prior.diff_content.encode("utf-8")) != prior.patch_hash
                or validation is None or validation.status != "failed"
                or validation.patch_hash != prior.patch_hash
            ):
                raise SnapshotError("Retry requires matching failed Testing feedback")

            # Forward structured outcomes only. Raw test evidence can contain secrets.
            raw_checks = json.loads(validation.checks_json)
            # Prioritize failed checks when the bounded handoff drops records.
            selected = sorted(enumerate(raw_checks, 1), key=lambda item: item[1]["status"] != "failed")[:4]
            checks = [
                {"name": f"check_{index}", "status": "not_run" if check["status"] == "skipped" else check["status"],
                 "exit_code": check["exit_code"], "evidence": ""}
                for index, check in selected
            ]
            if not any(check["status"] == "failed" for check in checks):
                raise SnapshotError("Retry requires a recorded failed check")
            feedback = TestingFeedback(
                candidate_id=prior.id, patch_hash=prior.patch_hash, base_revision=prior.base_revision,
                status="failed", checks=checks,
            )

        source_context, snapshot = await read_repair_snapshot(self.session, scope, agent.snapshot_policy)
        request = RepairRequest(
            application_id=scope.application_id, incident_id=scope.incident_id, run_id=scope.run_id,
            diagnosis=data, source_context=source_context, revision_attempt=len(attempts), testing_feedback=feedback,
        )
        return {"repair_request": request, "repair_snapshot": snapshot}

    async def run_repair_stage(self, incident_id: str) -> dict[str, Any]:
        """Stage 2: Run the Repair Agent with timeout, hash verification, and diff validation."""
        import asyncio

        from sqlalchemy import select, update

        incident, run = await self._get_incident_and_run(incident_id)
        agent = self.registry.get(AgentType.REPAIR)
        real_repair = isinstance(agent, RegisteredRepairAgent)
        latest_diag = await self.session.scalar(
            select(Diagnosis)
            .where(Diagnosis.incident_id == incident_id, Diagnosis.run_id == run.id)
            .order_by(Diagnosis.created_at.desc(), Diagnosis.id.desc())
            .limit(1)
        )
        if latest_diag is None or latest_diag.review_status != "approved":
            from ..core.errors import DiagnosisApprovalRequiredError

            raise DiagnosisApprovalRequiredError()
        if run.state != "generating_patch":
            await self._transition(incident, run, "generating_patch")

        # Check retry limit
        all_candidates = (
            await self.session.scalars(select(PatchCandidate).where(PatchCandidate.incident_id == incident_id))
        ).all()

        from ..core.config import get_settings

        settings = get_settings()
        attempts = [candidate for candidate in all_candidates if candidate.run_id == run.id] if real_repair else all_candidates
        if len(attempts) >= settings.max_candidate_revisions:
            await self._transition(
                incident,
                run,
                "unresolved",
                payload={"reason": f"Max {settings.max_candidate_revisions} candidate revisions reached."},
            )
            await self.session.commit()
            return {"stage": "generating_patch", "status": "unresolved", "reason": "Max retries reached."}

        diag_context = {
            "hypothesis": latest_diag.hypothesis,
            "suggested_direction": latest_diag.suggested_direction,
        }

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
            },
        )
        timed_out = False
        scope = None
        diagnosis_id = latest_diag.id
        diagnosis_hash = latest_diag.result_sha256
        last_version = max((candidate.version for candidate in all_candidates), default=0)
        try:
            if real_repair:
                scope = RepairSnapshotScope.from_incident(incident, run.id)
                inp.extra.update(await self._prepare_repair_input(agent, scope, latest_diag, attempts))
                # Detach the verified request and release the database transaction before inference.
                await self.session.commit()
            else:
                if latest_diag.invocation_id:
                    raise SnapshotError("Trusted Diagnosis requires configured Repair.")
                diag_context["evidence"] = json.loads(latest_diag.evidence_json)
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

        if real_repair and scope is not None and "repair_request" in inp.extra:
            active = select(Incident.id).where(
                Incident.id == scope.incident_id,
                Incident.active_run_id == scope.run_id,
                Incident.application_id == scope.application_id,
                Incident.repository_id == scope.repository_id,
                Incident.revision_id == scope.revision_id,
                Incident.snapshot_id == scope.snapshot_id,
                Incident.repository_revision == scope.repository_revision,
            ).exists()
            registered = select(RegisteredRevision.id).join(
                Repository, Repository.id == RegisteredRevision.repository_id
            ).where(
                RegisteredRevision.id == scope.revision_id,
                RegisteredRevision.application_id == scope.application_id,
                RegisteredRevision.repository_id == scope.repository_id,
                RegisteredRevision.snapshot_id == scope.snapshot_id,
                RegisteredRevision.repository_revision == scope.repository_revision,
                RegisteredRevision.status == "active",
                Repository.status == "active",
            ).exists()
            approved = select(Diagnosis.id).where(
                Diagnosis.id == diagnosis_id, Diagnosis.run_id == scope.run_id,
                Diagnosis.review_status == "approved", Diagnosis.result_sha256 == diagnosis_hash,
            ).exists()
            newer = select(PatchCandidate.id).where(
                PatchCandidate.incident_id == scope.incident_id, PatchCandidate.version > last_version
            ).exists()
            claim = await self.session.execute(
                update(IncidentRun)
                .where(IncidentRun.id == scope.run_id, IncidentRun.state == "generating_patch",
                       active, registered, approved, ~newer)
                .values(state="generating_patch")
                .execution_options(synchronize_session=False)
            )
            if claim.rowcount != 1:
                await self.session.rollback()
                raise ConflictError("Repair result is stale or the run has already advanced.")

        duration_ms = int((datetime.now(UTC) - start).total_seconds() * 1000)

        if not output.success or not isinstance(output.data, dict):
            err_msg = output.error or "Repair Agent returned invalid output."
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
            if data.get("verification_status") != "verified" or not computed_hash or supplied_hash != computed_hash:
                validation_errors.append("Repair verification or exact patch identity is missing.")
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

        version = last_version + 1

        # Create artifact for the diff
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
            incident_id=incident_id,
            run_id=run.id,
            version=version,
            base_revision=base_revision,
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
            payload["repair_provenance"] = self._repair_candidate_identity(candidate)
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

    async def _claim_candidate_stage(self, incident: Incident, run: IncidentRun, state: str) -> None:
        """Serialize the acceptance read and write on the shared SQLite database."""
        from sqlalchemy import select, update

        active_run = (
            select(IncidentRun.id)
            .where(
                IncidentRun.id == run.id,
                IncidentRun.incident_id == incident.id,
                IncidentRun.state == state,
                IncidentRun.finished_at.is_(None),
            )
            .exists()
        )
        claim = await self.session.execute(
            update(Incident)
            .where(Incident.id == incident.id, Incident.active_run_id == run.id, Incident.status == state, active_run)
            .values(status=state)
            .execution_options(synchronize_session=False)
        )
        if claim.rowcount != 1:
            raise ConflictError("Patch workflow state changed concurrently.")
        await self.session.refresh(incident)
        await self.session.refresh(run)

    async def run_testing_stage(self, incident_id: str) -> dict[str, Any]:
        """Stage 3: Run the Testing Agent with strict schema, check, and exit-code validation."""
        import asyncio

        from sqlalchemy import select

        incident, run = await self._get_incident_and_run(incident_id)
        if run.state != "validating":
            await self._transition(incident, run, "validating")

        candidate = await self._latest_run_candidate(incident_id, run.id)
        if candidate is None:
            await self._transition(
                incident, run, "manual_review", payload={"reason": "No patch candidate available for testing."}
            )
            await self.session.commit()
            return {"stage": "validating", "status": "manual_review", "error": "No candidate."}

        agent = self.registry.get(AgentType.TESTING)
        try:
            exact_repair = await self._check_repair_candidate_provenance(candidate, incident, run)
            if exact_repair and getattr(agent, "is_stub", False):
                raise ConflictError("Verified Repair candidate requires real Testing.")
        except ConflictError as exc:
            reason = exc.message
            await self._transition(incident, run, "manual_review", payload={"reason": reason})
            await self.session.commit()
            return {"stage": "validating", "status": "manual_review", "error": reason}

        start = datetime.now(UTC)
        inp = AgentInput(
            incident_id=incident_id,
            run_id=run.id,
            repository_revision=incident.repository_revision,
            extra={
                "candidate_id": candidate.id,
                "patch_hash": candidate.patch_hash,
                "base_revision": candidate.base_revision,
                "diff": candidate.diff_content,
                "changed_files": json.loads(candidate.changed_files_json),
            },
        )
        submitted = self._testing_candidate_identity(candidate)
        submitted_scope = (
            incident.application_id,
            incident.repository_id,
            incident.revision_id,
            incident.snapshot_id,
            incident.repository_revision,
            run.attempt,
        )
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

        try:
            await self._claim_candidate_stage(incident, run, "validating")
            candidate = await self._latest_run_candidate(incident_id, run.id)
            if (
                candidate is None
                or self._testing_candidate_identity(candidate) != submitted
                or (
                    incident.application_id,
                    incident.repository_id,
                    incident.revision_id,
                    incident.snapshot_id,
                    incident.repository_revision,
                    run.attempt,
                )
                != submitted_scope
                or await self._check_repair_candidate_provenance(candidate, incident, run) != exact_repair
            ):
                raise ConflictError("Testing result no longer matches the current patch candidate.")
        except ConflictError:
            await self.session.rollback()
            raise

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
            != (candidate.id, candidate.patch_hash, candidate.base_revision)
        ):
            validation_errors.append("Testing must attest the exact candidate and must be non-simulated.")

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

        all_passed = (
            output.success
            and not validation_errors
            and test_status == "passed"
            and len(checks) > 0
            and all(c["status"] == "passed" and c["exit_code"] == 0 and bool(c["evidence"]) for c in checks)
        )

        if exact_repair and test_status == "passed" and not all_passed:
            test_status = "error"

        # Persist validation result
        validation = ValidationResult(
            candidate_id=candidate.id,
            patch_hash=candidate.patch_hash,
            status="passed" if all_passed else test_status,
            checks_json=json.dumps(checks),
            environment_id=str(data.get("environment_id") or f"sandbox_{candidate.id}"),
            duration_ms=int(data.get("duration_ms", duration_ms) or duration_ms),
        )
        self.session.add(validation)

        if all_passed:
            candidate.status = "validated"
            await self._record_execution(
                run,
                "testing",
                "completed",
                incident.repository_revision,
                output_artifact_id=validation.id,
                duration_ms=duration_ms,
            )
            await self._transition(
                incident, run, "awaiting_approval", payload={"candidate_id": candidate.id, "test_status": "passed"}
            )
        else:
            candidate.status = "failed"
            err_payload = {"status": test_status, "errors": validation_errors}
            run.last_error = "; ".join(validation_errors) if validation_errors else f"Testing failed: {test_status}"
            await self._record_execution(
                run,
                "testing",
                "error",
                incident.repository_revision,
                error_json=json.dumps(err_payload),
                duration_ms=duration_ms,
            )
            if timed_out:
                await self._transition(
                    incident, run, "timed_out", payload={"reason": output.error or "Testing timed out."}
                )
            elif exact_repair and test_status != "failed":
                await self._transition(incident, run, "manual_review", payload={"reason": run.last_error})
            else:
                # Check retry limit
                from ..core.config import get_settings

                settings = get_settings()
                existing_versions = (
                    await self.session.scalars(select(PatchCandidate).where(PatchCandidate.incident_id == incident_id))
                ).all()
                if exact_repair:
                    existing_versions = [version for version in existing_versions if version.run_id == run.id]
                if len(existing_versions) < settings.max_candidate_revisions:
                    await self._transition(
                        incident,
                        run,
                        "revision_requested",
                        payload={"reason": run.last_error, "attempt": len(existing_versions)},
                    )
                else:
                    await self._transition(
                        incident,
                        run,
                        "unresolved",
                        payload={"reason": "Max candidate revisions reached; testing still failing."},
                    )

        await self.session.commit()
        return {
            "stage": "validating",
            "status": "passed" if all_passed else test_status,
            "all_passed": all_passed,
            "candidate_id": candidate.id,
            "validation_errors": validation_errors,
        }

    async def run_reporting_stage(self, incident_id: str, outcome: str, actor_id: str = "manager") -> dict[str, Any]:
        """Final stage: Generate a report from actual workflow outcomes."""
        from sqlalchemy import select

        incident, run = await self._get_incident_and_run(incident_id)

        start = datetime.now(UTC)
        inp = AgentInput(
            incident_id=incident_id,
            run_id=run.id,
            repository_revision=incident.repository_revision,
            extra={"outcome": outcome},
        )
        output: AgentOutput = await self.registry.dispatch(AgentType.REPORTING, inp)
        duration_ms = int((datetime.now(UTC) - start).total_seconds() * 1000)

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
        from sqlalchemy import select

        from ..core.errors import (
            CandidateStaleError,
            TestsNotPassedError,
        )

        incident, run = await self._get_incident_and_run(incident_id)

        if incident.status != "awaiting_approval":
            raise ConflictError("This incident is not awaiting an approval decision.")

        # Retrieve and verify candidate
        candidate = await self.session.scalar(
            select(PatchCandidate).where(
                PatchCandidate.id == candidate_id,
                PatchCandidate.incident_id == incident_id,
            )
        )
        if not candidate:
            raise NotFoundError("PatchCandidate")

        # Security checks ? server enforces independently of frontend
        if candidate.patch_hash != patch_hash:
            raise CandidateStaleError()
        if candidate.base_revision != base_revision:
            raise CandidateStaleError()
        if candidate.status == "stale":
            raise CandidateStaleError()

        # Verify application revision hasn't changed
        from ..db.models import Application

        app = await self.session.scalar(select(Application).where(Application.id == incident.application_id))
        if app and app.repository_revision != base_revision:
            candidate.status = "stale"
            raise CandidateStaleError()

        if decision == "approve":
            try:
                await self._claim_candidate_stage(incident, run, "awaiting_approval")
                candidate = await self._verify_approval_evidence(incident, run, candidate_id, patch_hash, base_revision)
            except (ConflictError, CandidateStaleError, TestsNotPassedError):
                await self.session.rollback()
                raise

        # Atomic optimistic concurrency guard to prevent concurrent approval races
        from sqlalchemy import update

        target_status = "approved" if decision == "approve" else "rejected"
        claim_res = await self.session.execute(
            update(Incident)
            .where(Incident.id == incident_id, Incident.status == "awaiting_approval")
            .values(status=target_status, current_stage=target_status)
        )
        if claim_res.rowcount != 1:
            await self.session.rollback()
            raise ConflictError("Approval decision already processed or incident state changed concurrently.")

        from ..db.models import ApprovalDecision

        decision_record = ApprovalDecision(
            incident_id=incident_id,
            candidate_id=candidate_id,
            patch_hash=patch_hash,
            base_revision=base_revision,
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

    async def _verify_approval_evidence(
        self, incident: Incident, run: IncidentRun, candidate_id: str, patch_hash: str, base_revision: str
    ) -> PatchCandidate:
        from sqlalchemy import select

        from ..core.errors import CandidateStaleError, TestsNotPassedError
        from ..db.models import Application

        candidate = await self._latest_run_candidate(incident.id, run.id)
        app = await self.session.get(Application, incident.application_id, populate_existing=True)
        if (
            candidate is None
            or candidate.id != candidate_id
            or candidate.status != "validated"
            or candidate.patch_hash != patch_hash
            or candidate.base_revision != base_revision
            or incident.repository_revision != base_revision
            or app is None
            or app.repository_revision != base_revision
        ):
            raise CandidateStaleError()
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
        if (
            validation.created_at < candidate.created_at
            or validation.status != "passed"
            or validation.patch_hash != candidate.patch_hash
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
        return candidate

    async def apply_approved_patch(
        self,
        incident_id: str,
        candidate_id: str,
        patch_hash: str,
        base_revision: str,
    ) -> dict[str, Any]:
        """Controlled local application – enforces all safety invariants and concurrency locks."""
        from sqlalchemy import select, update

        from ..core.errors import ApprovalRequiredError, CandidateStaleError, TestsNotPassedError
        from ..db.models import Application, ApprovalDecision
        from ..services.apply import PatchApplicationService

        incident, run = await self._get_incident_and_run(incident_id)

        if incident.status != "approved":
            raise ApprovalRequiredError()

        candidate = await self.session.scalar(
            select(PatchCandidate).where(
                PatchCandidate.id == candidate_id,
                PatchCandidate.incident_id == incident_id,
            )
        )
        if not candidate:
            raise NotFoundError("PatchCandidate")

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

        # Verify approval decision exists
        approval = await self.session.scalar(
            select(ApprovalDecision).where(
                ApprovalDecision.incident_id == incident_id,
                ApprovalDecision.candidate_id == candidate_id,
                ApprovalDecision.patch_hash == patch_hash,
                ApprovalDecision.base_revision == base_revision,
                ApprovalDecision.decision == "approve",
            )
        )
        if not approval:
            raise ApprovalRequiredError()

        # Re-verify tests passed
        latest_validation = await self.session.scalar(
            select(ValidationResult)
            .where(ValidationResult.candidate_id == candidate_id)
            .order_by(ValidationResult.created_at.desc())
        )
        if not latest_validation or latest_validation.status != "passed":
            raise TestsNotPassedError()

        # Atomic optimistic lock to prevent concurrent patch application races
        claim_res = await self.session.execute(
            update(Incident)
            .where(Incident.id == incident_id, Incident.status == "approved")
            .values(status="applying", current_stage="applying")
        )
        if claim_res.rowcount != 1:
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
