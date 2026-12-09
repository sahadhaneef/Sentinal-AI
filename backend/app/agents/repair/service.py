"""Generate and verify a repair proposal from one provider response."""

import json
from typing import Annotated

from pydantic import StringConstraints, ValidationError

from .integrity import SnapshotError, SnapshotResolver, digest, verified_sources
from .models import (
    RepairError,
    RepairErrorCode,
    RepairModel,
    RepairProposal,
    RepairRequest,
    RepairResult,
)
from .patch_validation import changed_files
from .prompt import build_prompt
from .provider import LLMProvider, ProviderError

NonBlank = Annotated[str, StringConstraints(strict=True, pattern=r"\S")]
Rationale = Annotated[NonBlank, StringConstraints(max_length=2_000)]
_MAX_RESPONSE_CHARS = 512_000


class _ModelProposal(RepairModel):
    diff: NonBlank
    rationale: Rationale


class RepairAgentService:
    """Manager-facing implementation of the RepairAgent protocol."""

    def __init__(
        self,
        provider: LLMProvider,
        *,
        snapshot_resolver: SnapshotResolver | None = None,
    ) -> None:
        self._provider = provider
        self._snapshot_resolver = snapshot_resolver

    async def propose(self, request: RepairRequest) -> RepairResult:
        if not isinstance(request, RepairRequest):
            return _invalid_request()
        try:
            try:
                # Revalidate fields that callers may have changed with model_copy.
                request = RepairRequest.model_validate(
                    request.model_dump(warnings=False)
                )
            except ValidationError:
                return _invalid_request()
            return await self._propose(request)
        except Exception:  # noqa: BLE001 -- Sanitize unexpected handoff failures.
            # Cancellation propagates because it inherits from BaseException.
            return _internal_error()

    async def _propose(self, request: RepairRequest) -> RepairResult:
        if request.diagnosis.status == "manual_review":
            return RepairError(
                code=RepairErrorCode.MANUAL_REVIEW,
                message="The diagnosis requires manual review.",
            )

        try:
            if self._snapshot_resolver is None:
                raise SnapshotError("Snapshot resolver unavailable")
            snapshot = await self._snapshot_resolver.resolve(
                request.application_id, request.incident_id, request.run_id
            )
            sources = verified_sources(request, snapshot)
        except (SnapshotError, OSError):
            return RepairError(
                code=RepairErrorCode.INVALID_INPUT,
                message="The trusted source snapshot could not be verified.",
            )

        try:
            response = await self._provider.complete(build_prompt(request))
        except ProviderError as error:
            return RepairError(
                code=RepairErrorCode.PROVIDER_ERROR,
                message=f"Repair provider failed ({error.code.value}).",
            )

        try:
            if not isinstance(response, str) or len(response) > _MAX_RESPONSE_CHARS:
                raise ValueError("Invalid provider response")
            data = json.loads(response, object_pairs_hook=_unique_fields)
            proposal = _ModelProposal.model_validate(data)
            patch_bytes = proposal.diff.encode("utf-8")
            paths = changed_files(patch_bytes, sources)
        except (ValueError, RecursionError):
            return RepairError(
                code=RepairErrorCode.INVALID_PROPOSAL,
                message="The provider did not return a usable repair proposal.",
            )

        return RepairProposal(
            verification_status="verified",
            base_revision=snapshot.base_revision,
            patch_hash=digest(patch_bytes),
            changed_files=paths,
            diff=proposal.diff,
            rationale=proposal.rationale.strip(),
        )


def _invalid_request() -> RepairError:
    return RepairError(
        code=RepairErrorCode.INVALID_INPUT,
        message="The repair request could not be validated.",
    )


def _internal_error() -> RepairError:
    return RepairError(
        code=RepairErrorCode.INTERNAL_ERROR,
        message="The repair attempt failed unexpectedly.",
    )


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields: dict[str, object] = {}
    for name, value in pairs:
        if name in fields:
            raise ValueError("Duplicate JSON field")
        fields[name] = value
    return fields
