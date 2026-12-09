"""Pydantic schemas for downstream agent results and Reporting Agent outputs."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .common import (
    AgentType,
    ApiErrorDetail,
    CheckStatus,
    IncidentStatus,
    ReportOutcome,
    ensure_utc_datetime,
    utc_now,
)


class DiagnosisResult(BaseModel):
    """Diagnosis Agent output consumed by the Reporting Agent."""

    model_config = ConfigDict(extra="forbid")

    incident_id: str = Field(..., min_length=1)
    run_id: str | None = Field(default=None)
    status: str = Field(
        ...,
        min_length=1,
        description="Availability status (e.g., available, unavailable).",
    )
    hypothesis: str | None = Field(default=None, description="Root-cause hypothesis.")
    affected_files: list[str] = Field(
        default_factory=list, description="Suspected affected file paths."
    )
    uncertainty: str | None = Field(
        default=None, description="Known uncertainties or confidence notes."
    )
    reference: str | None = Field(
        default=None, description="Artifact URI to full diagnosis details."
    )
    schema_version: str = Field(default="1.0")
    stage: AgentType = Field(default=AgentType.DIAGNOSIS)
    created_at: datetime = Field(default_factory=utc_now)
    error: ApiErrorDetail | None = Field(default=None)

    @field_validator("created_at", mode="before")
    @classmethod
    def _validate_created_at(cls, value: datetime | str) -> datetime:
        return ensure_utc_datetime(value)


class RepairResult(BaseModel):
    """Repair Agent output consumed by the Reporting Agent."""

    model_config = ConfigDict(extra="forbid")

    incident_id: str = Field(..., min_length=1)
    run_id: str | None = Field(default=None)
    candidate_id: str = Field(
        ..., min_length=1, description="Unique patch candidate identifier."
    )
    patch_hash: str = Field(
        ..., min_length=1, description="Content hash of the proposed patch."
    )
    version: int = Field(
        default=1, ge=1, description="Patch candidate revision number."
    )
    changed_files: list[str] = Field(
        default_factory=list, description="Files modified by the patch."
    )
    reference: str | None = Field(
        default=None, description="Artifact URI to unified diff patch."
    )
    schema_version: str = Field(default="1.0")
    stage: AgentType = Field(default=AgentType.REPAIR)
    created_at: datetime = Field(default_factory=utc_now)
    error: ApiErrorDetail | None = Field(default=None)

    @field_validator("created_at", mode="before")
    @classmethod
    def _validate_created_at(cls, value: datetime | str) -> datetime:
        return ensure_utc_datetime(value)


class TestingResult(BaseModel):
    __test__ = False
    """Testing Agent output consumed by the Reporting Agent."""

    model_config = ConfigDict(extra="forbid")

    incident_id: str = Field(..., min_length=1)
    run_id: str | None = Field(default=None)
    candidate_id: str | None = Field(default=None)
    patch_hash: str | None = Field(default=None)
    status: CheckStatus = Field(..., description="Overall validation check status.")
    checks_passed: int = Field(default=0, ge=0)
    checks_failed: int = Field(default=0, ge=0)
    checks_reference: str | None = Field(
        default=None, description="Artifact URI to test execution logs."
    )
    schema_version: str = Field(default="1.0")
    stage: AgentType = Field(default=AgentType.TESTING)
    created_at: datetime = Field(default_factory=utc_now)
    error: ApiErrorDetail | None = Field(default=None)

    @field_validator("created_at", mode="before")
    @classmethod
    def _validate_created_at(cls, value: datetime | str) -> datetime:
        return ensure_utc_datetime(value)


class ApprovalInfo(BaseModel):
    """Human approval/rejection decision metadata for an incident report."""

    model_config = ConfigDict(extra="forbid")

    decision: str = Field(..., pattern="^(approve|reject)$")
    decision_at: datetime
    candidate_id: str = Field(..., min_length=1)
    patch_hash: str = Field(..., min_length=1)
    base_revision: str | None = Field(default=None)
    comment: str | None = Field(default=None)
    diagnosis_approved: bool | None = Field(default=None)

    @field_validator("decision_at", mode="before")
    @classmethod
    def _validate_decision_at(cls, value: datetime | str) -> datetime:
        return ensure_utc_datetime(value)


class VerificationInfo(BaseModel):
    """Post-application local verification evidence."""

    model_config = ConfigDict(extra="forbid")

    status: CheckStatus
    evidence_reference: str | None = Field(default=None)
    incident_id: str | None = Field(default=None)
    run_id: str | None = Field(default=None)
    candidate_id: str | None = Field(default=None)
    patch_hash: str | None = Field(default=None)
    applied: bool | None = Field(default=None)


class IncidentReport(BaseModel):
    """Versioned incident report produced by the Reporting Agent."""

    model_config = ConfigDict(extra="forbid")

    incident_id: str = Field(..., min_length=1)
    run_id: str | None = Field(default=None)
    report_version: int = Field(default=1, ge=1)
    generated_at: datetime = Field(default_factory=utc_now)
    summary: str = Field(..., min_length=1)
    stage_history: list[dict[str, Any]] = Field(default_factory=list)
    diagnosis: DiagnosisResult | None = Field(default=None)
    patch: RepairResult | None = Field(default=None)
    testing: TestingResult | None = Field(default=None)
    approval: ApprovalInfo | None = Field(default=None)
    verification: VerificationInfo | None = Field(default=None)
    final_outcome: ReportOutcome
    limitations: list[str] = Field(default_factory=list)
    schema_version: str = Field(default="1.0")
    stage: AgentType = Field(default=AgentType.REPORTING)
    status: IncidentStatus = Field(default=IncidentStatus.REPORTED)

    @field_validator("generated_at", mode="before")
    @classmethod
    def _validate_generated_at(cls, value: datetime | str) -> datetime:
        return ensure_utc_datetime(value)


class ReportProjection(BaseModel):
    """Frontend-compatible report representation returned by the API."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1)
    incident_id: str = Field(..., min_length=1)
    version: int = Field(..., ge=1)
    outcome: IncidentStatus
    report_artifact_id: str = Field(..., min_length=1)
    summary: str = Field(..., min_length=1)
    limitations: list[str] = Field(default_factory=list)
    generated_at: datetime

    @field_validator("generated_at", mode="before")
    @classmethod
    def _validate_generated_at(cls, value: datetime | str) -> datetime:
        return ensure_utc_datetime(value)
