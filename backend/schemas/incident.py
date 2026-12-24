"""Pydantic schemas for Monitoring Agent inputs and outputs."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .common import (
    AgentType,
    ApiErrorDetail,
    IncidentSeverity,
    IncidentStatus,
    ensure_utc_datetime,
    utc_now,
)


class ApplicationLog(BaseModel):
    """Raw or structured application log event ingested by the Monitoring Agent."""

    model_config = ConfigDict(extra="forbid")

    source_event_id: str = Field(..., min_length=1, description="Unique event ID from source application.")
    timestamp: datetime = Field(..., description="UTC ISO 8601 timestamp when the log event occurred.")
    level: str = Field(..., min_length=1, description="Original log level (e.g., INFO, WARNING, ERROR, CRITICAL).")
    message: str = Field(..., min_length=1, description="Log message text.")
    app_id: str = Field(..., min_length=1, description="Identifier of the monitored application.")
    repository_revision: Optional[str] = Field(default=None, description="Git commit or revision tag.")
    stack_trace: Optional[str] = Field(default=None, description="Optional raw stack trace.")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Additional structured log context.")

    @field_validator("timestamp", mode="before")
    @classmethod
    def _validate_timestamp(cls, value: datetime | str) -> datetime:
        return ensure_utc_datetime(value)

    @field_validator("level")
    @classmethod
    def _normalize_level(cls, value: str) -> str:
        normalized = value.strip().upper()
        if not normalized:
            raise ValueError("Log level cannot be empty.")
        return normalized


class DetectedIncident(BaseModel):
    """Normalized incident payload produced by the Monitoring Agent for the Manager Agent."""

    model_config = ConfigDict(extra="forbid")

    incident_id: str = Field(
        default_factory=lambda: f"inc_{uuid4().hex[:12]}",
        description="Unique incident identifier (may be confirmed or reassigned by Manager Agent).",
    )
    run_id: Optional[str] = Field(
        default=None,
        description="Workflow run identifier assigned by the Manager Agent.",
    )
    source_event_id: str = Field(..., min_length=1, description="Source application event ID.")
    error_type: str = Field(..., min_length=1, description="Normalized supported error type.")
    message: str = Field(..., min_length=1, description="Sanitized incident summary message.")
    severity: IncidentSeverity = Field(..., description="Normalized incident severity.")
    app_id: str = Field(..., min_length=1, description="Monitored application identifier.")
    repository_revision: Optional[str] = Field(default=None, description="Repository revision at detection time.")
    stack_trace: Optional[str] = Field(default=None, description="Sanitized stack trace or null.")
    log_reference: Optional[str] = Field(default=None, description="Artifact URI to sanitized source log.")
    fingerprint: Optional[str] = Field(default=None, description="Deterministic deduplication fingerprint.")

    # Shared workflow envelope fields
    schema_version: str = Field(default="1.0")
    stage: AgentType = Field(default=AgentType.MONITORING)
    status: IncidentStatus = Field(default=IncidentStatus.DETECTED)
    created_at: datetime = Field(default_factory=utc_now)
    input_revision: Optional[str] = Field(default=None)
    error: Optional[ApiErrorDetail] = Field(default=None)

    @field_validator("created_at", mode="before")
    @classmethod
    def _validate_created_at(cls, value: datetime | str) -> datetime:
        return ensure_utc_datetime(value)


class IncidentProjection(BaseModel):
    """Frontend-compatible incident representation returned by the API."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1)
    application_id: str = Field(..., min_length=1)
    source_event_id: str = Field(..., min_length=1)
    fingerprint: str = Field(..., min_length=1)
    severity: IncidentSeverity
    error_type: str = Field(..., min_length=1)
    message: str = Field(..., min_length=1)
    status: IncidentStatus
    current_stage: AgentType
    repository_revision: str = Field(..., min_length=1)
    active_run_id: str | None = None
    detected_at: datetime
    resolved_at: datetime | None = None

    @field_validator("detected_at", mode="before")
    @classmethod
    def _validate_detected_at(cls, value: datetime | str) -> datetime:
        return ensure_utc_datetime(value)

    @field_validator("resolved_at", mode="before")
    @classmethod
    def _validate_resolved_at(
        cls, value: datetime | str | None
    ) -> datetime | None:
        if value is None:
            return None
        return ensure_utc_datetime(value)
