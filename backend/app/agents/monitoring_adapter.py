"""Manager-to-MonitoringAgent adapter for SENTINEL AI."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from backend.monitoring.monitoring_agent import MonitoringAgent
from backend.schemas import ApplicationLog

from .registry import AgentInput, AgentOutput, AgentType, _StubAgent

if TYPE_CHECKING:
    from ..db.models import Incident
    from ..services.manager import ManagerAgent


class MonitoringAgentAdapter(_StubAgent):
    """Adapter bridging Manager's AgentProtocol to Neha's MonitoringAgent."""

    agent_type = AgentType.MONITORING
    name = "Monitoring Agent"
    owner = "Neha"
    responsibility = "Validates logs, redacts secrets, classifies errors, and deduplicates incidents."
    inputs = ["Allowlisted sample logs"]
    outputs = ["Sanitized, deduplicated incident events"]

    def __init__(self) -> None:
        super().__init__()
        self._agent = MonitoringAgent()

    async def execute(self, inp: AgentInput) -> AgentOutput:
        """Process a raw_log from AgentInput.extra without DB persistence."""
        start = datetime.now(UTC)
        extra = inp.extra or {}
        raw_log = extra.get("raw_log")
        if raw_log is None:
            return AgentOutput(
                success=False,
                error="Missing 'raw_log' in AgentInput.extra.",
                data={},
            )

        try:
            log_dict = dict(raw_log) if isinstance(raw_log, dict) else raw_log.model_dump()
            if inp.repository_revision and not log_dict.get("repository_revision"):
                log_dict["repository_revision"] = inp.repository_revision
            incident = self._agent.process_log(log_dict)
            duration_ms = int((datetime.now(UTC) - start).total_seconds() * 1000)
            return AgentOutput(
                success=True,
                duration_ms=duration_ms,
                data={
                    "stub": False,
                    "ignored_or_duplicate": incident is None,
                    "incident": incident.model_dump(mode="json") if incident is not None else None,
                },
            )
        except Exception as exc:
            duration_ms = int((datetime.now(UTC) - start).total_seconds() * 1000)
            return AgentOutput(
                success=False,
                duration_ms=duration_ms,
                error=str(exc),
                data={},
            )

    async def ingest_log(
        self,
        raw_log: ApplicationLog | dict[str, Any],
        manager: ManagerAgent,
    ) -> tuple[Incident | None, bool]:
        """Validate, redact, classify, and hand off a log to Manager for DB persistence.

        Fingerprints are marked seen only after Manager.create_or_deduplicate_incident
        succeeds, keeping failed or rejected submissions retryable.
        """
        log = (
            ApplicationLog.model_validate(raw_log.model_dump())
            if isinstance(raw_log, ApplicationLog)
            else ApplicationLog.model_validate(raw_log)
        )

        if log.level not in {"ERROR", "CRITICAL"}:
            return None, False

        error_type, severity, _status = self._agent.classify_error(log)
        safe_message = self._agent.redact_sensitive_data(log.message) or ""
        safe_stack_trace = self._agent.redact_sensitive_data(log.stack_trace)
        fingerprint = self._agent.create_fingerprint(
            app_id=log.app_id,
            error_type=error_type,
            message=safe_message,
            stack_trace=safe_stack_trace,
        )

        if self._agent._dedup_store.is_duplicate(fingerprint):
            existing, _ = await manager.create_or_deduplicate_incident(
                application_id=log.app_id,
                source_event_id=log.source_event_id,
                fingerprint=fingerprint,
                severity=severity.value,
                error_type=error_type,
                message=safe_message,
                source_log=safe_stack_trace or safe_message,
                repository_revision=log.repository_revision or "HEAD",
            )
            return existing, False

        incident, created = await manager.create_or_deduplicate_incident(
            application_id=log.app_id,
            source_event_id=log.source_event_id,
            fingerprint=fingerprint,
            severity=severity.value,
            error_type=error_type,
            message=safe_message,
            source_log=safe_stack_trace or safe_message,
            repository_revision=log.repository_revision or "HEAD",
        )
        self._agent._dedup_store.mark_seen(fingerprint)
        return incident, created
