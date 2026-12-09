"""Regression tests for security, correctness, and integration review."""

from datetime import UTC, datetime

import pytest

from backend.monitoring import MonitoringAgent
from backend.reporting import ReportingAgent
from backend.schemas import (
    AgentType,
    ApprovalInfo,
    CheckStatus,
    DiagnosisResult,
    IncidentStatus,
    RepairResult,
    ReportOutcome,
    TestingResult,
    VerificationInfo,
)
from backend.tracking import (
    IncidentTrackingService,
    InMemoryIncidentRepository,
    LifecycleEvent,
    LifecycleTracker,
)


def test_identical_errors_across_different_revisions_not_suppressed():
    agent = MonitoringAgent()
    log_rev1 = {
        "source_event_id": "evt_r1",
        "timestamp": "2026-12-09T10:00:00Z",
        "level": "ERROR",
        "message": "Database connection failed",
        "app_id": "sample_app",
        "repository_revision": "rev-001",
    }
    log_rev2 = {
        "source_event_id": "evt_r2",
        "timestamp": "2026-12-09T10:05:00Z",
        "level": "ERROR",
        "message": "Database connection failed",
        "app_id": "sample_app",
        "repository_revision": "rev-002",
    }

    inc1 = agent.process_log(log_rev1)
    inc2 = agent.process_log(log_rev2)

    assert inc1 is not None
    assert inc2 is not None
    assert inc1.fingerprint != inc2.fingerprint


def test_failed_registration_allows_retry():
    class FailingOnceRepo(InMemoryIncidentRepository):
        def __init__(self) -> None:
            super().__init__()
            self.fail_next = True

        def register(self, incident):
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("Transient DB failure")
            return super().register(incident)

    repo = FailingOnceRepo()
    service = IncidentTrackingService(repository=repo)
    agent = MonitoringAgent(tracking_service=service)
    log = {
        "source_event_id": "evt_retry",
        "timestamp": "2026-12-09T10:00:00Z",
        "level": "ERROR",
        "message": "Database connection failed",
        "app_id": "sample_app",
        "repository_revision": "rev-001",
    }

    with pytest.raises(RuntimeError, match="Transient DB failure"):
        agent.process_log(log)

    # Retry succeeds because fingerprint was not marked seen on failure
    retried = agent.process_log(log)
    assert retried is not None


def test_secret_redaction_json_quoted_and_metadata_lists():
    agent = MonitoringAgent()
    text = '{"api_key": "sk_test_999"} and password="my multiword secret"'
    sanitized = agent.redact_sensitive_data(text)
    assert sanitized is not None
    assert "sk_test_999" not in sanitized
    assert "my multiword secret" not in sanitized

    meta = {"tokens": ["tok_1", "tok_2"], "nested": {"secret": "s3cr3t"}}
    sanitized_meta = agent.redact_metadata(meta)
    assert sanitized_meta["tokens"] == ["[REDACTED]", "[REDACTED]"]
    assert sanitized_meta["nested"]["secret"] == "[REDACTED]"


def test_duplicate_consecutive_lifecycle_event_rejected():
    tracker = LifecycleTracker()
    ev = LifecycleEvent(
        incident_id="inc_dup",
        previous_status=IncidentStatus.DETECTED,
        new_status=IncidentStatus.AWAITING_DIAGNOSIS_REVIEW,
        stage=AgentType.DIAGNOSIS,
        responsible_agent=AgentType.DIAGNOSIS,
        evidence_reference="artifact://diag/1",
    )
    tracker.record_event(ev)
    with pytest.raises(ValueError, match="Duplicate consecutive lifecycle event"):
        tracker.record_event(ev)


def test_missing_diagnosis_prevents_resolved_outcome():
    agent = ReportingAgent()
    ts = datetime.now(UTC)
    report = agent.generate_report(
        incident_id="inc_nod",
        diagnosis=None,
        repair=RepairResult(incident_id="inc_nod", candidate_id="c1", patch_hash="h1"),
        testing=TestingResult(
            incident_id="inc_nod",
            candidate_id="c1",
            patch_hash="h1",
            status=CheckStatus.PASSED,
        ),
        approval=ApprovalInfo(
            decision="approve", decision_at=ts, candidate_id="c1", patch_hash="h1"
        ),
        verification=VerificationInfo(
            status=CheckStatus.PASSED, evidence_reference="artifact://v/1"
        ),
    )
    assert report.final_outcome == ReportOutcome.MANUAL_REVIEW


