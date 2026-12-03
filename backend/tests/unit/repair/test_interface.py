"""Exercise the Manager-facing protocol using an offline implementation."""

import asyncio

from backend.app.agents.repair import (
    DiagnosisInfo,
    RepairAgent,
    RepairError,
    RepairErrorCode,
    RepairRequest,
    RepairResult,
    SourceContext,
    SourceFile,
)


class OfflineRepairAgent:
    async def propose(self, request: RepairRequest) -> RepairResult:
        return RepairError(
            code=RepairErrorCode.MANUAL_REVIEW,
            message=request.diagnosis.uncertainty,
        )


def test_manager_can_await_a_typed_outcome() -> None:
    request = RepairRequest(
        application_id="app_demo",
        incident_id="inc_001",
        run_id="run_001",
        diagnosis=DiagnosisInfo(
            incident_id="inc_001",
            run_id="run_001",
            status="manual_review",
            hypothesis="",
            confidence_label="low",
            uncertainty="No evidence for an automated repair",
            suggested_direction="",
            evidence=(),
        ),
        source_context=SourceContext(
            base_revision="abc123",
            files=(
                SourceFile(
                    file_path="example.py",
                    content="",
                    content_hash="sha256:" + "a" * 64,
                ),
            ),
            allowed_files=("example.py",),
        ),
    )
    agent: RepairAgent = OfflineRepairAgent()

    outcome = asyncio.run(agent.propose(request))

    assert isinstance(outcome, RepairError)
    assert outcome.code == RepairErrorCode.MANUAL_REVIEW
    assert outcome.message == request.diagnosis.uncertainty
