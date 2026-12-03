"""Tests for incident tracking, repository abstraction, and lifecycle history."""

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from backend.monitoring import MonitoringAgent
from backend.reporting.reporting_agent import ReportingAgent
from backend.schemas import (
    AgentType,
    ApprovalInfo,
    CheckStatus,
    DetectedIncident,
    IncidentSeverity,
    IncidentStatus,
    ReportOutcome,
    TestingResult,
)
from backend.tracking import (
    IncidentTrackingService,
    InMemoryIncidentRepository,
    LifecycleEvent,
    LifecycleTracker,
)


def _make_incident(
    incident_id: str = "inc_1001",
    app_id: str = "sample_app",
    severity: IncidentSeverity = IncidentSeverity.HIGH,
    status: IncidentStatus = IncidentStatus.DETECTED,
    fingerprint: str = "sha256:abc",
    created_at: datetime | None = None,
) -> DetectedIncident:
    return DetectedIncident(
        incident_id=incident_id,
        source_event_id=f"evt_{incident_id}",
        error_type="database_connection_error",
        message="Database connection failed.",
        severity=severity,
        app_id=app_id,
        fingerprint=fingerprint,
        status=status,
        created_at=created_at or datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc),
    )


def test_register_and_retrieve_incident():
    service = IncidentTrackingService()
    inc = _make_incident()
    stored = service.register_incident(inc)

    assert stored.incident_id == "inc_1001"
    assert service.get_incident("inc_1001") is not None
    assert service.get_incident("inc_unknown") is None


def test_repeated_registration_raises_error():
    repo = InMemoryIncidentRepository()
    inc = _make_incident()
    repo.register(inc)
    with pytest.raises(ValueError):
        repo.register(inc)


def test_fingerprint_lookup_and_app_isolation():
    service = IncidentTrackingService()
    service.register_incident(_make_incident("inc_1", app_id="app_a", fingerprint="sha256:same"))
    service.register_incident(_make_incident("inc_2", app_id="app_b", fingerprint="sha256:same"))

    assert len(service.get_by_fingerprint("sha256:same")) == 2
    assert len(service.get_by_fingerprint("sha256:same", app_id="app_a")) == 1
    assert service.get_by_fingerprint("sha256:same", app_id="app_a")[0].incident_id == "inc_1"


def test_list_filtering_and_sorting():
    service = IncidentTrackingService()
    t1 = datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 11, 28, 11, 0, 0, tzinfo=timezone.utc)
    service.register_incident(_make_incident("inc_1", severity=IncidentSeverity.LOW, status=IncidentStatus.DETECTED, created_at=t1))
    service.register_incident(_make_incident("inc_2", severity=IncidentSeverity.CRITICAL, status=IncidentStatus.DETECTED, created_at=t2))
    service.transition_status(
        incident_id="inc_2",
        new_status=IncidentStatus.RESOLVED,
        stage=AgentType.MANAGER,
        responsible_agent=AgentType.MANAGER,
        evidence_reference="artifact://verify/inc_2",
    )

    assert len(service.list_incidents(scope="open")) == 1
    assert len(service.list_incidents(scope="closed")) == 1
    assert service.list_incidents(sort_by="detected_desc")[0].incident_id == "inc_2"
    assert service.list_incidents(sort_by="detected_asc")[0].incident_id == "inc_1"
    assert service.list_incidents(sort_by="severity_desc")[0].incident_id == "inc_2"


def test_lifecycle_transitions_and_chronological_history():
    service = IncidentTrackingService()
    service.register_incident(_make_incident("inc_2001"))

    updated = service.transition_status(
        incident_id="inc_2001",
        new_status=IncidentStatus.DIAGNOSING,
        stage=AgentType.DIAGNOSIS,
        responsible_agent=AgentType.DIAGNOSIS,
        run_id="run_2001",
        evidence_reference="artifact://diag/2001",
    )
    assert updated.status == IncidentStatus.DIAGNOSING
    assert updated.run_id == "run_2001"

    history = service.get_lifecycle_history("inc_2001")
    assert len(history) == 2
    assert history[0].previous_status is None
    assert history[0].new_status == IncidentStatus.DETECTED
    assert history[1].previous_status == IncidentStatus.DETECTED
    assert history[1].new_status == IncidentStatus.DIAGNOSING
    assert history[0].timestamp.tzinfo == timezone.utc


def test_fabricated_resolution_without_evidence_rejected():
    tracker = LifecycleTracker()
    with pytest.raises(ValueError):
        tracker.record_event(
            LifecycleEvent(
                incident_id="inc_3001",
                previous_status=IncidentStatus.VERIFYING,
                new_status=IncidentStatus.RESOLVED,
                stage=AgentType.MANAGER,
                responsible_agent=AgentType.MANAGER,
                evidence_reference=None,
            )
        )


def test_invalid_status_rejected_by_pydantic():
    with pytest.raises(ValidationError):
        LifecycleEvent(
            incident_id="inc_3002",
            new_status="not_a_real_status",  # type: ignore[arg-type]
            stage=AgentType.MONITORING,
            responsible_agent=AgentType.MONITORING,
        )


def test_monitoring_agent_integration_with_tracking_service():
    service = IncidentTrackingService()
    agent = MonitoringAgent(tracking_service=service)

    log = {
        "source_event_id": "evt_track_1",
        "timestamp": "2026-11-28T12:00:00Z",
        "level": "ERROR",
        "message": "Database connection failed with password=secret123",
        "app_id": "sample_app",
    }
    incident = agent.process_log(log)
    assert incident is not None
    assert "secret123" not in incident.message

    stored = service.get_incident(incident.incident_id)
    assert stored is not None
    assert len(service.get_lifecycle_history(incident.incident_id)) == 1

    # Duplicate log is ignored and does not create a second tracked incident
    assert agent.process_log(log) is None
    assert len(service.list_incidents()) == 1


def test_reporting_agent_compatibility_with_missing_and_rejected_workflows():
    reporter = ReportingAgent()
    report = reporter.generate_report(
        incident_id="inc_4001",
        testing=TestingResult(incident_id="inc_4001", status=CheckStatus.FAILED, checks_failed=1),
        approval=ApprovalInfo(
            decision="reject",
            decision_at=datetime.now(timezone.utc),
            candidate_id="patch_1",
            patch_hash="hash_1",
        ),
    )
    assert report.final_outcome == ReportOutcome.REJECTED