def test_foreign_run_verification_rejected():
    agent = ReportingAgent()
    ts = datetime.now(UTC)
    with pytest.raises(ValueError, match="Verification run_id"):
        agent.generate_report(
            incident_id="inc_vrun",
            diagnosis=DiagnosisResult(
                incident_id="inc_vrun", run_id="run_1", status="available"
            ),
            repair=RepairResult(
                incident_id="inc_vrun",
                run_id="run_1",
                candidate_id="c1",
                patch_hash="h1",
            ),
            testing=TestingResult(
                incident_id="inc_vrun",
                run_id="run_1",
                candidate_id="c1",
                patch_hash="h1",
                status=CheckStatus.PASSED,
            ),
            approval=ApprovalInfo(
                decision="approve", decision_at=ts, candidate_id="c1", patch_hash="h1"
            ),
            verification=VerificationInfo(
                status=CheckStatus.PASSED,
                evidence_reference="artifact://v/1",
                run_id="run_other",
            ),
        )


def test_failed_manager_handoff_allows_retry():
    class FlakyManager:
        def __init__(self) -> None:
            self.attempts = 0

        def submit_incident(self, incident):
            self.attempts += 1
            if self.attempts == 1:
                raise ConnectionError("Manager unavailable")
            return {"ack": True, "incident_id": incident.incident_id}

    agent = MonitoringAgent()
    manager = FlakyManager()
    log = {
        "source_event_id": "evt_mgr_retry",
        "timestamp": "2026-12-09T10:00:00Z",
        "level": "ERROR",
        "message": "Database connection failed",
        "app_id": "sample_app",
        "repository_revision": "rev-001",
    }

    with pytest.raises(ConnectionError, match="Manager unavailable"):
        agent.process_and_handoff(log, manager)

    incident, ack = agent.process_and_handoff(log, manager)
    assert incident is not None
    assert ack["ack"] is True


def test_tracking_service_rolls_back_on_lifecycle_failure():
    class FailingLifecycle(LifecycleTracker):
        def record_event(self, event):
            if event.new_status == IncidentStatus.DIAGNOSING:
                raise RuntimeError("Lifecycle store failure")
            return super().record_event(event)

    service = IncidentTrackingService(lifecycle_tracker=FailingLifecycle())
    agent = MonitoringAgent(tracking_service=service)
    inc = agent.process_log(
        {
            "source_event_id": "evt_rb",
            "timestamp": "2026-12-09T10:00:00Z",
            "level": "ERROR",
            "message": "Database connection failed",
            "app_id": "sample_app",
        }
    )
    assert inc is not None

    with pytest.raises(RuntimeError, match="Lifecycle store failure"):
        service.transition_status(
            incident_id=inc.incident_id,
            new_status=IncidentStatus.DIAGNOSING,
            stage=AgentType.DIAGNOSIS,
            responsible_agent=AgentType.DIAGNOSIS,
        )

    # Repository state rolled back to DETECTED
    restored = service.get_incident(inc.incident_id)
    assert restored is not None
    assert restored.status == IncidentStatus.DETECTED


def test_markdown_escapes_embedded_html():
    from backend.reporting import MarkdownReportRenderer

    agent = ReportingAgent()
    ts = datetime.now(UTC)
    report = agent.generate_report(
        incident_id="inc_md_xss",
        diagnosis=DiagnosisResult(
            incident_id="inc_md_xss",
            status="available",
            hypothesis="Error <script>alert(1)</script>",
        ),
        approval=ApprovalInfo(
            decision="approve",
            decision_at=ts,
            candidate_id="c1",
            patch_hash="h1",
            comment="<img src=x onerror=alert(1)>",
        ),
    )
    md = MarkdownReportRenderer().render(report)
    assert "<script>" not in md
    assert "&lt;script&gt;" in md
    assert "<img" not in md
    assert "&lt;img" in md
