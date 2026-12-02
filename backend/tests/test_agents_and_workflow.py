"""Tests for hardened Diagnosis, Repair, Testing integrations, cancellation, and API contracts."""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.registry import AgentInput, AgentOutput, AgentProtocol, AgentType, get_registry
from app.core.errors import DiagnosisApprovalRequiredError
from app.db.models import Diagnosis
from app.diagnosis.repository import compute_diagnosis_result_sha256
from app.services.manager import ManagerAgent

pytestmark = pytest.mark.asyncio


class _MockAgent(AgentProtocol):
    def __init__(self, agent_type: AgentType, handler, timeout_seconds: int = 5):
        self.agent_type = agent_type
        self.name = f"Mock {agent_type.value}"
        self.owner = "Test"
        self.responsibility = "Test mock"
        self.inputs = []
        self.outputs = []
        self.timeout_seconds = timeout_seconds
        self._handler = handler

    async def execute(self, inp: AgentInput) -> AgentOutput:
        return await self._handler(inp)


async def _seed_incident_at_stage(db_session: AsyncSession, stage: str = "detected") -> tuple[str, str]:
    manager = ManagerAgent(db_session)
    inc, _ = await manager.create_or_deduplicate_incident(
        application_id="app_demo",
        source_event_id=f"evt_{uuid.uuid4().hex[:6]}",
        fingerprint=f"fp_{uuid.uuid4().hex[:8]}",
        severity="high",
        error_type="NullReferenceError",
        message="Test error",
        source_log="trace",
        repository_revision="abc123",
    )
    run = await manager.start_run(inc.id, "tester")
    if stage != "detected":
        inc.status = stage
        inc.current_stage = stage
        run.state = stage
        await db_session.commit()
    return inc.id, run.id


async def _approve_seed_diagnosis(db_session: AsyncSession, incident_id: str, run_id: str) -> None:
    """Create a digest-bound test diagnosis and approve it through Manager's review service."""
    evidence = [
        {
            "file_path": "src/registration.py",
            "symbol": "register_user",
            "start_line": 1,
            "end_line": 1,
            "repository_revision": "abc123",
            "artifact_id": "source-test-1",
            "excerpt": "def register_user():",
        }
    ]
    digest = compute_diagnosis_result_sha256(
        incident_id=incident_id,
        run_id=run_id,
        repository_revision="abc123",
        status="completed",
        hypothesis="A test diagnosis with a bound citation.",
        confidence_label="high",
        uncertainty="Test fixture.",
        suggested_direction="Test repair.",
        evidence=evidence,
    )
    diagnosis_id = f"diag_{uuid.uuid4().hex[:12]}"
    db_session.add(
        Diagnosis(
            id=diagnosis_id,
            incident_id=incident_id,
            run_id=run_id,
            hypothesis="A test diagnosis with a bound citation.",
            confidence_label="high",
            uncertainty="Test fixture.",
            suggested_direction="Test repair.",
            evidence_json=json.dumps(evidence),
            status="completed",
            repository_revision="abc123",
            result_sha256=digest,
            review_status="pending_review",
        )
    )
    await db_session.commit()
    await ManagerAgent(db_session).review_diagnosis(
        incident_id=incident_id,
        diagnosis_id=diagnosis_id,
        run_id=run_id,
        repository_revision="abc123",
        diagnosis_sha256=digest,
        decision="approve",
        actor_id="test_reviewer",
        actor_role="reviewer",
    )


# ── Diagnosis hardening ───────────────────────────────────────────────────────


async def test_diagnosis_empty_evidence_forces_manual_review(db_session: AsyncSession):
    registry = get_registry()
    original = registry.get(AgentType.DIAGNOSIS)
    try:

        async def bad_diag(_inp):
            return AgentOutput(
                success=True,
                data={
                    "status": "completed",
                    "hypothesis": "Some guess without evidence",
                    "confidence_label": "high",
                    "evidence": [],
                },
            )

        registry.register(_MockAgent(AgentType.DIAGNOSIS, bad_diag))
        inc_id, _ = await _seed_incident_at_stage(db_session, "detected")
        res = await ManagerAgent(db_session).run_diagnosis_stage(inc_id)
        assert res["status"] == "manual_review"
    finally:
        registry.register(original)


