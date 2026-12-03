
"""Schema validation, fixture, and JSON contract tests for Phase 1."""

from __future__ import annotations

import json
from datetime import timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from backend.schemas import (
    ApiResponse,
    ApplicationLog,
    CheckStatus,
    DetectedIncident,
    DiagnosisResult,
    IncidentProjection,
    IncidentReport,
    IncidentSeverity,
    IncidentStatus,
    RepairResult,
    ReportOutcome,
    TestingResult,
    ReportProjection,
)

BASE_DIR = Path(__file__).resolve().parents[1]
SAMPLE_LOGS_PATH = BASE_DIR / "sample_logs" / "sample_logs.json"
SAMPLE_INCIDENTS_PATH = BASE_DIR / "tests" / "fixtures" / "sample_incidents.json"


def _load_json(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def test_sample_logs_fixtures_validate() -> None:
    logs = _load_json(SAMPLE_LOGS_PATH)

    for key in (
        "normal_log",
        "warning_log",
        "error_log",
        "critical_log",
        "duplicate_error_log",
    ):
        model = ApplicationLog.model_validate(logs[key])
        assert model.timestamp.tzinfo == timezone.utc
        assert model.level in {"INFO", "WARNING", "ERROR", "CRITICAL"}

        round_trip = ApplicationLog.model_validate_json(model.model_dump_json())
        assert round_trip == model


def test_sample_incident_and_downstream_fixtures_validate() -> None:
    fixtures = _load_json(SAMPLE_INCIDENTS_PATH)

    incident = DetectedIncident.model_validate(fixtures["detected_incident"])
    assert incident.severity == IncidentSeverity.HIGH
    assert incident.status == IncidentStatus.DETECTED

    diagnosis = DiagnosisResult.model_validate(fixtures["diagnosis_result"])
    repair = RepairResult.model_validate(fixtures["repair_result"])
    testing_pass = TestingResult.model_validate(fixtures["testing_result_passed"])
    testing_fail = TestingResult.model_validate(fixtures["testing_result_failed"])

    assert testing_pass.status == CheckStatus.PASSED
    assert testing_fail.status == CheckStatus.FAILED
    assert testing_fail.error is not None

    report = IncidentReport(
        incident_id=incident.incident_id,
        run_id=incident.run_id,
        summary="Database connection error diagnosed, patched, and verified.",
        diagnosis=diagnosis,
        patch=repair,
        testing=testing_pass,
        final_outcome=ReportOutcome.RESOLVED,
    )

    envelope = ApiResponse[IncidentReport](data=report)
    restored = ApiResponse[IncidentReport].model_validate_json(
        envelope.model_dump_json()
    )

    assert restored.data.incident_id == incident.incident_id
    assert restored.meta.schema_version == "1.0"


def test_invalid_severity_rejected() -> None:
    with pytest.raises(ValidationError):
        DetectedIncident(
            source_event_id="evt_999",
            error_type="DB_ERROR",
            message="Failure",
            severity="extreme",
            app_id="sample_app",
        )


def test_invalid_timestamp_rejected() -> None:
    with pytest.raises(ValidationError):
        ApplicationLog(
            source_event_id="evt_999",
            timestamp="not-a-timestamp",
            level="ERROR",
            message="Failure",
            app_id="sample_app",
        )


def test_missing_required_fields_rejected() -> None:
    with pytest.raises(ValidationError):
        ApplicationLog(
            level="ERROR",
            message="Missing source_event_id and app_id",
        )


def test_incident_projection_validates() -> None:
    incident = IncidentProjection(
        id="inc_0002",
        application_id="sample_app",
        source_event_id="evt_0004",
        fingerprint="fp_sample_0004",
        severity="high",
        error_type="DATABASE_CONNECTION_ERROR",
        message="Database connection failed.",
        status="detected",
        current_stage="monitoring",
        repository_revision="demo-revision-001",
        active_run_id="run_0002",
        detected_at="2026-11-27T09:00:00Z",
        resolved_at=None,
    )

    assert incident.id == "inc_0002"
    assert incident.detected_at.tzinfo == timezone.utc
    assert incident.resolved_at is None


def test_incident_projection_rejects_naive_timestamp() -> None:
    with pytest.raises(ValidationError):
        IncidentProjection(
            id="inc_0003",
            application_id="sample_app",
            source_event_id="evt_0005",
            fingerprint="fp_sample_0005",
            severity="medium",
            error_type="TEST_ERROR",
            message="Test incident.",
            status="detected",
            current_stage="monitoring",
            repository_revision="demo-revision-001",
            detected_at="2026-11-27T09:00:00",

        )

def test_report_projection_validates() -> None:
    report = ReportProjection(
        id="report_0001",
        incident_id="inc_0001",
        version=1,
        outcome="reported",
        report_artifact_id="artifact://reports/report_0001",
        summary="Incident investigation completed.",
        limitations=["Only the local demo application was tested."],
        generated_at="2026-11-27T10:00:00Z",
    )

    assert report.id == "report_0001"
    assert report.incident_id == "inc_0001"
    assert report.outcome == IncidentStatus.REPORTED
    assert report.generated_at.tzinfo == timezone.utc


def test_report_projection_rejects_naive_timestamp() -> None:
    with pytest.raises(ValidationError):
        ReportProjection(
            id="report_0002",
            incident_id="inc_0002",
            version=1,
            outcome="reported",
            report_artifact_id="artifact://reports/report_0002",
            summary="Test report.",
            generated_at="2026-11-27T10:00:00",
        )
