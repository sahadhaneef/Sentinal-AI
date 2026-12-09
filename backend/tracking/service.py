"""Incident tracking service coordinating repository and lifecycle history."""

from __future__ import annotations

from backend.schemas import (
    AgentType,
    DetectedIncident,
    IncidentSeverity,
    IncidentStatus,
)

from .lifecycle import LifecycleEvent, LifecycleTracker
from .repository import IncidentRepository, InMemoryIncidentRepository


class IncidentTrackingService:
    """Coordinates incident registration, queries, and lifecycle transitions."""

    def __init__(
        self,
        repository: IncidentRepository | None = None,
        lifecycle_tracker: LifecycleTracker | None = None,
    ) -> None:
        self._repository: IncidentRepository = (
            repository if repository is not None else InMemoryIncidentRepository()
        )
        self._lifecycle: LifecycleTracker = (
            lifecycle_tracker if lifecycle_tracker is not None else LifecycleTracker()
        )

    def register_incident(
        self,
        incident: DetectedIncident,
        responsible_agent: AgentType = AgentType.MONITORING,
    ) -> DetectedIncident:
        """Register a newly detected incident and record its initial lifecycle event."""
        stored = self._repository.register(incident)
        self._lifecycle.record_event(
            LifecycleEvent(
                incident_id=stored.incident_id,
                previous_status=None,
                new_status=stored.status,
                stage=stored.stage,
                timestamp=stored.created_at,
                responsible_agent=responsible_agent,
                run_id=stored.run_id,
                evidence_reference=stored.log_reference,
            )
        )
        return stored

    def transition_status(
        self,
        incident_id: str,
        new_status: IncidentStatus,
        stage: AgentType,
        responsible_agent: AgentType,
        run_id: str | None = None,
        evidence_reference: str | None = None,
        note: str | None = None,
    ) -> DetectedIncident:
        """Transition an incident's status and record an immutable lifecycle event."""
        existing = self._repository.get_by_id(incident_id)
        if existing is None:
            raise KeyError(f"Incident '{incident_id}' not found.")

        event = LifecycleEvent(
            incident_id=incident_id,
            previous_status=existing.status,
            new_status=new_status,
            stage=stage,
            responsible_agent=responsible_agent,
            run_id=run_id or existing.run_id,
            evidence_reference=evidence_reference,
            note=note,
        )
        if new_status == IncidentStatus.RESOLVED and not evidence_reference:
            raise ValueError(
                "Cannot mark incident as resolved without supporting evidence_reference."
            )
        updated = self._repository.update_tracking(
            incident_id=incident_id,
            status=new_status,
            run_id=run_id,
            stage=stage,
        )
        try:
            self._lifecycle.record_event(event)
        except Exception:
            self._repository.update_tracking(
                incident_id=incident_id,
                status=existing.status,
                run_id=existing.run_id,
                stage=existing.stage,
            )
            raise
        return updated

    def get_incident(self, incident_id: str) -> DetectedIncident | None:
        """Retrieve an incident by ID."""
        return self._repository.get_by_id(incident_id)

    def get_by_fingerprint(
        self,
        fingerprint: str,
        app_id: str | None = None,
    ) -> list[DetectedIncident]:
        """Retrieve incidents matching a fingerprint."""
        return self._repository.get_by_fingerprint(fingerprint, app_id=app_id)

    def list_incidents(
        self,
        app_id: str | None = None,
        status: IncidentStatus | None = None,
        severity: IncidentSeverity | None = None,
        scope: str | None = None,
        sort_by: str = "detected_desc",
    ) -> list[DetectedIncident]:
        """List incidents with optional filters and sorting."""
        return self._repository.list_incidents(
            app_id=app_id,
            status=status,
            severity=severity,
            scope=scope,
            sort_by=sort_by,
        )

    def get_lifecycle_history(self, incident_id: str) -> list[LifecycleEvent]:
        """Return chronological lifecycle events for an incident."""
        return self._lifecycle.get_history(incident_id)
