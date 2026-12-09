"""initial_schema

Revision ID: 2dbc2c39ef2d
Revises:
Create Date: 2026-11-23 14:09:43.685141

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "2dbc2c39ef2d"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_names() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _index_names(table_name: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if table_name not in inspector.get_table_names():
        return set()
    return {index["name"] for index in inspector.get_indexes(table_name)}


def upgrade() -> None:
    """Create the original Manager schema without replacing existing tables."""
    tables = _table_names()

    if "applications" not in tables:
        op.create_table(
            "applications",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("description", sa.Text(), nullable=False),
            sa.Column("workspace_key", sa.String(), nullable=False),
            sa.Column("repository_revision", sa.String(), nullable=False),
            sa.Column("monitoring_enabled", sa.Boolean(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("supported_errors", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )

    if "artifacts" not in tables:
        op.create_table(
            "artifacts",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("kind", sa.String(), nullable=False),
            sa.Column("storage_key", sa.String(), nullable=False),
            sa.Column("sha256", sa.String(), nullable=False),
            sa.Column("content_type", sa.String(), nullable=False),
            sa.Column("redacted", sa.Boolean(), nullable=False),
            sa.Column("size_bytes", sa.Integer(), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )

    if "code_index_entries" not in tables:
        op.create_table(
            "code_index_entries",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("application_id", sa.String(), nullable=False),
            sa.Column("repository_revision", sa.String(), nullable=False),
            sa.Column("file_path", sa.String(), nullable=False),
            sa.Column("symbol", sa.String(), nullable=False),
            sa.Column("start_line", sa.Integer(), nullable=False),
            sa.Column("end_line", sa.Integer(), nullable=False),
            sa.Column("content_hash", sa.String(), nullable=False),
            sa.Column("index_ref", sa.String(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )

    if "settings" not in tables:
        op.create_table(
            "settings",
            sa.Column("key", sa.String(), nullable=False),
            sa.Column("value_json", sa.Text(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("key"),
        )

    if "incidents" not in tables:
        op.create_table(
            "incidents",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("application_id", sa.String(), nullable=False),
            sa.Column("source_event_id", sa.String(), nullable=False),
            sa.Column("fingerprint", sa.String(), nullable=False),
            sa.Column("severity", sa.String(), nullable=False),
            sa.Column("error_type", sa.String(), nullable=False),
            sa.Column("message", sa.Text(), nullable=False),
            sa.Column("source_log", sa.Text(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("current_stage", sa.String(), nullable=False),
            sa.Column("repository_revision", sa.String(), nullable=False),
            sa.Column("active_run_id", sa.String(), nullable=True),
            sa.Column("detected_at", sa.DateTime(), nullable=False),
            sa.Column("resolved_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["application_id"], ["applications.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("fingerprint", name="uq_incident_fingerprint"),
        )
    if "ix_incidents_app_status_detected" not in _index_names("incidents"):
        op.create_index(
            "ix_incidents_app_status_detected",
            "incidents",
            ["application_id", "status", "detected_at"],
            unique=False,
        )

    if "diagnoses" not in tables:
        op.create_table(
            "diagnoses",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("incident_id", sa.String(), nullable=False),
            sa.Column("run_id", sa.String(), nullable=False),
            sa.Column("hypothesis", sa.Text(), nullable=False),
            sa.Column("confidence_label", sa.String(), nullable=False),
            sa.Column("uncertainty", sa.Text(), nullable=False),
            sa.Column("suggested_direction", sa.Text(), nullable=False),
            sa.Column("evidence_json", sa.Text(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["incident_id"], ["incidents.id"]),
            sa.PrimaryKeyConstraint("id"),
        )

    if "incident_events" not in tables:
        op.create_table(
            "incident_events",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("incident_id", sa.String(), nullable=False),
            sa.Column("run_id", sa.String(), nullable=True),
            sa.Column("event_type", sa.String(), nullable=False),
            sa.Column("actor_type", sa.String(), nullable=False),
            sa.Column("actor_id", sa.String(), nullable=False),
            sa.Column("payload_json", sa.Text(), nullable=False),
            sa.Column("occurred_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["incident_id"], ["incidents.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
    if "ix_events_incident_occurred" not in _index_names("incident_events"):
        op.create_index(
            "ix_events_incident_occurred",
            "incident_events",
            ["incident_id", "occurred_at"],
            unique=False,
        )

    if "incident_reports" not in tables:
        op.create_table(
            "incident_reports",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("incident_id", sa.String(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("outcome", sa.String(), nullable=False),
            sa.Column("report_artifact_id", sa.String(), nullable=False),
            sa.Column("summary_json", sa.Text(), nullable=False),
            sa.Column("generated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["incident_id"], ["incidents.id"]),
            sa.PrimaryKeyConstraint("id"),
        )

    if "incident_runs" not in tables:
        op.create_table(
            "incident_runs",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("incident_id", sa.String(), nullable=False),
            sa.Column("schema_version", sa.String(), nullable=False),
            sa.Column("state", sa.String(), nullable=False),
            sa.Column("attempt", sa.Integer(), nullable=False),
            sa.Column("started_at", sa.DateTime(), nullable=False),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.ForeignKeyConstraint(["incident_id"], ["incidents.id"]),
            sa.PrimaryKeyConstraint("id"),
        )

    if "patch_candidates" not in tables:
        op.create_table(
            "patch_candidates",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("incident_id", sa.String(), nullable=False),
            sa.Column("run_id", sa.String(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("base_revision", sa.String(), nullable=False),
            sa.Column("patch_hash", sa.String(), nullable=False),
            sa.Column("diff_artifact_id", sa.String(), nullable=True),
            sa.Column("diff_content", sa.Text(), nullable=False),
            sa.Column("changed_files_json", sa.Text(), nullable=False),
            sa.Column("rationale", sa.Text(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["incident_id"], ["incidents.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
    if "ix_candidates_incident_version" not in _index_names("patch_candidates"):
        op.create_index(
            "ix_candidates_incident_version",
            "patch_candidates",
            ["incident_id", "version"],
            unique=False,
        )

    if "agent_executions" not in tables:
        op.create_table(
            "agent_executions",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("run_id", sa.String(), nullable=False),
            sa.Column("agent_type", sa.String(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("input_revision", sa.String(), nullable=False),
            sa.Column("started_at", sa.DateTime(), nullable=False),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
            sa.Column("duration_ms", sa.Integer(), nullable=True),
            sa.Column("error_json", sa.Text(), nullable=True),
            sa.Column("output_artifact_id", sa.String(), nullable=True),
            sa.ForeignKeyConstraint(["run_id"], ["incident_runs.id"]),
            sa.PrimaryKeyConstraint("id"),
        )

    if "application_attempts" not in tables:
        op.create_table(
            "application_attempts",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("candidate_id", sa.String(), nullable=False),
            sa.Column("snapshot_ref", sa.String(), nullable=False),
            sa.Column("before_revision", sa.String(), nullable=False),
            sa.Column("after_revision", sa.String(), nullable=True),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("applied_at", sa.DateTime(), nullable=False),
            sa.Column("restore_status", sa.String(), nullable=False),
            sa.ForeignKeyConstraint(["candidate_id"], ["patch_candidates.id"]),
            sa.PrimaryKeyConstraint("id"),
        )

    if "approval_decisions" not in tables:
        op.create_table(
            "approval_decisions",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("incident_id", sa.String(), nullable=False),
            sa.Column("candidate_id", sa.String(), nullable=False),
            sa.Column("patch_hash", sa.String(), nullable=False),
            sa.Column("base_revision", sa.String(), nullable=False),
            sa.Column("decision", sa.String(), nullable=False),
            sa.Column("actor_id", sa.String(), nullable=False),
            sa.Column("comment", sa.Text(), nullable=True),
            sa.Column("decided_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["candidate_id"], ["patch_candidates.id"]),
            sa.ForeignKeyConstraint(["incident_id"], ["incidents.id"]),
            sa.PrimaryKeyConstraint("id"),
        )

    if "validation_results" not in tables:
        op.create_table(
            "validation_results",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("candidate_id", sa.String(), nullable=False),
            sa.Column("patch_hash", sa.String(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("checks_json", sa.Text(), nullable=False),
            sa.Column("environment_id", sa.String(), nullable=False),
            sa.Column("evidence_artifact_id", sa.String(), nullable=True),
            sa.Column("duration_ms", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["candidate_id"], ["patch_candidates.id"]),
            sa.PrimaryKeyConstraint("id"),
        )

    if "verification_results" not in tables:
        op.create_table(
            "verification_results",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("application_attempt_id", sa.String(), nullable=False),
            sa.Column("candidate_id", sa.String(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("checks_json", sa.Text(), nullable=False),
            sa.Column("monitoring_observation_json", sa.Text(), nullable=False),
            sa.Column("evidence_artifact_id", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["application_attempt_id"], ["application_attempts.id"]),
            sa.PrimaryKeyConstraint("id"),
        )


def downgrade() -> None:
    """Keep adopted legacy tables intact; ownership cannot be inferred safely."""
