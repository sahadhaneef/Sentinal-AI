
"""Manager-to-ReportingAgent adapter for SENTINEL AI."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from backend.reporting import (
    HtmlReportRenderer,
    MarkdownReportRenderer,
    ReportingAgent,
)
from backend.schemas import (
    ApprovalInfo,
    DiagnosisResult,
    RepairResult,
    TestingResult,
    VerificationInfo,
)

from .registry import AgentInput, AgentOutput, AgentType, _StubAgent


class ReportingAgentAdapter(_StubAgent):
    """Adapter connecting the Manager Agent to the Reporting Agent."""

    agent_type = AgentType.REPORTING
    name = "Reporting Agent"
    owner = "Neha"
    responsibility = (
        "Generates reliable incident reports using persisted workflow evidence."
    )

    inputs = [
        "Diagnosis",
        "Repair",
        "Testing",
        "Approval",
        "Verification",
        "Stage history",
    ]

    outputs = [
        "Incident report",
        "Markdown report",
        "HTML report",
        "Final outcome",
        "Limitations",
    ]

    def __init__(self) -> None:
        super().__init__()
        self._agent = ReportingAgent()
        self._md_renderer = MarkdownReportRenderer()
        self._html_renderer = HtmlReportRenderer()

    async def execute(self, inp: AgentInput) -> AgentOutput:
        """Convert Manager evidence into schemas and generate a report."""

        start = datetime.now(UTC)
        extra: dict[str, Any] = inp.extra or {}

        try:
            # Convert persisted Manager evidence into report schemas.
            diagnosis = (
                DiagnosisResult.model_validate(extra["diagnosis"])
                if extra.get("diagnosis") is not None
                else None
            )

            repair = (
                RepairResult.model_validate(extra["repair"])
                if extra.get("repair") is not None
                else None
            )

            testing = (
                TestingResult.model_validate(extra["testing"])
                if extra.get("testing") is not None
                else None
            )

            approval = (
                ApprovalInfo.model_validate(
                    {k: v for k, v in extra["approval"].items() if k in ApprovalInfo.model_fields}
                )
                if extra.get("approval") is not None
                else None
            )

            verification = None

            if extra.get("verification") is not None:
                raw_verification = {
                    k: v
                    for k, v in extra["verification"].items()
                    if k in VerificationInfo.model_fields
                }

                # An evidence ID is not proof that an Artifact exists.
                # Only accept verification evidence confirmed by Manager.
                if not extra.get("verification_artifact_exists", False):
                    raw_verification["evidence_reference"] = None

                verification = VerificationInfo.model_validate(
                    raw_verification
                )

            # Generate the structured incident report.
            report = self._agent.generate_report(
                incident_id=inp.incident_id,
                report_version=int(extra.get("report_version", 1)),
                diagnosis=diagnosis,
                repair=repair,
                testing=testing,
                approval=approval,
                verification=verification,
                stage_history=extra.get("stage_history") or [],
            )

            # Render the report in both supported formats.
            markdown = self._md_renderer.render(report)
            html = self._html_renderer.render(report)

            duration_ms = int(
                (datetime.now(UTC) - start).total_seconds() * 1000
            )

            return AgentOutput(
                success=True,
                duration_ms=duration_ms,
                data={
                    "stub": False,
                    "outcome": report.final_outcome.value,
                    "summary": report.summary,
                    "limitations": report.limitations,
                    "markdown": markdown,
                    "html": html,
                    "report": report.model_dump(mode="json"),
                },
            )

        except Exception as exc:
            duration_ms = int(
                (datetime.now(UTC) - start).total_seconds() * 1000
            )

            return AgentOutput(
                success=False,
                duration_ms=duration_ms,
                error=f"{type(exc).__name__}: {exc}",
                data={},
            )
