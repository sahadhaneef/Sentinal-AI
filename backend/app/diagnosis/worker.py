"""Manager-side real Diagnosis worker protocol, outcome DTOs, and registration adapter."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from time import monotonic
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from ..agents.registry import AgentInput, AgentOutput, AgentProtocol, AgentStatus, AgentType
from ..trust.contracts import TrustContextDTO
from .contracts import (
    AuthoritativeArtifactMetadataReader,
    EvidenceCitationDTO,
    InvocationAdmissionDTO,
    RegisteredRevisionReader,
    ScopedIncidentArtifactReader,
    ScopedManifestReader,
    ScopedSourceFileReader,
)


class DiagnosisFailureKind(StrEnum):
    TRANSIENT_PROVIDER = "transient_provider"
    NETWORK = "temporary_network"
    PROVIDER_TIMEOUT = "provider_timeout"
    CONFIGURATION = "configuration"
    PROVIDER_RESPONSE = "invalid_provider_response"
    PROVIDER_UNKNOWN = "unclassified_provider_failure"
    INVALID_REQUEST = "invalid_request"
    CONTEXT = "context_unavailable"
    REVISION = "invalid_revision"
    ARTIFACT = "invalid_artifact"
    INSUFFICIENT = "insufficient_evidence"
    CONFLICT = "conflicting_evidence"
    CITATION = "invalid_citation"
    CANCELLED = "cancelled"
    DEADLINE = "stage_timeout"
    STARTUP = "worker_startup_failure"
    WORKER = "worker_process_failure"
    BUSY = "worker_capacity"

    @property
    def retry_eligible(self) -> bool:
        """Manager allows at most one retry only for transient provider/network/timeout errors."""
        return self in {
            DiagnosisFailureKind.TRANSIENT_PROVIDER,
            DiagnosisFailureKind.NETWORK,
            DiagnosisFailureKind.PROVIDER_TIMEOUT,
        }


class TrustedDiagnosisContext(BaseModel):
    """Detached sanitized incident context passed to a trusted Diagnosis worker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    incident_id: str
    run_id: str
    application_id: str
    repository_revision: str
    error_type: str = ""
    error_message: str = ""
    source_log: str = ""
    source_log_artifact_id: str | None = None


@dataclass(frozen=True)
class DiagnosisReadersBundle:
    """Synchronous detached/scoped reader bundle passed to the Diagnosis worker."""

    revisions: RegisteredRevisionReader
    manifests: ScopedManifestReader
    sources: ScopedSourceFileReader
    artifact_metadata: AuthoritativeArtifactMetadataReader
    artifacts: ScopedIncidentArtifactReader