async def test_diagnosis_revision_mismatch_forces_manual_review(db_session: AsyncSession):
    registry = get_registry()
    original = registry.get(AgentType.DIAGNOSIS)
    try:

        async def bad_rev(_inp):
            return AgentOutput(
                success=True,
                data={
                    "status": "completed",
                    "root_cause": "Null pointer",
                    "confidence_label": "high",
                    "affected_files": [
                        {
                            "file_path": "src/registration.py",
                            "symbol": "register_user",
                            "start_line": 10,
                            "end_line": 12,
                            "repository_revision": "WRONG_REV",
                        }
                    ],
                },
            )

        registry.register(_MockAgent(AgentType.DIAGNOSIS, bad_rev))
        inc_id, _ = await _seed_incident_at_stage(db_session, "detected")
        res = await ManagerAgent(db_session).run_diagnosis_stage(inc_id)
        assert res["status"] == "manual_review"
    finally:
        registry.register(original)


# ── Repair hardening ──────────────────────────────────────────────────────────


async def test_repair_rejects_malformed_diff(db_session: AsyncSession):
    registry = get_registry()
    original = registry.get(AgentType.REPAIR)
    try:

        async def bad_repair(_inp):
            return AgentOutput(
                success=True,
                data={
                    "diff": "not a unified diff at all",
                    "patch_hash": "sha256:fake",
                    "changed_files": ["src/registration.py"],
                    "base_revision": "abc123",
                },
            )

        registry.register(_MockAgent(AgentType.REPAIR, bad_repair))
        inc_id, run_id = await _seed_incident_at_stage(db_session, "awaiting_diagnosis_review")
        await _approve_seed_diagnosis(db_session, inc_id, run_id)
        res = await ManagerAgent(db_session).run_repair_stage(inc_id)
        assert res["status"] == "manual_review"
        assert "malformed" in res["error"].lower()
    finally:
        registry.register(original)


async def test_repair_cannot_bypass_pending_diagnosis_review(db_session: AsyncSession):
    incident_id, _ = await _seed_incident_at_stage(db_session, "awaiting_diagnosis_review")
    with pytest.raises(DiagnosisApprovalRequiredError):
        await ManagerAgent(db_session).run_repair_stage(incident_id)


async def test_repair_rejects_hash_mismatch_and_traversal(db_session: AsyncSession):
    registry = get_registry()
    original = registry.get(AgentType.REPAIR)
    try:

        async def unsafe_repair(_inp):
            return AgentOutput(
                success=True,
                data={
                    "diff": "--- a/../../etc/passwd\n+++ b/../../etc/passwd\n@@ -1 +1 @@\n-a\n+b\n",
                    "patch_hash": "sha256:000000000000",
                    "changed_files": ["../../etc/passwd"],
                    "base_revision": "abc123",
                },
            )

        registry.register(_MockAgent(AgentType.REPAIR, unsafe_repair))
        inc_id, run_id = await _seed_incident_at_stage(db_session, "awaiting_diagnosis_review")
        await _approve_seed_diagnosis(db_session, inc_id, run_id)
        res = await ManagerAgent(db_session).run_repair_stage(inc_id)
        assert res["status"] == "manual_review"
        assert "unsafe" in res["error"].lower() or "hash" in res["error"].lower()
    finally:
        registry.register(original)


async def test_repair_timeout_transitions_timed_out(db_session: AsyncSession):
    registry = get_registry()
    original = registry.get(AgentType.REPAIR)
    try:

        async def slow_repair(_inp):
            await asyncio.sleep(1.0)
            return AgentOutput(success=True, data={})

        registry.register(_MockAgent(AgentType.REPAIR, slow_repair, timeout_seconds=0.05))
        inc_id, run_id = await _seed_incident_at_stage(db_session, "awaiting_diagnosis_review")
        await _approve_seed_diagnosis(db_session, inc_id, run_id)
        res = await ManagerAgent(db_session).run_repair_stage(inc_id)
        assert res["status"] == "timed_out"
    finally:
        registry.register(original)


# ── Testing hardening ─────────────────────────────────────────────────────────


async def test_testing_rejects_empty_checks_false_positive(db_session: AsyncSession):
    registry = get_registry()
    original = registry.get(AgentType.TESTING)
    try:
        inc_id, run_id = await _seed_incident_at_stage(db_session, "awaiting_diagnosis_review")
        manager = ManagerAgent(db_session)
        await _approve_seed_diagnosis(db_session, inc_id, run_id)
        await manager.run_repair_stage(inc_id)

        async def empty_checks(inp):
            return AgentOutput(
                success=True,
                data={
                    "candidate_id": inp.extra["candidate_id"],
                    "patch_hash": inp.extra["patch_hash"],
                    "status": "passed",
                    "checks": [],
                },
            )

        registry.register(_MockAgent(AgentType.TESTING, empty_checks))
        res = await manager.run_testing_stage(inc_id)
        assert res["all_passed"] is False
        assert res["status"] != "passed"
    finally:
        registry.register(original)


