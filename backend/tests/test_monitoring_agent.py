"""Tests for the SENTINEL AI Monitoring Agent."""

from datetime import timezone
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from backend.monitoring import (
    InMemoryDeduplicationStore,
    MonitoringAgent,
)
from backend.schemas import (
    AgentType,
    ApplicationLog,
    DetectedIncident,
    IncidentSeverity,
    IncidentStatus,
)


SAMPLE_LOGS_PATH = (
    Path(__file__).resolve().parents[1]
    / "sample_logs"
    / "sample_logs.json"
)


def load_sample_logs() -> dict:
    with SAMPLE_LOGS_PATH.open("r", encoding="utf-8") as file:
        return json.load(file)


def test_process_sample_logs_detects_two_incidents():
    agent = MonitoringAgent()
    sample_logs = load_sample_logs()

    incidents = agent.process_logs(sample_logs.values())

    # Normal and warning logs are ignored.
    # The duplicate database error is detected only once.
    assert len(incidents) == 2


def test_normal_info_log_ignored():
    agent = MonitoringAgent()
    sample_logs = load_sample_logs()

    assert agent.process_log(sample_logs["normal_log"]) is None


def test_warning_log_ignored():
    agent = MonitoringAgent()
    sample_logs = load_sample_logs()

    assert agent.process_log(sample_logs["warning_log"]) is None


def test_database_error_is_classified_correctly():
    agent = MonitoringAgent()
    sample_logs = load_sample_logs()

    incident = agent.process_log(sample_logs["error_log"])

    assert incident is not None
    assert incident.error_type == "database_connection_error"
    assert incident.severity == IncidentSeverity.HIGH
    assert incident.status == IncidentStatus.DETECTED


def test_critical_worker_error_is_classified_correctly():
    agent = MonitoringAgent()
    sample_logs = load_sample_logs()

    incident = agent.process_log(sample_logs["critical_log"])

    assert incident is not None
    assert incident.error_type == "runtime_worker_error"
    assert incident.severity == IncidentSeverity.CRITICAL
    assert incident.status == IncidentStatus.DETECTED


def test_duplicate_error_is_ignored():
    agent = MonitoringAgent()
    sample_logs = load_sample_logs()

    first = agent.process_log(sample_logs["error_log"])
    second = agent.process_log(sample_logs["duplicate_error_log"])

    assert first is not None
    assert second is None


def test_equivalent_messages_normalize_consistently():
    agent = MonitoringAgent()
    fp1 = agent.create_fingerprint("app1", "database_connection_error", "Database   Error\nOccurred", None)
    fp2 = agent.create_fingerprint("app1", "database_connection_error", "database error occurred", None)
    assert fp1 == fp2


def test_different_applications_do_not_share_fingerprints():
    agent = MonitoringAgent()
    fp1 = agent.create_fingerprint("app_alpha", "database_connection_error", "Database connection failed", None)
    fp2 = agent.create_fingerprint("app_beta", "database_connection_error", "Database connection failed", None)
    assert fp1 != fp2


def test_sensitive_information_is_redacted():
    agent = MonitoringAgent()

    message = (
        "Login failed for neha@example.com "
        "with password=abc123 and api_key:XYZ123"
    )

    sanitized = agent.redact_sensitive_data(message)

    assert sanitized is not None
    assert "neha@example.com" not in sanitized
    assert "abc123" not in sanitized
    assert "XYZ123" not in sanitized
    assert "[REDACTED_EMAIL]" in sanitized
    assert "[REDACTED]" in sanitized


def test_bearer_token_redaction():
    agent = MonitoringAgent()
    sanitized = agent.redact_sensitive_data("Failed with Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig")
    assert sanitized == "Failed with Bearer [REDACTED]"


