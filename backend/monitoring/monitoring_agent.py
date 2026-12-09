"""Monitoring Agent for SENTINEL AI.

Validates application logs, detects supported error patterns,
redacts sensitive information, deduplicates events, and creates
incident handoff records for the Manager Agent.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, Protocol

from backend.schemas import (
    AgentType,
    ApplicationLog,
    DetectedIncident,
    IncidentSeverity,
    IncidentStatus,
)

if TYPE_CHECKING:
    from backend.tracking.service import IncidentTrackingService

_SENSITIVE_KEY_NAMES = frozenset(
    {
        "password",
        "passwords",
        "passwd",
        "api_key",
        "api_keys",
        "apikey",
        "secret",
        "secrets",
        "client_secret",
        "private_key",
        "access_token",
        "token",
        "tokens",
        "authorization",
        "auth_header",
    }
)


class DeduplicationStore(Protocol):
    """Interface for incident fingerprint deduplication storage.

    Designed so the in-memory store can later be replaced by a
    persistent store managed by the shared backend (Delvin).
    """

    def is_duplicate(self, fingerprint: str) -> bool:
        """Return True if the fingerprint has already been seen."""
        ...

    def mark_seen(self, fingerprint: str) -> None:
        """Record a fingerprint as seen."""
        ...

    def clear(self) -> None:
        """Clear stored fingerprints."""
        ...


class InMemoryDeduplicationStore:
    """In-memory implementation of DeduplicationStore for local/prototype use."""

    def __init__(self) -> None:
        self._seen_fingerprints: set[str] = set()

    def is_duplicate(self, fingerprint: str) -> bool:
        return fingerprint in self._seen_fingerprints

    def mark_seen(self, fingerprint: str) -> None:
        self._seen_fingerprints.add(fingerprint)

    def clear(self) -> None:
        self._seen_fingerprints.clear()


class ManagerHandoffProtocol(Protocol):
    """Decoupled handoff interface for submitting incidents to the Manager Agent."""

    def submit_incident(self, incident: DetectedIncident) -> Any:
        """Submit a normalized DetectedIncident to the Manager Agent."""
        ...


class MonitoringAgent:
    """Processes application logs and produces deduplicated incidents."""

    def __init__(
        self,
        dedup_store: DeduplicationStore | None = None,
        tracking_service: IncidentTrackingService | None = None,
    ) -> None:
        self._dedup_store: DeduplicationStore = (
            dedup_store if dedup_store is not None else InMemoryDeduplicationStore()
        )
        self._tracking_service = tracking_service

    @staticmethod
    def redact_sensitive_data(text: str | None) -> str | None:
        """Redact common secrets, tokens, headers, DB credentials, URL params, and emails."""

        if text is None:
            return None

        patterns = [
            # Database connection strings with embedded credentials
            (
                r"(?i)\b([a-z][a-z0-9+.-]*://)([^/\s:@]+:[^/\s@]*|[^/\s:@]+)@",
                r"\1[REDACTED_CREDENTIALS]@",
            ),
            # Authorization headers (e.g. Authorization: Bearer xxx or Authorization: Basic xxx)
            (
                r"(?i)\b(Authorization\s*:\s*)(?:Bearer|Basic|Token)\s+[A-Za-z0-9._~+/=-]+",
                r"\1[REDACTED]",
            ),
            (
                r"(?i)\b(Authorization\s*:\s*)[^\s,;]+",
                r"\1[REDACTED]",
            ),
            # Bearer tokens
            (
                r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+",
                "Bearer [REDACTED]",
            ),
            # Sensitive URL query parameters
            (
                r"(?i)([?&](?:api_key|apikey|token|access_token|secret|password|passwd|auth|key)=)([^&\s]+)",
                r"\1[REDACTED]",
            ),
            # JSON-formatted secrets
            (
                r'(?i)("?(?:password|passwd|api[_-]?key|secret|client[_-]?secret|private[_-]?key|access[_-]?token|token|authorization)"?\s*:\s*")[^"]*(")',
                r"\1[REDACTED]\2",
            ),
            # Quoted credentials (supports multiword values)
            (
                r'(?i)\b(password|passwd|api[_-]?key|secret|client[_-]?secret|private[_-]?key|access[_-]?token|token)(\s*[:=]\s*)(["\']).*?\3',
                r"\1\2\3[REDACTED]\3",
            ),
            # Key-value secrets
            (
                (
                    r"(?i)\b(password|passwd|api[_-]?key|secret|client[_-]?secret|private[_-]?key|access[_-]?token|token)"
                    r"(\s*[:=]\s*)[^\s,;&]+"
                ),
                r"\1\2[REDACTED]",
            ),
            # Email addresses
            (
                r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
                "[REDACTED_EMAIL]",
            ),
        ]

        sanitized = text
        for pattern, replacement in patterns:
            sanitized = re.sub(pattern, replacement, sanitized)

        return sanitized

    @classmethod
    def redact_metadata(cls, value: Any) -> Any:
        """Recursively redact sensitive values inside metadata dicts and lists."""
        if isinstance(value, dict):
            sanitized: dict[str, Any] = {}
            for key, item in value.items():
                key_lower = str(key).strip().lower().replace("-", "_")
                if key_lower in _SENSITIVE_KEY_NAMES:
                    if isinstance(item, list):
                        sanitized[key] = [
                            cls.redact_metadata(elem)
                            if isinstance(elem, (dict, list, tuple))
                            else "[REDACTED]"
                            for elem in item
                        ]
                    elif not isinstance(item, (dict, tuple)):
                        sanitized[key] = "[REDACTED]"
                    else:
                        sanitized[key] = cls.redact_metadata(item)
                else:
                    sanitized[key] = cls.redact_metadata(item)
            return sanitized
        if isinstance(value, list):
            return [cls.redact_metadata(item) for item in value]
        if isinstance(value, tuple):
            return tuple(cls.redact_metadata(item) for item in value)
        if isinstance(value, str):
            return cls.redact_sensitive_data(value)
        return value

    @staticmethod
    def classify_error(
        log: ApplicationLog,
    ) -> tuple[str, IncidentSeverity, IncidentStatus]:
        """Classify supported errors using explicit, limited rules."""

        content = f"{log.message}\n{log.stack_trace or ''}".lower()

        if (
            "database" in content
            and any(
                term in content
                for term in (
                    "connection",
                    "could not be established",
                    "host unreachable",
                )
            )
        ) or "connectionerror" in content:
            return (
                "database_connection_error",
                IncidentSeverity.HIGH,
                IncidentStatus.DETECTED,
            )

        if "runtimeerror" in content or (
            "worker" in content
            and any(
                term in content
                for term in (
                    "crash",
                    "failure",
                    "unhandled exception",
                )
            )
        ):
            return (
                "runtime_worker_error",
                IncidentSeverity.CRITICAL,
                IncidentStatus.DETECTED,
            )

        return (
            "unsupported_error",
            IncidentSeverity.HIGH,
            IncidentStatus.MANUAL_REVIEW,
        )

    @staticmethod
    def create_fingerprint(
        app_id: str,
        error_type: str,
        message: str,
        stack_trace: str | None,
        repository_revision: str | None = None,
    ) -> str:
        """Create a stable, revision-aware SHA-256 fingerprint without event ID or timestamp."""

        normalized_message = " ".join(message.lower().split())
        normalized_stack = " ".join((stack_trace or "").lower().split())

        fingerprint_source = json.dumps(
            [
                app_id,
                repository_revision or "",
                error_type,
                normalized_message,
                normalized_stack,
            ],
            separators=(",", ":"),
        )

        digest = hashlib.sha256(fingerprint_source.encode("utf-8")).hexdigest()

        return f"sha256:{digest}"

    def process_log(
        self,
        raw_log: ApplicationLog | dict,
    ) -> DetectedIncident | None:
        """Process one log and return an incident when appropriate."""

        log = (
            ApplicationLog.model_validate(raw_log.model_dump())
            if isinstance(raw_log, ApplicationLog)
            else ApplicationLog.model_validate(raw_log)
        )

        # Ignore normal and warning-level logs.
        if log.level not in {"ERROR", "CRITICAL"}:
            return None

        error_type, severity, status = self.classify_error(log)

        safe_message = self.redact_sensitive_data(log.message) or ""
        safe_stack_trace = self.redact_sensitive_data(log.stack_trace)

        fingerprint = self.create_fingerprint(
            app_id=log.app_id,
            error_type=error_type,
            message=safe_message,
            stack_trace=safe_stack_trace,
            repository_revision=log.repository_revision,
        )

        if self._dedup_store.is_duplicate(fingerprint):
            return None

        incident = DetectedIncident(
            source_event_id=log.source_event_id,
            error_type=error_type,
            message=safe_message,
            severity=severity,
            app_id=log.app_id,
            repository_revision=log.repository_revision,
            stack_trace=safe_stack_trace,
            fingerprint=fingerprint,
            stage=AgentType.MONITORING,
            status=status,
            input_revision=log.repository_revision,
        )

        if self._tracking_service is not None:
            incident = self._tracking_service.register_incident(incident)

        self._dedup_store.mark_seen(fingerprint)
        return incident

    def process_logs(
        self,
        logs: Iterable[ApplicationLog | dict],
    ) -> list[DetectedIncident]:
        """Process multiple logs and return all new incidents."""

        incidents: list[DetectedIncident] = []

        for log in logs:
            incident = self.process_log(log)

            if incident is not None:
                incidents.append(incident)

        return incidents

    def handoff_incident(
        self,
        incident: DetectedIncident,
        manager: ManagerHandoffProtocol,
    ) -> Any:
        """Submit a DetectedIncident to the Manager Agent via the handoff protocol."""
        return manager.submit_incident(incident)

    def process_and_handoff(
        self,
        raw_log: ApplicationLog | dict,
        manager: ManagerHandoffProtocol,
    ) -> tuple[DetectedIncident | None, Any]:
        """Process a log and submit to Manager; only mark seen after Manager accepts."""
        log = (
            ApplicationLog.model_validate(raw_log.model_dump())
            if isinstance(raw_log, ApplicationLog)
            else ApplicationLog.model_validate(raw_log)
        )
        if log.level not in {"ERROR", "CRITICAL"}:
            return None, None

        error_type, severity, status = self.classify_error(log)
        safe_message = self.redact_sensitive_data(log.message) or ""
        safe_stack_trace = self.redact_sensitive_data(log.stack_trace)
        fingerprint = self.create_fingerprint(
            app_id=log.app_id,
            error_type=error_type,
            message=safe_message,
            stack_trace=safe_stack_trace,
            repository_revision=log.repository_revision,
        )
        if self._dedup_store.is_duplicate(fingerprint):
            return None, None

        incident = DetectedIncident(
            source_event_id=log.source_event_id,
            error_type=error_type,
            message=safe_message,
            severity=severity,
            app_id=log.app_id,
            repository_revision=log.repository_revision,
            stack_trace=safe_stack_trace,
            fingerprint=fingerprint,
            stage=AgentType.MONITORING,
            status=status,
            input_revision=log.repository_revision,
        )
        ack = self.handoff_incident(incident, manager)
        accepted = ack is True or (
            isinstance(ack, dict)
            and (
                ack.get("accepted") is True
                or ack.get("ack") is True
                or ack.get("status") in {"accepted", "created", "ok"}
            )
        )
        if not accepted:
            return incident, ack

        if self._tracking_service is not None:
            incident = self._tracking_service.register_incident(incident)
        self._dedup_store.mark_seen(fingerprint)
        return incident, ack

    def reset_deduplication(self) -> None:
        """Clear the deduplication store."""
        self._dedup_store.clear()
