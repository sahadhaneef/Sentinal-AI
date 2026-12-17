"""Strict shared trust contracts issued and verified by Manager."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class TrustContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class TrustContextDTO(TrustContract):
    application_id: str = Field(min_length=1, max_length=128)
    repository_id: str = Field(min_length=1, max_length=128)
    repository_trust_generation: int = Field(ge=1)
    revision_id: str = Field(min_length=1, max_length=128)
    repository_revision: str = Field(min_length=1, max_length=128)
    snapshot_id: str = Field(min_length=1, max_length=128)
    revision_validation_id: str = Field(min_length=1, max_length=128)
    revision_validation_epoch: int = Field(ge=1)


class DiagnosisDispatchDTO(TrustContract):
    invocation_id: str
    execution_id: str
    incident_id: str
    workflow_run_id: str
    deadline_at: AwareDatetime
    trust_context: TrustContextDTO


class DiagnosisResultDTO(TrustContract):
    invocation_id: str
    execution_id: str
    incident_id: str
    workflow_run_id: str
    trust_context: TrustContextDTO
    status: Literal["completed", "manual_review"]
    result_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class RepairDispatchDTO(TrustContract):
    repair_invocation_id: str
    incident_id: str
    workflow_run_id: str
    candidate_id: str
    testing_run_id: str
    accepted_diagnosis_id: str
    diagnosis_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    trust_context: TrustContextDTO


class RepairCandidateDTO(TrustContract):
    repair_invocation_id: str
    incident_id: str
    workflow_run_id: str
    candidate_id: str
    testing_run_id: str
    trust_context: TrustContextDTO
    patch_hash: str = Field(pattern=r"^(sha256:)?[0-9a-f]{64}$")
    base_revision: str = Field(min_length=1)
    diff_artifact_id: str | None = None
    diff: str = Field(min_length=1)
    changed_files: list[str] = Field(min_length=1)
    rationale: str = ""


class TestingDispatchDTO(TrustContract):
    testing_invocation_id: str
    incident_id: str
    workflow_run_id: str
    testing_run_id: str
    candidate_id: str
    patch_hash: str = Field(pattern=r"^(sha256:)?[0-9a-f]{64}$")
    base_revision: str
    trust_context: TrustContextDTO


class TestingCheckDTO(TrustContract):
    name: str
    status: Literal["passed", "failed", "error", "timeout"]
    exit_code: int | None
    duration_ms: int = Field(ge=0)
    evidence_artifact_id: str | None = None
    evidence: str = ""


class TestingInternalAttemptDTO(TrustContract):
    attempt_number: int = Field(ge=1)
    status: Literal["passed", "failed", "error", "timeout"]
    checks: list[TestingCheckDTO]
    duration_ms: int = Field(ge=0)


class TestingResultDTO(TrustContract):
    testing_invocation_id: str
    incident_id: str
    workflow_run_id: str
    testing_run_id: str
    candidate_id: str
    patch_hash: str = Field(pattern=r"^(sha256:)?[0-9a-f]{64}$")
    base_revision: str
    trust_context: TrustContextDTO
    status: Literal["passed", "failed", "error", "timeout"]
    testing_attempt_number: int = Field(ge=1)
    is_final_attempt: bool
    attempts: list[TestingInternalAttemptDTO]
    checks: list[TestingCheckDTO]
    environment_id: str
    duration_ms: int = Field(ge=0)

    @model_validator(mode="after")
    def internal_attempts_precede_final(self) -> TestingResultDTO:
        expected_numbers = list(range(1, self.testing_attempt_number))
        if [attempt.attempt_number for attempt in self.attempts] != expected_numbers:
            raise ValueError("Internal Testing attempts must be contiguous and precede the final attempt.")
        if not self.is_final_attempt:
            raise ValueError("Manager accepts only a final Testing result.")
        return self


class EvidenceAuthorizationDTO(TrustContract):
    candidate_id: str
    patch_hash: str = Field(pattern=r"^(sha256:)?[0-9a-f]{64}$")
    workflow_run_id: str
    testing_run_id: str
    trust_context: TrustContextDTO


class RepositoryTrustStateDTO(TrustContract):
    repository_id: str
    trust_status: Literal["active", "revoked", "untrusted"]
    trust_generation: int | None = Field(ge=1)
    changed_at: datetime
