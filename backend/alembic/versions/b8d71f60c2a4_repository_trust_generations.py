"""add manager repository trust generations and validation epochs

Revision ID: b8d71f60c2a4
Revises: a7c3e91f4b02
Create Date: 2026-12-17 00:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b8d71f60c2a4"
down_revision: str | Sequence[str] | None = "a7c3e91f4b02"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Legacy repositories intentionally remain untrusted with a NULL generation.
    op.add_column("repositories", sa.Column("trust_status", sa.String(), server_default="untrusted", nullable=False))
    op.add_column("repositories", sa.Column("trust_generation", sa.Integer(), nullable=True))
    op.add_column("registered_revisions", sa.Column("validation_epoch", sa.Integer(), nullable=True))
    op.add_column("registered_revisions", sa.Column("active_validation_id", sa.String(), nullable=True))
    op.add_column("registered_revisions", sa.Column("validation_trust_generation", sa.Integer(), nullable=True))
    op.create_index(
        "uq_registered_revision_active_validation", "registered_revisions", ["active_validation_id"], unique=True
    )

    for table in ("diagnosis_invocations", "diagnosis_provenances", "diagnosis_review_decisions"):
        op.add_column(table, sa.Column("repository_trust_generation", sa.Integer(), nullable=True))
        op.add_column(table, sa.Column("revision_validation_id", sa.String(), nullable=True))
        op.add_column(table, sa.Column("revision_validation_epoch", sa.Integer(), nullable=True))

    for table in ("patch_candidates", "validation_results", "approval_decisions", "application_attempts"):
        op.add_column(table, sa.Column("repository_id", sa.String(), nullable=True))
        op.add_column(table, sa.Column("repository_trust_generation", sa.Integer(), nullable=True))
        op.add_column(table, sa.Column("revision_validation_id", sa.String(), nullable=True))
        op.add_column(table, sa.Column("revision_validation_epoch", sa.Integer(), nullable=True))
        if table != "patch_candidates":
            op.add_column(table, sa.Column("workflow_run_id", sa.String(), nullable=True))
            op.add_column(table, sa.Column("testing_run_id", sa.String(), nullable=True))
        else:
            op.add_column(table, sa.Column("testing_run_id", sa.String(), nullable=True))
        if table in ("validation_results", "approval_decisions", "application_attempts"):
            op.add_column(table, sa.Column("revision_id", sa.String(), nullable=True))
            op.add_column(table, sa.Column("snapshot_id", sa.String(), nullable=True))

    op.create_index("uq_candidate_testing_run", "patch_candidates", ["testing_run_id"], unique=True)
    op.create_table(
        "repository_trust_events",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("repository_id", sa.String(), nullable=False),
        sa.Column("prior_status", sa.String(), nullable=False),
        sa.Column("new_status", sa.String(), nullable=False),
        sa.Column("prior_generation", sa.Integer(), nullable=True),
        sa.Column("new_generation", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(), nullable=False),
        sa.Column("actor_id", sa.String(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["repository_id"], ["repositories.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_repository_trust_events_repo_generation",
        "repository_trust_events",
        ["repository_id", "new_generation"],
    )
    op.create_table(
        "revision_validation_events",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("revision_id", sa.String(), nullable=False),
        sa.Column("snapshot_id", sa.String(), nullable=False),
        sa.Column("validation_epoch", sa.Integer(), nullable=False),
        sa.Column("validation_id", sa.String(), nullable=True),
        sa.Column("repository_trust_generation", sa.Integer(), nullable=True),
        sa.Column("event_type", sa.String(), nullable=False),
        sa.Column("actor_id", sa.String(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("manifest_sha256", sa.String(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["revision_id"], ["registered_revisions.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("revision_id", "validation_epoch", name="uq_revision_validation_epoch"),
    )
    op.create_index(
        "ix_revision_validation_pair",
        "revision_validation_events",
        ["revision_id", "snapshot_id", "validation_epoch"],
    )
    op.create_index(
        "uq_revision_validation_identity", "revision_validation_events", ["validation_id"], unique=True
    )
    op.add_column("validation_results", sa.Column("testing_attempt_number", sa.Integer(), server_default="1", nullable=False))
    op.add_column("validation_results", sa.Column("is_final_attempt", sa.Boolean(), server_default=sa.true(), nullable=False))
    op.add_column("validation_results", sa.Column("attempts_json", sa.Text(), server_default="[]", nullable=False))
    op.create_index(
        "uq_validation_testing_attempt",
        "validation_results",
        ["testing_run_id", "testing_attempt_number"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_validation_testing_attempt", table_name="validation_results")
    op.drop_column("validation_results", "is_final_attempt")
    op.drop_column("validation_results", "attempts_json")
    op.drop_column("validation_results", "testing_attempt_number")
    op.drop_index("uq_revision_validation_identity", table_name="revision_validation_events")
    op.drop_index("ix_revision_validation_pair", table_name="revision_validation_events")
    op.drop_table("revision_validation_events")
    op.drop_index("ix_repository_trust_events_repo_generation", table_name="repository_trust_events")
    op.drop_table("repository_trust_events")
    op.drop_index("uq_candidate_testing_run", table_name="patch_candidates")
    for table in ("application_attempts", "approval_decisions", "validation_results", "patch_candidates"):
        if table != "patch_candidates":
            op.drop_column(table, "testing_run_id")
            op.drop_column(table, "workflow_run_id")
        else:
            op.drop_column(table, "testing_run_id")
        if table in ("validation_results", "approval_decisions", "application_attempts"):
            op.drop_column(table, "snapshot_id")
            op.drop_column(table, "revision_id")
        op.drop_column(table, "revision_validation_epoch")
        op.drop_column(table, "revision_validation_id")
        op.drop_column(table, "repository_trust_generation")
        op.drop_column(table, "repository_id")
    for table in ("diagnosis_review_decisions", "diagnosis_provenances", "diagnosis_invocations"):
        op.drop_column(table, "revision_validation_epoch")
        op.drop_column(table, "revision_validation_id")
        op.drop_column(table, "repository_trust_generation")
    op.drop_index("uq_registered_revision_active_validation", table_name="registered_revisions")
    op.drop_column("registered_revisions", "validation_trust_generation")
    op.drop_column("registered_revisions", "active_validation_id")
    op.drop_column("registered_revisions", "validation_epoch")
    op.drop_column("repositories", "trust_generation")
    op.drop_column("repositories", "trust_status")
