"""Database-agnostic incident repository protocol and in-memory implementation."""

from __future__ import annotations

from typing import Protocol

from backend.schemas import (
    AgentType,
    DetectedIncident,
    IncidentSeverity,
    IncidentStatus,
)

_SEVERITY_ORDER = {
    IncidentSeverity.CRITICAL: 4,
    IncidentSeverity.HIGH: 3,
    IncidentSeverity.MEDIUM: 2,
    IncidentSeverity.LOW: 1,
}

_CLOSED_STATUSES = frozenset(
    {
        IncidentStatus.RESOLVED,
        IncidentStatus.REJECTED,
        IncidentStatus.UNRESOLVED,
        IncidentStatus.REPORTED,
    }
)

_PENDING_STATUSES = frozenset(
    {
        IncidentStatus.AWAITING_APPROVAL,
        IncidentStatus.MANUAL_REVIEW,
    }
)


class IncidentRepository(Protocol):
    """Persistence-agnostic interface for incident tracking.

    Designed for future implementation by Delvin's shared backend database.
    """

    def register(self, incident: DetectedIncident) -> DetectedIncident:
        """Register a newly detected incident."""
        ...

    def get_by_id(self, incident_id: str) -> DetectedIncident | None:
        """Retrieve an incident by its canonical ID."""
        ...

    def get_by_fingerprint(
        self,
        fingerprint: str,
        app_id: str | None = None,
    ) -> list[DetectedIncident]:
        """Retrieve incidents matching a fingerprint, optionally scoped by app_id."""
        ...

    def list_incidents(
        self,
        app_id: str | None = None,
        status: IncidentStatus | None = None,
        severity: IncidentSeverity | None = None,
        scope: str | None = None,
        sort_by: str = "detected_desc",
    ) -> list[DetectedIncident]:
        """List incidents with optional filters and sorting."""
        ...

    def update_tracking(
        self,
        incident_id: str,
        status: IncidentStatus | None = None,
        run_id: str | None = None,
        stage: AgentType | None = None,
    ) -> DetectedIncident:
        """Update permitted tracking fields on an existing incident."""
        ...


class InMemoryIncidentRepository:
    """In-memory IncidentRepository for isolated testing and local prototypes."""

    def __init__(self) -> None:
        self._incidents: dict[str, DetectedIncident] = {}

    def register(self, incident: DetectedIncident) -> DetectedIncident:
        if incident.incident_id in self._incidents:
            raise ValueError(
                f"Incident '{incident.incident_id}' is already registered."
            )
        stored = incident.model_copy(deep=True)
        self._incidents[stored.incident_id] = stored
        return stored.model_copy(deep=True)

    def get_by_id(self, incident_id: str) -> DetectedIncident | None:
        incident = self._incidents.get(incident_id)
        return incident.model_copy(deep=True) if incident is not None else None

    def get_by_fingerprint(
        self,
        fingerprint: str,
        app_id: str | None = None,
    ) -> list[DetectedIncident]:
        matches = [
            inc.model_copy(deep=True)
            for inc in self._incidents.values()
            if inc.fingerprint == fingerprint
            and (app_id is None or inc.app_id == app_id)
        ]
        return matches

    def list_incidents(
        self,
        app_id: str | None = None,
        status: IncidentStatus | None = None,
        severity: IncidentSeverity | None = None,
        scope: str | None = None,
        sort_by: str = "detected_desc",
    ) -> list[DetectedIncident]:
        results = [inc.model_copy(deep=True) for inc in self._incidents.values()]

        if app_id is not None:
            results = [inc for inc in results if inc.app_id == app_id]
        if status is not None:
            results = [inc for inc in results if inc.status == status]
        if severity is not None:
            results = [inc for inc in results if inc.severity == severity]

        if scope is not None and scope != "all":
            if scope == "open":
                results = [inc for inc in results if inc.status not in _CLOSED_STATUSES]
            elif scope == "closed":
                results = [inc for inc in results if inc.status in _CLOSED_STATUSES]
            elif scope == "pending":
                results = [inc for inc in results if inc.status in _PENDING_STATUSES]
            elif scope == "candidates":
                results = [
                    inc
                    for inc in results
                    if inc.status
                    in {
                        IncidentStatus.GENERATING_PATCH,
                        IncidentStatus.VALIDATING,
                        IncidentStatus.AWAITING_APPROVAL,
                    }
                ]
            else:
                raise ValueError(f"Unsupported incident scope: '{scope}'.")

        if sort_by == "detected_desc":
            results.sort(key=lambda inc: inc.created_at, reverse=True)
        elif sort_by == "detected_asc":
            results.sort(key=lambda inc: inc.created_at)
        elif sort_by == "severity_desc":
            results.sort(
                key=lambda inc: (_SEVERITY_ORDER[inc.severity], inc.created_at),
                reverse=True,
            )
        else:
            raise ValueError(f"Unsupported sort_by value: '{sort_by}'.")

        return results

    def update_tracking(
        self,
        incident_id: str,
        status: IncidentStatus | None = None,
        run_id: str | None = None,
        stage: AgentType | None = None,
    ) -> DetectedIncident:
        existing = self._incidents.get(incident_id)
        if existing is None:
            raise KeyError(f"Incident '{incident_id}' not found.")

        updates: dict[str, object] = {}
        if status is not None:
            updates["status"] = status
        if run_id is not None:
            updates["run_id"] = run_id
        if stage is not None:
            updates["stage"] = stage

        updated = existing.model_copy(update=updates, deep=True)
        self._incidents[incident_id] = updated
        return updated.model_copy(deep=True)
