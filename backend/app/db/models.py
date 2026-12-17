"""SQLAlchemy ORM models for all 15 database entities."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _now() -> datetime:
    return datetime.now(UTC)


def _uuid() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


# ?? Applications ?????????????????????????????????????????????????????????????


class Application(Base):
    __tablename__ = "applications"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    workspace_key: Mapped[str] = mapped_column(String, nullable=False)
    repository_revision: Mapped[str] = mapped_column(String, default="HEAD")
    monitoring_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String, default="healthy")  # healthy|degraded|offline
    supported_errors: Mapped[str] = mapped_column(Text, default="[]")  # JSON list
    created_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now, onupdate=_now)

    incidents: Mapped[list[Incident]] = relationship(back_populates="application")


# ?? Incidents ?????????????????????????????????????????????????????????????????


class Incident(Base):
    __tablename__ = "incidents"
    __table_args__ = (
        UniqueConstraint("fingerprint", name="uq_incident_fingerprint"),
        Index("ix_incidents_app_status_detected", "application_id", "status", "detected_at"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    source_event_id: Mapped[str] = mapped_column(String, nullable=False)
    fingerprint: Mapped[str] = mapped_column(String, nullable=False)
    severity: Mapped[str] = mapped_column(String, default="medium")
    error_type: Mapped[str] = mapped_column(String, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    source_log: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String, default="detected")
    current_stage: Mapped[str] = mapped_column(String, default="detected")
    repository_revision: Mapped[str] = mapped_column(String, default="HEAD")
    repository_id: Mapped[str | None] = mapped_column(String, nullable=True)
    revision_id: Mapped[str | None] = mapped_column(String, nullable=True)
    snapshot_id: Mapped[str | None] = mapped_column(String, nullable=True)
    source_log_artifact_id: Mapped[str | None] = mapped_column(String, nullable=True)
    active_run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    detected_at: Mapped[datetime] = mapped_column(default=_now)
    resolved_at: Mapped[datetime | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now, onupdate=_now)

    application: Mapped[Application] = relationship(back_populates="incidents")
    runs: Mapped[list[IncidentRun]] = relationship(back_populates="incident", cascade="all, delete-orphan")
    events: Mapped[list[IncidentEvent]] = relationship(back_populates="incident", cascade="all, delete-orphan")
    diagnoses: Mapped[list[Diagnosis]] = relationship(back_populates="incident", cascade="all, delete-orphan")
    patch_candidates: Mapped[list[PatchCandidate]] = relationship(
        back_populates="incident", cascade="all, delete-orphan"
    )
    approval_decisions: Mapped[list[ApprovalDecision]] = relationship(
        back_populates="incident", cascade="all, delete-orphan"
    )
    reports: Mapped[list[IncidentReport]] = relationship(back_populates="incident", cascade="all, delete-orphan")


# ?? Incident Runs ?????????????????????????????????????????????????????????????


class IncidentRun(Base):
    __tablename__ = "incident_runs"
    __table_args__ = (
        Index(
            "uq_active_run_per_incident",
            "incident_id",
            unique=True,
            sqlite_where=text("finished_at IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), nullable=False)
    schema_version: Mapped[str] = mapped_column(String, default="1.0")
    state: Mapped[str] = mapped_column(String, default="detected")
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    started_at: Mapped[datetime] = mapped_column(default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    incident: Mapped[Incident] = relationship(back_populates="runs")
    agent_executions: Mapped[list[AgentExecution]] = relationship(back_populates="run", cascade="all, delete-orphan")


# ?? Agent Executions ??????????????????????????????????????????????????????????


class AgentExecution(Base):
    __tablename__ = "agent_executions"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    run_id: Mapped[str] = mapped_column(ForeignKey("incident_runs.id"), nullable=False)
    agent_type: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, default="running")  # idle|running|completed|error|offline
    input_revision: Mapped[str] = mapped_column(String, default="HEAD")
    started_at: Mapped[datetime] = mapped_column(default=_now)
    completed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_artifact_id: Mapped[str | None] = mapped_column(String, nullable=True)
    invocation_id: Mapped[str | None] = mapped_column(String, nullable=True)

    run: Mapped[IncidentRun] = relationship(back_populates="agent_executions")


# ?? Incident Events (append-only audit) ???????????????????????????????????????


class IncidentEvent(Base):
    __tablename__ = "incident_events"
    __table_args__ = (Index("ix_events_incident_occurred", "incident_id", "occurred_at"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), nullable=False)
    run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    actor_type: Mapped[str] = mapped_column(String, default="system")  # agent|human|system
    actor_id: Mapped[str] = mapped_column(String, default="system")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    occurred_at: Mapped[datetime] = mapped_column(default=_now)

    incident: Mapped[Incident] = relationship(back_populates="events")


# ?? Diagnoses ?????????????????????????????????????????????????????????????????


class Diagnosis(Base):
    __tablename__ = "diagnoses"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), nullable=False)
    run_id: Mapped[str] = mapped_column(String, nullable=False)
    hypothesis: Mapped[str] = mapped_column(Text, default="")
    confidence_label: Mapped[str] = mapped_column(String, default="low")
    uncertainty: Mapped[str] = mapped_column(Text, default="")
    suggested_direction: Mapped[str] = mapped_column(Text, default="")
    evidence_json: Mapped[str] = mapped_column(Text, default="[]")
    status: Mapped[str] = mapped_column(String, default="completed")  # completed|manual_review
    application_id: Mapped[str | None] = mapped_column(String, nullable=True)
    repository_id: Mapped[str | None] = mapped_column(String, nullable=True)
    revision_id: Mapped[str | None] = mapped_column(String, nullable=True)
    repository_revision: Mapped[str | None] = mapped_column(String, nullable=True)
    snapshot_id: Mapped[str | None] = mapped_column(String, nullable=True)
    execution_id: Mapped[str | None] = mapped_column(String, nullable=True)
    invocation_id: Mapped[str | None] = mapped_column(String, nullable=True)
    result_sha256: Mapped[str | None] = mapped_column(String, nullable=True)
    outcome: Mapped[str | None] = mapped_column(String, nullable=True)
    provider: Mapped[str | None] = mapped_column(String, nullable=True)
    review_status: Mapped[str] = mapped_column(String, default="pending_review", server_default="pending_review")
    created_at: Mapped[datetime] = mapped_column(default=_now)

    incident: Mapped[Incident] = relationship(back_populates="diagnoses")


# ?? Patch Candidates ??????????????????????????????????????????????????????????


class PatchCandidate(Base):
    __tablename__ = "patch_candidates"
    __table_args__ = (
        Index("ix_candidates_incident_version", "incident_id", "version"),
        Index("uq_candidate_testing_run", "testing_run_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), nullable=False)
    run_id: Mapped[str] = mapped_column(String, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1)
    base_revision: Mapped[str] = mapped_column(String, nullable=False)
    revision_id: Mapped[str | None] = mapped_column(String, nullable=True)
    snapshot_id: Mapped[str | None] = mapped_column(String, nullable=True)
    repository_id: Mapped[str | None] = mapped_column(String, nullable=True)
    repository_trust_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revision_validation_id: Mapped[str | None] = mapped_column(String, nullable=True)
    revision_validation_epoch: Mapped[int | None] = mapped_column(Integer, nullable=True)
    testing_run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    patch_hash: Mapped[str] = mapped_column(String, nullable=False)
    diff_artifact_id: Mapped[str | None] = mapped_column(String, nullable=True)
    diff_content: Mapped[str] = mapped_column(Text, default="")
    changed_files_json: Mapped[str] = mapped_column(Text, default="[]")
    rationale: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(
        String, default="proposed"
    )  # proposed|validated|failed|stale|approved|rejected|applied
    created_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now, onupdate=_now)

    incident: Mapped[Incident] = relationship(back_populates="patch_candidates")
    validation_results: Mapped[list[ValidationResult]] = relationship(
        back_populates="candidate", cascade="all, delete-orphan"
    )
    approval_decisions: Mapped[list[ApprovalDecision]] = relationship(back_populates="candidate")
    application_attempts: Mapped[list[ApplicationAttempt]] = relationship(
        back_populates="candidate", cascade="all, delete-orphan"
    )


# ?? Validation Results ????????????????????????????????????????????????????????


class ValidationResult(Base):
    __tablename__ = "validation_results"
    __table_args__ = (Index("uq_validation_testing_attempt", "testing_run_id", "testing_attempt_number", unique=True),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("patch_candidates.id"), nullable=False)
    testing_run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    workflow_run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    repository_id: Mapped[str | None] = mapped_column(String, nullable=True)
    repository_trust_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revision_id: Mapped[str | None] = mapped_column(String, nullable=True)
    snapshot_id: Mapped[str | None] = mapped_column(String, nullable=True)
    revision_validation_id: Mapped[str | None] = mapped_column(String, nullable=True)
    revision_validation_epoch: Mapped[int | None] = mapped_column(Integer, nullable=True)
    testing_attempt_number: Mapped[int] = mapped_column(Integer, default=1)
    is_final_attempt: Mapped[bool] = mapped_column(Boolean, default=True)
    patch_hash: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, default="not_run")  # passed|failed|error|timeout|not_run
    checks_json: Mapped[str] = mapped_column(Text, default="[]")
    attempts_json: Mapped[str] = mapped_column(Text, default="[]")
    environment_id: Mapped[str] = mapped_column(String, default="")
    evidence_artifact_id: Mapped[str | None] = mapped_column(String, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(default=_now)

    candidate: Mapped[PatchCandidate] = relationship(back_populates="validation_results")


# ?? Approval Decisions ????????????????????????????????????????????????????????


class ApprovalDecision(Base):
    __tablename__ = "approval_decisions"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), nullable=False)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("patch_candidates.id"), nullable=False)
    patch_hash: Mapped[str] = mapped_column(String, nullable=False)
    base_revision: Mapped[str] = mapped_column(String, nullable=False)
    workflow_run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    testing_run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    repository_id: Mapped[str | None] = mapped_column(String, nullable=True)
    repository_trust_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revision_id: Mapped[str | None] = mapped_column(String, nullable=True)
    snapshot_id: Mapped[str | None] = mapped_column(String, nullable=True)
    revision_validation_id: Mapped[str | None] = mapped_column(String, nullable=True)
    revision_validation_epoch: Mapped[int | None] = mapped_column(Integer, nullable=True)
    decision: Mapped[str] = mapped_column(String, nullable=False)  # approve|reject
    actor_id: Mapped[str] = mapped_column(String, nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_at: Mapped[datetime] = mapped_column(default=_now)

    incident: Mapped[Incident] = relationship(back_populates="approval_decisions")
    candidate: Mapped[PatchCandidate] = relationship(back_populates="approval_decisions")


# ?? Application Attempts ??????????????????????????????????????????????????????


class ApplicationAttempt(Base):
    __tablename__ = "application_attempts"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("patch_candidates.id"), nullable=False)
    testing_run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    workflow_run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    repository_id: Mapped[str | None] = mapped_column(String, nullable=True)
    repository_trust_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revision_id: Mapped[str | None] = mapped_column(String, nullable=True)
    snapshot_id: Mapped[str | None] = mapped_column(String, nullable=True)
    revision_validation_id: Mapped[str | None] = mapped_column(String, nullable=True)
    revision_validation_epoch: Mapped[int | None] = mapped_column(Integer, nullable=True)
    snapshot_ref: Mapped[str] = mapped_column(String, default="")
    before_revision: Mapped[str] = mapped_column(String, nullable=False)
    after_revision: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str] = mapped_column(String, default="applying")  # applying|verifying|resolved|unresolved
    applied_at: Mapped[datetime] = mapped_column(default=_now)
    restore_status: Mapped[str] = mapped_column(String, default="not_needed")  # not_needed|restored|manual_action

    candidate: Mapped[PatchCandidate] = relationship(back_populates="application_attempts")
    verification_results: Mapped[list[VerificationResult]] = relationship(
        back_populates="application_attempt", cascade="all, delete-orphan"
    )


# ?? Verification Results ??????????????????????????????????????????????????????


class VerificationResult(Base):
    __tablename__ = "verification_results"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    application_attempt_id: Mapped[str] = mapped_column(ForeignKey("application_attempts.id"), nullable=False)
    candidate_id: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, default="not_run")
    checks_json: Mapped[str] = mapped_column(Text, default="[]")
    monitoring_observation_json: Mapped[str] = mapped_column(Text, default="{}")
    evidence_artifact_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=_now)

    application_attempt: Mapped[ApplicationAttempt] = relationship(back_populates="verification_results")


# ?? Incident Reports ??????????????????????????????????????????????????????????


class IncidentReport(Base):
    __tablename__ = "incident_reports"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1)
    outcome: Mapped[str] = mapped_column(String, nullable=False)
    report_artifact_id: Mapped[str] = mapped_column(String, default="")
    summary_json: Mapped[str] = mapped_column(Text, default="{}")
    generated_at: Mapped[datetime] = mapped_column(default=_now)

    incident: Mapped[Incident] = relationship(back_populates="reports")


# ?? Artifacts ?????????????????????????????????????????????????????????????????


class Artifact(Base):
    __tablename__ = "artifacts"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    storage_key: Mapped[str] = mapped_column(String, nullable=False)
    sha256: Mapped[str] = mapped_column(String, default="")
    content_type: Mapped[str] = mapped_column(String, default="text/plain")
    redacted: Mapped[bool] = mapped_column(Boolean, default=False)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    content: Mapped[str] = mapped_column(Text, default="")
    blob_key: Mapped[str | None] = mapped_column(String, nullable=True)
    is_immutable: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(default=_now)


# ?? Code Index Entries ????????????????????????????????????????????????????????


class CodeIndexEntry(Base):
    __tablename__ = "code_index_entries"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    application_id: Mapped[str] = mapped_column(String, nullable=False)
    repository_revision: Mapped[str] = mapped_column(String, nullable=False)
    file_path: Mapped[str] = mapped_column(String, nullable=False)
    symbol: Mapped[str] = mapped_column(String, default="")
    start_line: Mapped[int] = mapped_column(Integer, default=1)
    end_line: Mapped[int] = mapped_column(Integer, default=1)
    content_hash: Mapped[str] = mapped_column(String, default="")
    index_ref: Mapped[str] = mapped_column(String, default="")
    created_at: Mapped[datetime] = mapped_column(default=_now)


# ?? Settings ??????????????????????????????????????????????????????????????????


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    value_json: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(default=_now, onupdate=_now)


# ?? Idempotency Records ???????????????????????????????????????????????????????


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    endpoint: Mapped[str] = mapped_column(String, nullable=False)
    actor_id: Mapped[str] = mapped_column(String, nullable=False)
    response_status: Mapped[int] = mapped_column(Integer, nullable=False)
    response_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(default=_now)


# ?? Workflow Jobs (durable dispatcher queue) ??????????????????????????????????


class WorkflowJob(Base):
    __tablename__ = "workflow_jobs"
    __table_args__ = (
        Index("ix_workflow_jobs_status_lease", "status", "lease_expires_at"),
        Index(
            "uq_active_job_per_incident",
            "incident_id",
            unique=True,
            sqlite_where=text("status IN ('queued', 'claimed', 'running')"),
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), nullable=False)
    run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    job_type: Mapped[str] = mapped_column(String, default="automated_pipeline")
    status: Mapped[str] = mapped_column(
        String, default="queued"
    )  # queued|claimed|running|completed|failed|cancelled|timed_out
    actor_id: Mapped[str] = mapped_column(String, default="dispatcher")
    worker_id: Mapped[str | None] = mapped_column(String, nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(nullable=True)
    lease_generation: Mapped[int] = mapped_column(Integer, default=0)
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now, onupdate=_now)
    started_at: Mapped[datetime | None] = mapped_column(nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(nullable=True)


# ?? Repositories & Canonical Immutable Revisions ????????????????????????????????


class Repository(Base):
    __tablename__ = "repositories"
    __table_args__ = (
        UniqueConstraint("application_id", "slug", name="uq_repository_app_slug"),
        Index("ix_repositories_app", "application_id"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    slug: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, default="active")  # active|archived
    trust_status: Mapped[str] = mapped_column(String, default="untrusted", server_default="untrusted")
    trust_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now, onupdate=_now)


class RegisteredRevision(Base):
    __tablename__ = "registered_revisions"
    __table_args__ = (
        UniqueConstraint(
            "application_id",
            "repository_id",
            "repository_revision",
            "snapshot_id",
            name="uq_registered_revision_scope",
        ),
        Index("ix_registered_revisions_lookup", "application_id", "repository_id", "id"),
        Index("ix_registered_revisions_app_rev", "application_id", "repository_revision"),
        Index("uq_registered_revision_active_validation", "active_validation_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    repository_id: Mapped[str] = mapped_column(ForeignKey("repositories.id"), nullable=False)
    repository_revision: Mapped[str] = mapped_column(String, nullable=False)
    snapshot_id: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    manifest_artifact_id: Mapped[str] = mapped_column(ForeignKey("artifacts.id"), nullable=False)
    manifest_sha256: Mapped[str] = mapped_column(String, nullable=False)
    manifest_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String, default="active")  # active|revoked
    validation_epoch: Mapped[int | None] = mapped_column(Integer, nullable=True)
    active_validation_id: Mapped[str | None] = mapped_column(String, nullable=True)
    validation_trust_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=_now)


class SourceManifestEntry(Base):
    __tablename__ = "source_manifest_entries"
    __table_args__ = (
        UniqueConstraint("snapshot_id", "path_folded", name="uq_manifest_entry_snapshot_path"),
        UniqueConstraint("snapshot_id", "artifact_id", name="uq_manifest_entry_snapshot_artifact"),
        Index("ix_manifest_entries_snapshot", "snapshot_id"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("registered_revisions.snapshot_id"), nullable=False)
    application_id: Mapped[str] = mapped_column(String, nullable=False)
    repository_id: Mapped[str] = mapped_column(String, nullable=False)
    revision_id: Mapped[str] = mapped_column(ForeignKey("registered_revisions.id"), nullable=False)
    path: Mapped[str] = mapped_column(String, nullable=False)
    path_folded: Mapped[str] = mapped_column(String, nullable=False)
    artifact_id: Mapped[str] = mapped_column(ForeignKey("artifacts.id"), nullable=False)
    sha256: Mapped[str] = mapped_column(String, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(default=_now)


class ScopedArtifactBinding(Base):
    __tablename__ = "scoped_artifact_bindings"
    __table_args__ = (
        UniqueConstraint(
            "artifact_id",
            "incident_id",
            "revision_id",
            "snapshot_id",
            name="uq_scoped_artifact_binding",
        ),
        Index("ix_scoped_artifact_lookup", "application_id", "incident_id", "artifact_id"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    artifact_id: Mapped[str] = mapped_column(ForeignKey("artifacts.id"), nullable=False)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), nullable=False)
    run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    execution_id: Mapped[str | None] = mapped_column(String, nullable=True)
    repository_id: Mapped[str] = mapped_column(ForeignKey("repositories.id"), nullable=False)
    revision_id: Mapped[str] = mapped_column(ForeignKey("registered_revisions.id"), nullable=False)
    snapshot_id: Mapped[str] = mapped_column(String, nullable=False)
    sha256: Mapped[str] = mapped_column(String, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    content_type: Mapped[str] = mapped_column(String, nullable=False)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(default=_now)


# ?? Diagnosis Trusted Invocations, Provenance & Human Review ??????????????????


class DiagnosisInvocation(Base):
    __tablename__ = "diagnosis_invocations"
    __table_args__ = (
        UniqueConstraint("run_id", "attempt_number", name="uq_diagnosis_invocation_run_attempt"),
        Index(
            "uq_current_diagnosis_invocation_per_run",
            "run_id",
            unique=True,
            sqlite_where=text("is_current = 1"),
            postgresql_where=text("is_current"),
        ),
        Index(
            "uq_accepted_diagnosis_invocation_per_run",
            "run_id",
            unique=True,
            sqlite_where=text("status = 'accepted'"),
            postgresql_where=text("status = 'accepted'"),
        ),
        Index("ix_diagnosis_invocations_incident_run", "incident_id", "run_id"),
    )

    invocation_id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    execution_id: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("incident_runs.id"), nullable=False)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), nullable=False)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), nullable=False)
    repository_id: Mapped[str] = mapped_column(ForeignKey("repositories.id"), nullable=False)
    revision_id: Mapped[str] = mapped_column(ForeignKey("registered_revisions.id"), nullable=False)
    repository_revision: Mapped[str] = mapped_column(String, nullable=False)
    snapshot_id: Mapped[str] = mapped_column(String, nullable=False)
    repository_trust_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revision_validation_id: Mapped[str | None] = mapped_column(String, nullable=True)
    revision_validation_epoch: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    worker_kind: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, default="admitted")
    is_current: Mapped[bool] = mapped_column(Boolean, default=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    cancel_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    superseded_by_invocation_id: Mapped[str | None] = mapped_column(String, nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String, nullable=True)
    deadline_at: Mapped[datetime] = mapped_column(nullable=False)
    failure_kind: Mapped[str | None] = mapped_column(String, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    accepted_diagnosis_id: Mapped[str | None] = mapped_column(String, nullable=True)
    accepted_at: Mapped[datetime | None] = mapped_column(nullable=True)
    admitted_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now, onupdate=_now)


class DiagnosisProvenance(Base):
    __tablename__ = "diagnosis_provenances"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    diagnosis_id: Mapped[str] = mapped_column(ForeignKey("diagnoses.id"), nullable=False, unique=True)
    invocation_id: Mapped[str] = mapped_column(
        ForeignKey("diagnosis_invocations.invocation_id"), nullable=False, unique=True
    )
    execution_id: Mapped[str] = mapped_column(String, nullable=False)
    run_id: Mapped[str] = mapped_column(String, nullable=False)
    incident_id: Mapped[str] = mapped_column(String, nullable=False)
    application_id: Mapped[str] = mapped_column(String, nullable=False)
    repository_id: Mapped[str] = mapped_column(String, nullable=False)
    revision_id: Mapped[str] = mapped_column(String, nullable=False)
    repository_revision: Mapped[str] = mapped_column(String, nullable=False)
    snapshot_id: Mapped[str] = mapped_column(String, nullable=False)
    repository_trust_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revision_validation_id: Mapped[str | None] = mapped_column(String, nullable=True)
    revision_validation_epoch: Mapped[int | None] = mapped_column(Integer, nullable=True)
    manifest_artifact_id: Mapped[str] = mapped_column(String, nullable=False)
    manifest_sha256: Mapped[str] = mapped_column(String, nullable=False)
    provider: Mapped[str] = mapped_column(String, default="")
    used_test_fallback: Mapped[bool] = mapped_column(Boolean, default=False)
    query_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    embedding_profile: Mapped[str | None] = mapped_column(String, nullable=True)
    retrieval_status: Mapped[str | None] = mapped_column(String, nullable=True)
    retrieval_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    semantic_used: Mapped[bool] = mapped_column(Boolean, default=False)
    hypotheses_json: Mapped[str] = mapped_column(Text, default="[]")
    facts_json: Mapped[str] = mapped_column(Text, default="[]")
    citations_json: Mapped[str] = mapped_column(Text, default="[]")
    quality_issues_json: Mapped[str] = mapped_column(Text, default="[]")
    verified_evidence_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    result_sha256: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(default=_now)


class DiagnosisReviewDecision(Base):
    __tablename__ = "diagnosis_review_decisions"
    __table_args__ = (
        Index(
            "uq_final_diagnosis_review_per_diagnosis",
            "diagnosis_id",
            unique=True,
            sqlite_where=text("is_final = 1"),
            postgresql_where=text("is_final"),
        ),
        Index("ix_diagnosis_review_incident_run", "incident_id", "run_id"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), nullable=False)
    run_id: Mapped[str] = mapped_column(ForeignKey("incident_runs.id"), nullable=False)
    diagnosis_id: Mapped[str] = mapped_column(ForeignKey("diagnoses.id"), nullable=False)
    repository_revision: Mapped[str] = mapped_column(String, nullable=False)
    diagnosis_sha256: Mapped[str] = mapped_column(String, nullable=False)
    repository_trust_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revision_validation_id: Mapped[str | None] = mapped_column(String, nullable=True)
    revision_validation_epoch: Mapped[int | None] = mapped_column(Integer, nullable=True)
    decision: Mapped[str] = mapped_column(String, nullable=False)  # approve|reject|request_review
    actor_id: Mapped[str] = mapped_column(String, nullable=False)
    actor_role: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_final: Mapped[bool] = mapped_column(Boolean, default=False)
    decided_at: Mapped[datetime] = mapped_column(default=_now)


class RepositoryTrustEvent(Base):
    __tablename__ = "repository_trust_events"
    __table_args__ = (Index("ix_repository_trust_events_repo_generation", "repository_id", "new_generation"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    repository_id: Mapped[str] = mapped_column(ForeignKey("repositories.id"), nullable=False)
    prior_status: Mapped[str] = mapped_column(String, nullable=False)
    new_status: Mapped[str] = mapped_column(String, nullable=False)
    prior_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    new_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    actor_id: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str] = mapped_column(Text, default="")
    occurred_at: Mapped[datetime] = mapped_column(default=_now)


class RevisionValidationEvent(Base):
    __tablename__ = "revision_validation_events"
    __table_args__ = (
        UniqueConstraint("revision_id", "validation_epoch", name="uq_revision_validation_epoch"),
        Index("ix_revision_validation_pair", "revision_id", "snapshot_id", "validation_epoch"),
        Index("uq_revision_validation_identity", "validation_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    revision_id: Mapped[str] = mapped_column(ForeignKey("registered_revisions.id"), nullable=False)
    snapshot_id: Mapped[str] = mapped_column(String, nullable=False)
    validation_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    validation_id: Mapped[str | None] = mapped_column(String, nullable=True)
    repository_trust_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    actor_id: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str] = mapped_column(Text, default="")
    manifest_sha256: Mapped[str] = mapped_column(String, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(default=_now)
