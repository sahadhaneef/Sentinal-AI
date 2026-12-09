"""Incident lifecycle tracking models and chronological history recorder."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.schemas.common import (
    AgentType,
    IncidentStatus,
    ensure_utc_datetime,
    utc_now,
)


class LifecycleEvent(BaseModel):
    """Immutable record of a single incident lifecycle transition."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    incident_id: str = Field(..., min_length=1)
    previous_status: IncidentStatus | None = Field(default=None)
    new_status: IncidentStatus
    stage: AgentType
    timestamp: datetime = Field(default_factory=utc_now)
    responsible_agent: AgentType
    run_id: str | None = Field(default=None)
    evidence_reference: str | None = Field(default=None)
    note: str | None = Field(default=None)

    @field_validator("timestamp", mode="before")
    @classmethod
    def _validate_timestamp(cls, value: datetime | str) -> datetime:
        return ensure_utc_datetime(value)


class LifecycleTracker:
    """Records chronological lifecycle events per incident without mutating history."""

    def __init__(self) -> None:
        self._events: dict[str, list[LifecycleEvent]] = {}

    def record_event(self, event: LifecycleEvent) -> LifecycleEvent:
        """Validate and append a lifecycle event in chronological order."""
        if event.new_status == IncidentStatus.RESOLVED and not event.evidence_reference:
            raise ValueError(
                "Cannot mark incident as resolved without supporting evidence_reference."
            )

        history = self._events.setdefault(event.incident_id, [])
        if history:
            last = history[-1]
            if event.timestamp < last.timestamp:
                raise ValueError(
                    "Lifecycle event timestamp cannot precede the previous recorded event."
                )
            if (
                last.new_status == event.new_status
                and last.stage == event.stage
                and last.evidence_reference == event.evidence_reference
            ):
                raise ValueError(
                    "Duplicate consecutive lifecycle event with identical status, stage, and evidence."
                )
        history.append(event)
        return event

    def get_history(self, incident_id: str) -> list[LifecycleEvent]:
        """Return a copy of the chronological lifecycle history for an incident."""
        return list(self._events.get(incident_id, []))
