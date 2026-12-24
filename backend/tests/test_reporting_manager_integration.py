"""Integration tests for ReportingAgentAdapter and Manager reporting stage."""

import asyncio
from datetime import UTC, datetime

from backend.app.agents.registry import AgentInput, AgentRegistry, AgentType
from backend.app.agents.reporting_adapter import ReportingAgentAdapter


def test_registry_uses_reporting_agent_adapter():
    registry = AgentRegistry()
    agent = registry.get(AgentType.REPORTING)
    assert isinstance(agent, ReportingAgentAdapter)


def test_missing_persisted_verification_artifact_forces_manual_review():
    adapter = ReportingAgentAdapter()
    ts = datetime.now(UTC).isoformat()
    inp = AgentInput(
        incident_id="inc_int_1",
        run_id="run_int_1",
        repository_revision="rev_1",
        extra={
            "outcome": "resolved",
            "report_version": 1,
            "verification_artifact_exists": False,
            "diagnosis": {"incident_id": "inc_int_1", "run_id": "run_int_1", "status": "available"},
            "repair": {
                "incident_id": "inc_int_1",
                "run_id": "run_int_1",
                "candidate_id": "cand_1",
                "patch_hash": "hash_1",
            },
            "testing": {
                "incident_id": "inc_int_1",
                "run_id": "run_int_1",
                "candidate_id": "cand_1",
                "patch_hash": "hash_1",
                "status": "passed",
            },
            "approval": {
                "decision": "approve",
                "decision_at": ts,
                "candidate_id": "cand_1",
                "patch_hash": "hash_1",
                "diagnosis_approved": True,
            },
            "verification": {
                "status": "passed",
                "evidence_reference": "verify_cand_1",
                "incident_id": "inc_int_1",
                "run_id": "run_int_1",
                "candidate_id": "cand_1",
                "patch_hash": "hash_1",
                "applied": True,
            },
        },
    )
    out = asyncio.run(adapter.execute(inp))
    assert out.success is True
    assert out.data["outcome"] == "manual_review"


def test_complete_verified_evidence_returns_resolved_with_markdown_and_html():
    adapter = ReportingAgentAdapter()
    ts = datetime.now(UTC).isoformat()
    inp = AgentInput(
        incident_id="inc_int_2",
        run_id="run_int_2",
        repository_revision="rev_2",
        extra={
            "outcome": "resolved",
            "report_version": 1,
            "verification_artifact_exists": True,
            "diagnosis": {"incident_id": "inc_int_2", "run_id": "run_int_2", "status": "available"},
            "repair": {
                "incident_id": "inc_int_2",
                "run_id": "run_int_2",
                "candidate_id": "cand_2",
                "patch_hash": "hash_2",
            },
            "testing": {
                "incident_id": "inc_int_2",
                "run_id": "run_int_2",
                "candidate_id": "cand_2",
                "patch_hash": "hash_2",
                "status": "passed",
            },
            "approval": {
                "decision": "approve",
                "decision_at": ts,
                "candidate_id": "cand_2",
                "patch_hash": "hash_2",
                "diagnosis_approved": True,
            },
            "verification": {
                "status": "passed",
                "evidence_reference": "art_verify_2",
                "incident_id": "inc_int_2",
                "run_id": "run_int_2",
                "candidate_id": "cand_2",
                "patch_hash": "hash_2",
                "applied": True,
            },
        },
    )
    out = asyncio.run(adapter.execute(inp))
    assert out.success is True
    assert out.data["outcome"] == "resolved"
    assert "# SENTINEL AI" in out.data["markdown"]
    assert "<html" in out.data["html"]


def test_incident_out_serializes_naive_utc_datetime_with_z():
    import json
    from backend.app.schemas.common import IncidentOut

    inc = IncidentOut(
        id="inc_tz_1",
        application_id="app_demo",
        source_event_id="evt_1",
        fingerprint="fp_1",
        severity="medium",
        error_type="NullReferenceError",
        message="Test",
        status="detected",
        current_stage="detected",
        repository_revision="abc123",
        active_run_id=None,
        detected_at=datetime(2026, 12, 19, 16, 56, 25, 644502),
        resolved_at=None,
    )
    payload = json.loads(inc.model_dump_json())
    assert payload["detected_at"] == "2026-12-19T16:56:25.644502Z"
    assert payload["resolved_at"] is None
