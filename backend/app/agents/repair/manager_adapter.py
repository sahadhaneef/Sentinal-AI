"""Bridge the Manager registry to the standalone Repair Agent."""

from importlib import import_module
from time import monotonic

from ...services.repair_snapshot import RepairSnapshotScope, SnapshotPolicy
from ...trust.contracts import RepairCandidateDTO, RepairDispatchDTO, TrustContextDTO
from ..registry import AgentInput, AgentOutput, AgentProtocol, AgentType, get_registry
from .integrity import SnapshotError, TrustedSnapshot
from .models import RepairError, RepairRequest
from .provider import LLMProvider
from .service import RepairAgentService


def configure_repair_from_settings() -> None:
    from ...core.config import get_settings

    entrypoint = (get_settings().repair_snapshot_policy_entrypoint or "").strip()
    if not entrypoint:
        return
    module, separator, name = entrypoint.partition(":")
    if not separator or not module or not name:
        raise ValueError("Repair snapshot policy must use module.path:callable format.")
    policy = getattr(import_module(module), name)
    if not callable(policy):
        raise ValueError("Repair snapshot policy must be callable.")

    from .groq_provider import GroqProvider

    get_registry().register(RegisteredRepairAgent(GroqProvider(), policy))


class _DetachedResolver:
    def __init__(self, snapshot: TrustedSnapshot) -> None:
        self.snapshot = snapshot

    async def resolve(self, application_id: str, incident_id: str, run_id: str) -> TrustedSnapshot:
        snapshot = self.snapshot
        if (application_id, incident_id, run_id) != (snapshot.application_id, snapshot.incident_id, snapshot.run_id):
            raise SnapshotError("Repair snapshot scope does not match")
        return snapshot


class RegisteredRepairAgent(AgentProtocol):
    agent_type = AgentType.REPAIR
    name = "Repair Agent"
    owner = "Yadhulakshmi"
    responsibility = "Proposes patches verified against an authorized immutable snapshot."
    inputs = ["Approved diagnosis", "Trusted snapshot", "Optional Testing feedback"]
    outputs = ["Verified candidate or typed failure"]

    def __init__(self, provider: LLMProvider, snapshot_policy: SnapshotPolicy) -> None:
        self._provider = provider
        self.snapshot_policy = snapshot_policy

    async def execute(self, inp: AgentInput) -> AgentOutput:
        started = monotonic()
        request = inp.extra.get("repair_request")
        snapshot = inp.extra.get("repair_snapshot")
        if (
            not isinstance(request, RepairRequest)
            or not isinstance(snapshot, TrustedSnapshot)
            or (request.incident_id, request.run_id, request.source_context.base_revision)
            != (inp.incident_id, inp.run_id, inp.repository_revision)
        ):
            return AgentOutput(success=False, error="INVALID_INPUT: Repair handoff is incomplete.")
        try:
            dispatch = RepairDispatchDTO.model_validate(
                {key: inp.extra.get(key) for key in RepairDispatchDTO.model_fields}
            )
        except ValueError:
            return AgentOutput(success=False, error="INVALID_INPUT: Repair dispatch identity is invalid.")
        bound_trust = inp.extra.get("repair_snapshot_trust")
        scope = inp.extra.get("repair_snapshot_scope")
        if (
            not isinstance(bound_trust, TrustContextDTO)
            or bound_trust != dispatch.trust_context
            or not isinstance(scope, RepairSnapshotScope)
            or (
                scope.application_id,
                scope.repository_id,
                scope.revision_id,
                scope.repository_revision,
                scope.snapshot_id,
                scope.incident_id,
                scope.run_id,
            )
            != (
                bound_trust.application_id,
                bound_trust.repository_id,
                bound_trust.revision_id,
                bound_trust.repository_revision,
                bound_trust.snapshot_id,
                dispatch.incident_id,
                dispatch.workflow_run_id,
            )
            or dispatch.incident_id != request.incident_id
            or dispatch.workflow_run_id != request.run_id
            or bound_trust.application_id != request.application_id
            or bound_trust.repository_revision != snapshot.base_revision
        ):
            return AgentOutput(success=False, error="INVALID_INPUT: Repair trust scope is inconsistent.")
        result = await RepairAgentService(self._provider, snapshot_resolver=_DetachedResolver(snapshot)).propose(
            request
        )
        elapsed = int((monotonic() - started) * 1000)
        if isinstance(result, RepairError):
            return AgentOutput(success=False, error=f"{result.code.value}: {result.message}", duration_ms=elapsed)
        if result.verification_status != "verified":
            return AgentOutput(
                success=False, error="INVALID_PROPOSAL: Repair verification required.", duration_ms=elapsed
            )
        candidate = RepairCandidateDTO(
            **dispatch.model_dump(exclude={"accepted_diagnosis_id", "diagnosis_sha256"}),
            patch_hash=result.patch_hash,
            base_revision=result.base_revision,
            diff=result.diff,
            changed_files=list(result.changed_files),
            rationale=result.rationale,
        )
        return AgentOutput(success=True, data=candidate.model_dump(mode="json"), duration_ms=elapsed)