async def test_testing_rejects_nonzero_exit_code(db_session: AsyncSession):
    registry = get_registry()
    original = registry.get(AgentType.TESTING)
    try:
        inc_id, run_id = await _seed_incident_at_stage(db_session, "awaiting_diagnosis_review")
        manager = ManagerAgent(db_session)
        await _approve_seed_diagnosis(db_session, inc_id, run_id)
        await manager.run_repair_stage(inc_id)

        async def lying_test(inp):
            return AgentOutput(
                success=True,
                data={
                    "candidate_id": inp.extra["candidate_id"],
                    "patch_hash": inp.extra["patch_hash"],
                    "status": "passed",
                    "checks": [
                        {
                            "name": "repro",
                            "status": "passed",
                            "exit_code": 1,
                            "duration_ms": 100,
                            "evidence": "Failed assertion",
                        }
                    ],
                },
            )

        registry.register(_MockAgent(AgentType.TESTING, lying_test))
        res = await manager.run_testing_stage(inc_id)
        assert res["all_passed"] is False
    finally:
        registry.register(original)


async def test_testing_timeout_transitions_timed_out(db_session: AsyncSession):
    registry = get_registry()
    original = registry.get(AgentType.TESTING)
    try:
        inc_id, run_id = await _seed_incident_at_stage(db_session, "awaiting_diagnosis_review")
        manager = ManagerAgent(db_session)
        await _approve_seed_diagnosis(db_session, inc_id, run_id)
        await manager.run_repair_stage(inc_id)

        async def slow_test(_inp):
            await asyncio.sleep(1.0)
            return AgentOutput(success=True, data={})

        registry.register(_MockAgent(AgentType.TESTING, slow_test, timeout_seconds=0.05))
        res = await manager.run_testing_stage(inc_id)
        assert res["all_passed"] is False
        assert res["status"] == "timeout"
    finally:
        registry.register(original)


# ── API: Cancellation, partial settings, severity sort ────────────────────────


async def test_workflow_cancel_endpoint(client: AsyncClient):
    r = await client.post(
        "/api/v1/incidents",
        json={
            "application_id": "app_demo",
            "source_event_id": "evt_cancel",
            "fingerprint": f"fp_cancel_{uuid.uuid4().hex[:8]}",
            "severity": "medium",
            "error_type": "NullReferenceError",
            "message": "Cancel test",
            "source_log": "",
            "repository_revision": "abc123",
        },
    )
    inc_id = r.json()["data"]["id"]
    await client.post(f"/api/v1/incidents/{inc_id}/runs")

    cancel_r = await client.post(f"/api/v1/incidents/{inc_id}/workflow/cancel")
    assert cancel_r.status_code == 200
    assert cancel_r.json()["data"]["status"] == "cancelled"

    detail = await client.get(f"/api/v1/incidents/{inc_id}")
    assert detail.json()["data"]["status"] == "cancelled"


async def test_partial_settings_patch(client: AsyncClient):
    r = await client.patch("/api/v1/settings", json={"monitoring_interval_seconds": 25})
    assert r.status_code == 200
    assert r.json()["data"]["monitoring_interval_seconds"] == 25
    assert r.json()["data"]["max_candidate_revisions"] == 2


async def test_severity_desc_sorting(client: AsyncClient):
    for sev in ("low", "critical", "medium", "high"):
        await client.post(
            "/api/v1/incidents",
            json={
                "application_id": "app_demo",
                "source_event_id": f"evt_{sev}",
                "fingerprint": f"fp_sort_{sev}_{uuid.uuid4().hex[:6]}",
                "severity": sev,
                "error_type": "NullReferenceError",
                "message": f"{sev} error",
                "source_log": "",
                "repository_revision": "abc123",
            },
        )

    r = await client.get("/api/v1/incidents?sort=severity_desc&limit=10")
    assert r.status_code == 200
    sevs = [item["severity"] for item in r.json()["data"]["items"]]
    assert sevs[0] == "critical"
    assert sevs.index("critical") < sevs.index("high") < sevs.index("medium") < sevs.index("low")