class TrustedDiagnosisOutcome(BaseModel):
    """Structured Diagnosis worker result and full provenance returned to Manager."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["completed", "manual_review"] = "manual_review"
    outcome: Literal["diagnosed", "manual_review", "insufficient_evidence"] = "manual_review"
    incident_id: str
    run_id: str
    application_id: str
    repository_revision: str
    snapshot_id: str
    invocation_id: str
    execution_id: str
    trust_context: TrustContextDTO
    hypothesis: str = ""
    confidence_label: Literal["low", "medium", "high"] = "low"
    uncertainty: str = ""
    suggested_direction: str = ""
    evidence: list[EvidenceCitationDTO] = Field(default_factory=list)
    symbols: dict[str, str] = Field(default_factory=dict)
    hypotheses: list[dict[str, Any]] = Field(default_factory=list)
    facts: list[dict[str, Any]] = Field(default_factory=list)
    citations: list[dict[str, Any]] = Field(default_factory=list)
    provider: str = "diagnosis"
    used_test_fallback: bool = False
    audit_event_id: str | None = None
    query_hash: str | None = None
    embedding_profile: str | None = None
    retrieval_status: str = "not_requested"
    retrieval_reason: str = ""
    semantic_used: bool = False
    quality_issues: list[dict[str, Any]] = Field(default_factory=list)
    verified_evidence_ids: list[str] = Field(default_factory=list)
    failure_kind: DiagnosisFailureKind | None = None
    error_code: str | None = None
    error_message: str | None = None
    duration_ms: int = Field(default=0, ge=0)


class TrustedDiagnosisWorker(Protocol):
    """Protocol implemented by a real Diagnosis worker or adapter."""

    worker_kind: str

    async def diagnose(
        self,
        admission: InvocationAdmissionDTO,
        readers: DiagnosisReadersBundle,
        context: TrustedDiagnosisContext,
        *,
        request_timeout_seconds: float | None = None,
    ) -> TrustedDiagnosisOutcome:
        """Execute isolated diagnosis over detached readers within the admitted deadline."""


class ExternalDiagnosisWorkerAdapter:
    """Adapter bridging an external Diagnosis worker callable (e.g. IsolatedDiagnosisWorker)
    into Manager's `TrustedDiagnosisWorker` contract without copying Diagnosis modules.
    """

    def __init__(
        self,
        worker_fn: Callable[
            [InvocationAdmissionDTO, DiagnosisReadersBundle, TrustedDiagnosisContext],
            Awaitable[Any],
        ],
        *,
        worker_kind: str = "diagnosis_isolated_v1",
    ) -> None:
        self._worker_fn = worker_fn
        self.worker_kind = worker_kind

    async def diagnose(
        self,
        admission: InvocationAdmissionDTO,
        readers: DiagnosisReadersBundle,
        context: TrustedDiagnosisContext,
        *,
        request_timeout_seconds: float | None = None,
    ) -> TrustedDiagnosisOutcome:
        started = monotonic()
        timeout = request_timeout_seconds
        try:
            parameters = inspect.signature(self._worker_fn).parameters
        except (TypeError, ValueError):
            parameters = {}
        supports_timeout = "request_timeout_seconds" in parameters or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
        )
        if timeout is not None and not supports_timeout:
            raise TypeError("Configured Diagnosis worker must accept request_timeout_seconds.")
        request = self._worker_fn(
            admission,
            readers,
            context,
            **({"request_timeout_seconds": timeout} if supports_timeout else {}),
        )
        # Provider timeout is configuration. The supervisor owns the total
        # invocation deadline around this complete worker call.
        raw = await request
        elapsed_ms = max(0, int((monotonic() - started) * 1000))
        if isinstance(raw, TrustedDiagnosisOutcome):
            return raw

        # Support Diagno-Agent WorkerOutcome-shaped objects (quality + failure)
        if hasattr(raw, "quality") or hasattr(raw, "failure"):
            return _translate_worker_outcome(raw, admission, elapsed_ms)

        if isinstance(raw, dict):
            return TrustedDiagnosisOutcome.model_validate(raw)

        raise TypeError("Unsupported Diagnosis worker return type.")


def _translate_worker_outcome(
    raw: Any,
    admission: InvocationAdmissionDTO,
    elapsed_ms: int,
) -> TrustedDiagnosisOutcome:
    failure = getattr(raw, "failure", None)
    failure_kind: DiagnosisFailureKind | None = None
    if failure is not None:
        raw_kind = getattr(failure, "kind", None)
        failure_kind = DiagnosisFailureKind(str(getattr(raw_kind, "value", raw_kind)))

    quality = getattr(raw, "quality", None)
    if quality is None:
        return TrustedDiagnosisOutcome(
            status="manual_review",
            outcome="insufficient_evidence",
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
            failure_kind=failure_kind or DiagnosisFailureKind.WORKER,
            error_code=(failure_kind.value if failure_kind else DiagnosisFailureKind.WORKER.value).upper(),
            error_message="Diagnosis worker failed without producing an output.",
            duration_ms=elapsed_ms,
        )

    result = quality.result
    provenance = quality.provenance
    assessment = quality.assessment

    citations: list[EvidenceCitationDTO] = []
    symbols: dict[str, str] = {}
    for ev in getattr(result, "evidence", []) or []:
        ev_dict = ev.model_dump() if hasattr(ev, "model_dump") else dict(ev)
        dto = EvidenceCitationDTO(
            repository_revision=ev_dict["repository_revision"],
            file_path=ev_dict["file_path"],
            artifact_id=ev_dict["artifact_id"],
            start_line=ev_dict["start_line"],
            end_line=ev_dict["end_line"],
            excerpt=ev_dict["excerpt"],
        )
        citations.append(dto)
        if ev_dict.get("symbol"):
            symbols[f"{dto.file_path}:{dto.artifact_id}:{dto.start_line}:{dto.end_line}"] = str(ev_dict["symbol"])

    err = getattr(result, "error", None)
    return TrustedDiagnosisOutcome(
        status=result.status,
        outcome=getattr(result, "outcome", "manual_review"),
        incident_id=result.incident_id,
        run_id=result.run_id,
        application_id=result.application_id,
        repository_revision=result.input_revision,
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
        hypothesis=result.hypothesis,
        confidence_label=result.confidence_label,
        uncertainty=result.uncertainty,
        suggested_direction=result.suggested_direction,
        evidence=citations,
        symbols=symbols,
        hypotheses=[h.model_dump(mode="json") if hasattr(h, "model_dump") else dict(h) for h in result.hypotheses],
        facts=[f.model_dump(mode="json") if hasattr(f, "model_dump") else dict(f) for f in result.facts],
        citations=[c.model_dump(mode="json") if hasattr(c, "model_dump") else dict(c) for c in provenance.citations],
        provider=str(getattr(result, "provider", "diagnosis")),
        used_test_fallback=bool(getattr(result, "used_test_fallback", False)),
        audit_event_id=getattr(quality, "audit_event_id", None),
        query_hash=getattr(provenance, "query_hash", None),
        embedding_profile=getattr(provenance, "embedding_profile", None),
        retrieval_status=str(getattr(provenance, "retrieval_status", "not_requested")),
        retrieval_reason=str(getattr(provenance, "retrieval_reason", "")),
        semantic_used=bool(getattr(provenance, "semantic_used", False)),
        quality_issues=[
            i.model_dump(mode="json") if hasattr(i, "model_dump") else dict(i)
            for i in getattr(assessment, "issues", [])
        ],
        verified_evidence_ids=list(getattr(assessment, "verified_evidence_ids", [])),
        failure_kind=failure_kind,
        error_code=getattr(err, "code", None) if err else None,
        error_message=getattr(err, "message", None) if err else None,
        duration_ms=elapsed_ms,
    )


class RegisteredDiagnosisAgent(AgentProtocol):
    """Real Diagnosis Agent registration wrapper implementing Manager's AgentProtocol."""

    agent_type = AgentType.DIAGNOSIS
    is_stub: bool = False
    inputs = ["Trusted invocation admission, scoped manifest & artifact readers"]
    outputs = ["Citation-verified hypothesis, uncertainty, provenance"]
    timeout_seconds = 120

    def __init__(
        self,
        worker: TrustedDiagnosisWorker,
        *,
        name: str = "Diagnosis Agent",
        owner: str = "Sahad",
        responsibility: str = "Connects errors to revision-bound code evidence with verified Code RAG.",
    ) -> None:
        self.worker = worker
        self.name = name
        self.owner = owner
        self.responsibility = responsibility
        self._status = AgentStatus.IDLE
        self._current_task: str | None = None
        self._last_activity: str | None = None

    @property
    def worker_kind(self) -> str:
        return getattr(self.worker, "worker_kind", "diagnosis_trusted_v1")

    async def execute_trusted(
        self,
        admission: InvocationAdmissionDTO,
        readers: DiagnosisReadersBundle,
        context: TrustedDiagnosisContext,
        *,
        request_timeout_seconds: float | None = None,
    ) -> TrustedDiagnosisOutcome:
        self._status = AgentStatus.RUNNING
        self._current_task = f"Diagnosing {admission.incident_id} ({admission.attempt_number})"
        try:
            method = self.worker.diagnose
            try:
                parameters = inspect.signature(method).parameters
            except (TypeError, ValueError):
                parameters = {}
            supports_timeout = "request_timeout_seconds" in parameters or any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
            )
            if request_timeout_seconds is not None and not supports_timeout:
                raise TypeError("Configured Diagnosis worker must accept request_timeout_seconds.")
            request = method(
                admission,
                readers,
                context,
                **({"request_timeout_seconds": request_timeout_seconds} if supports_timeout else {}),
            )
            outcome = await request
            self._status = AgentStatus.ERROR if outcome.failure_kind else AgentStatus.COMPLETED
            self._last_activity = f"Completed invocation {admission.invocation_id} for {admission.incident_id}"
            return outcome
        except Exception as exc:
            self._status = AgentStatus.ERROR
            self._last_activity = f"Error on {admission.incident_id}: {exc}"
            raise
        finally:
            self._current_task = None

    async def diagnose(
        self,
        admission: InvocationAdmissionDTO,
        readers: DiagnosisReadersBundle,
        context: TrustedDiagnosisContext,
        *,
        request_timeout_seconds: float | None = None,
    ) -> TrustedDiagnosisOutcome:
        return await self.execute_trusted(admission, readers, context, request_timeout_seconds=request_timeout_seconds)

    async def execute(self, inp: AgentInput) -> AgentOutput:
        """AgentProtocol fallback error if invoked directly outside DiagnosisSupervisor."""
        return AgentOutput(
            success=False,
            error="Registered Diagnosis worker must be invoked via DiagnosisSupervisor with trusted admission.",
        )
