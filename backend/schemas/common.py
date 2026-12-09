"""Shared enums, timestamps, and API/workflow envelopes for SENTINEL AI."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
from typing import Any, Generic, Literal, TypeVar
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

T = TypeVar("T")
SchemaVersion = Literal["1.0"]


def utc_now() -> datetime:
    """Return the current UTC datetime."""
    return datetime.now(UTC)


def ensure_utc_datetime(value: datetime | str) -> datetime:
    """Validate a timezone-aware datetime and normalize it to UTC."""
    if isinstance(value, str):
        normalized = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
    elif isinstance(value, datetime):
        dt = value
    else:
        raise ValueError("Timestamp must be a valid ISO 8601 datetime.")  # noqa: TRY004

    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("Timestamp must include timezone information.")

    return dt.astimezone(UTC)


class AgentType(str, Enum):
    MANAGER = "manager"
    MONITORING = "monitoring"
    DIAGNOSIS = "diagnosis"
    REPAIR = "repair"
    TESTING = "testing"
    REPORTING = "reporting"


class AgentStatus(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    COMPLETED = "completed"
    ERROR = "error"
    OFFLINE = "offline"


class IncidentSeverity(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class IncidentStatus(str, Enum):
    DETECTED = "detected"
    DIAGNOSING = "diagnosing"
    AWAITING_DIAGNOSIS_REVIEW = "awaiting_diagnosis_review"
    GENERATING_PATCH = "generating_patch"
    VALIDATING = "validating"
    REVISION_REQUESTED = "revision_requested"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    APPLYING = "applying"
    VERIFYING = "verifying"
    RESTORING = "restoring"
    RESOLVED = "resolved"
    REJECTED = "rejected"
    MANUAL_REVIEW = "manual_review"
    UNRESOLVED = "unresolved"
    ERROR = "error"
    REPORTED = "reported"


class CheckStatus(str, Enum):
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    TIMEOUT = "timeout"
    NOT_RUN = "not_run"


class ReportOutcome(str, Enum):
    RESOLVED = "resolved"
    REJECTED = "rejected"
    UNRESOLVED = "unresolved"
    VERIFICATION_FAILED = "verification_failed"
    MANUAL_REVIEW = "manual_review"


class ApiMeta(BaseModel):
    """Metadata envelope for API responses."""

    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(default_factory=lambda: f"req_{uuid4().hex[:12]}")
    schema_version: SchemaVersion = "1.0"


class ApiErrorDetail(BaseModel):
    """Structured error payload for API error responses."""

    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class ApiResponse(BaseModel, Generic[T]):
    """Standard success response envelope."""

    model_config = ConfigDict(extra="forbid")

    data: T
    meta: ApiMeta = Field(default_factory=ApiMeta)


class ApiErrorResponse(BaseModel):
    """Standard error response envelope."""

    model_config = ConfigDict(extra="forbid")

    error: ApiErrorDetail
    meta: ApiMeta = Field(default_factory=ApiMeta)


class WorkflowEnvelope(BaseModel):
    """Shared workflow metadata carried by agent outputs."""

    model_config = ConfigDict(extra="forbid")

    schema_version: SchemaVersion = "1.0"
    incident_id: str | None = None
    run_id: str | None = None
    stage: AgentType
    status: IncidentStatus
    created_at: datetime = Field(default_factory=utc_now)
    input_revision: str | None = None
    error: ApiErrorDetail | None = None

    @field_validator("created_at", mode="before")
    @classmethod
    def _validate_created_at(cls, value: datetime | str) -> datetime:
        return ensure_utc_datetime(value)
