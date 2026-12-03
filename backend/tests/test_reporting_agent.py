
import pytest

from backend.reporting.reporting_agent import ReportingAgent
from backend.schemas import ReportOutcome


def test_generate_report_with_missing_workflow_results():
    agent = ReportingAgent()

    report = agent.generate_report(
        incident_id="inc_test_001"
    )

    assert report.incident_id == "inc_test_001"
    assert report.report_version == 1
    assert report.final_outcome == ReportOutcome.MANUAL_REVIEW
    assert report.status == "reported"
    assert len(report.limitations) > 0


def test_generate_report_preserves_stage_history():
    agent = ReportingAgent()

    history = [
        {"stage": "monitoring", "status": "completed"},
        {"stage": "diagnosis", "status": "completed"},
    ]

    report = agent.generate_report(
        incident_id="inc_test_002",
        stage_history=history,
    )

    assert report.stage_history == history


def test_generate_report_uses_requested_version():
    agent = ReportingAgent()

    report = agent.generate_report(
        incident_id="inc_test_003",
        report_version=2,
    )

    assert report.report_version == 2


def test_generate_report_rejects_invalid_version():
    agent = ReportingAgent()

    with pytest.raises(ValueError):
        agent.generate_report(
            incident_id="inc_test_004",
            report_version=0,
        )


def test_report_summary_contains_incident_id():
    agent = ReportingAgent()

    report = agent.generate_report(
        incident_id="inc_test_005"
    )

    assert "inc_test_005" in report.summary