def test_authorization_header_redaction():
    agent = MonitoringAgent()
    sanitized = agent.redact_sensitive_data("Header Authorization: Bearer secret_token_123 failed")
    assert sanitized is not None
    assert "secret_token_123" not in sanitized
    assert "Authorization: [REDACTED]" in sanitized


def test_database_credential_redaction():
    agent = MonitoringAgent()
    sanitized = agent.redact_sensitive_data("Connect failed: postgresql://admin:supersecret@db.internal:5432/prod")
    assert sanitized is not None
    assert "admin" not in sanitized
    assert "supersecret" not in sanitized
    assert "postgresql://[REDACTED_CREDENTIALS]@db.internal:5432/prod" in sanitized


def test_url_query_parameter_redaction():
    agent = MonitoringAgent()
    sanitized = agent.redact_sensitive_data("GET https://api.example.com/v1/data?api_key=sk_live_123&page=2")
    assert sanitized is not None
    assert "sk_live_123" not in sanitized
    assert "api_key=[REDACTED]&page=2" in sanitized


def test_nested_metadata_redaction():
    agent = MonitoringAgent()
    metadata = {
        "user": {"email": "dev@example.com", "password": "pw123"},
        "headers": [{"Authorization": "Bearer tok_999"}],
        "url": "https://svc.local?token=abc_xyz",
    }
    sanitized = agent.redact_metadata(metadata)
    assert sanitized["user"]["email"] == "[REDACTED_EMAIL]"
    assert sanitized["user"]["password"] == "[REDACTED]"
    assert sanitized["headers"][0]["Authorization"] == "[REDACTED]"
    assert sanitized["url"] == "https://svc.local?token=[REDACTED]"


def test_unsupported_error_requires_manual_review():
    agent = MonitoringAgent()

    unsupported_log = {
        "source_event_id": "evt_0099",
        "timestamp": "2026-11-27T10:00:00Z",
        "level": "ERROR",
        "message": "Permission denied while reading configuration.",
        "app_id": "sample_app",
        "repository_revision": "demo-revision-001",
        "stack_trace": None,
        "metadata": {},
    }

    incident = agent.process_log(unsupported_log)

    assert incident is not None
    assert incident.error_type == "unsupported_error"
    assert incident.status == IncidentStatus.MANUAL_REVIEW


def test_invalid_input_handling():
    agent = MonitoringAgent()
    with pytest.raises(ValidationError):
        agent.process_log({"level": "ERROR", "message": "Missing required fields"})


def test_missing_optional_fields():
    agent = MonitoringAgent()
    log = {
        "source_event_id": "evt_0100",
        "timestamp": "2026-11-28T10:00:00Z",
        "level": "ERROR",
        "message": "ConnectionError: host unreachable",
        "app_id": "sample_app",
    }
    incident = agent.process_log(log)
    assert incident is not None
    assert incident.repository_revision is None
    assert incident.stack_trace is None


def test_utc_timestamp_behavior():
    log = ApplicationLog(
        source_event_id="evt_0101",
        timestamp="2026-11-28T10:00:00+05:30",
        level="error",
        message="Database connection failed",
        app_id="sample_app",
    )
    assert log.timestamp.tzinfo == timezone.utc
    assert log.timestamp.hour == 4
    assert log.level == "ERROR"


def test_incident_payload_schema_validation_and_handoff():
    class StubManager:
        def __init__(self) -> None:
            self.received: list[DetectedIncident] = []

        def submit_incident(self, incident: DetectedIncident) -> str:
            self.received.append(incident)
            return incident.incident_id

    agent = MonitoringAgent(dedup_store=InMemoryDeduplicationStore())
    sample_logs = load_sample_logs()
    incident = agent.process_log(sample_logs["error_log"])
    assert incident is not None
    assert incident.schema_version == "1.0"
    assert incident.stage == AgentType.MONITORING

    manager = StubManager()
    returned_id = agent.handoff_incident(incident, manager)
    assert returned_id == incident.incident_id
    assert len(manager.received) == 1
