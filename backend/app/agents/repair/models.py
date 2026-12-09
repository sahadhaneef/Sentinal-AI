"""Internal Repair Agent contracts for a single generation attempt."""

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

NonEmpty = Annotated[str, StringConstraints(min_length=1)]
Sha256 = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
PositiveInt = Annotated[int, Field(gt=0)]
NonNegativeInt = Annotated[int, Field(ge=0)]


class RepairModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DiagnosisEvidence(RepairModel):
    file_path: NonEmpty
    symbol: str
    start_line: PositiveInt
    end_line: PositiveInt
    repository_revision: NonEmpty
    artifact_id: NonEmpty
    excerpt: str

    @model_validator(mode="after")
    def check_line_range(self) -> Self:
        if self.end_line < self.start_line:
            raise ValueError("Evidence end_line must be at or after start_line")
        return self


class DiagnosisInfo(RepairModel):
    """Diagnosis-owned handoff, aligned with the frontend diagnosis shape."""

    incident_id: NonEmpty
    run_id: NonEmpty
    status: Literal["completed", "manual_review"]
    hypothesis: str
    confidence_label: Literal["low", "medium", "high"]
    uncertainty: str
    suggested_direction: str
    evidence: tuple[DiagnosisEvidence, ...]


class SourceFile(RepairModel):
    """Trusted snapshot content for one file and the digest of its source bytes."""

    file_path: NonEmpty
    content: str
    content_hash: Sha256


class SourceContext(RepairModel):
    """Manager-supplied source snapshot and permitted file modification scope."""

    base_revision: NonEmpty
    files: tuple[SourceFile, ...] = Field(min_length=1)
    allowed_files: tuple[NonEmpty, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def check_file_scope(self) -> Self:
        snapshot_paths = {file.file_path for file in self.files}
        if len(snapshot_paths) != len(self.files):
            raise ValueError("Source context contains duplicate file paths")
        if len(set(self.allowed_files)) != len(self.allowed_files):
            raise ValueError("Allowed files contains duplicate file paths")
        if not set(self.allowed_files).issubset(snapshot_paths):
            raise ValueError("Allowed files must be present in the source snapshot")
        return self


CheckStatus = Literal["passed", "failed", "error", "timeout", "not_run"]


class TestCheckFeedback(RepairModel):
    name: NonEmpty
    status: CheckStatus
    exit_code: int | None
    evidence: str


class TestingFeedback(RepairModel):
    """Manager-forwarded feedback from Testing for a prior candidate."""

    candidate_id: NonEmpty
    patch_hash: Sha256
    base_revision: NonEmpty
    status: CheckStatus
    checks: tuple[TestCheckFeedback, ...]


class RepairRequest(RepairModel):
    """Manager-owned invocation metadata plus the Diagnosis and Testing handoffs."""

    application_id: NonEmpty
    incident_id: NonEmpty
    run_id: NonEmpty
    diagnosis: DiagnosisInfo
    source_context: SourceContext
    revision_attempt: NonNegativeInt = 0
    testing_feedback: TestingFeedback | None = None

    @model_validator(mode="after")
    def check_handoff_identity(self) -> Self:
        if (self.incident_id, self.run_id) != (
            self.diagnosis.incident_id,
            self.diagnosis.run_id,
        ):
            raise ValueError("Diagnosis must match the repair incident and run")
        base_revision = self.source_context.base_revision
        if any(
            evidence.repository_revision != base_revision
            for evidence in self.diagnosis.evidence
        ):
            raise ValueError("Diagnosis evidence must match the source base revision")
        feedback = self.testing_feedback
        if feedback is not None:
            if self.revision_attempt == 0:
                raise ValueError("Testing feedback requires a revision attempt")
            if feedback.base_revision != base_revision:
                raise ValueError("Testing feedback must match the source base revision")
        return self


class RepairProposal(RepairModel):
    """Repair-owned result before the Manager assigns persistence metadata."""

    kind: Literal["proposal"] = "proposal"
    verification_status: Literal["unverified", "verified"] = "unverified"
    base_revision: NonEmpty
    patch_hash: Sha256
    changed_files: tuple[NonEmpty, ...] = Field(min_length=1)
    diff: NonEmpty
    rationale: NonEmpty


class RepairErrorCode(StrEnum):
    MANUAL_REVIEW = "MANUAL_REVIEW"
    INVALID_INPUT = "INVALID_INPUT"
    PROVIDER_ERROR = "PROVIDER_ERROR"
    INVALID_PROPOSAL = "INVALID_PROPOSAL"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class RepairError(RepairModel):
    """A structured failure with a message safe to pass to the Manager."""

    kind: Literal["error"] = "error"
    code: RepairErrorCode
    message: NonEmpty


RepairResult = Annotated[RepairProposal | RepairError, Field(discriminator="kind")]
