"""add workflow_jobs and active run unique index

Revision ID: e3849a79e6b2
Revises: edb3328a710f
Create Date: 2026-11-28 19:19:18.870353

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e3849a79e6b2"
down_revision: Union[str, Sequence[str], None] = "edb3328a710f"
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
    """Create workflow queue objects while tolerating existing ORM schemas."""
    tables = _table_names()
    if "workflow_jobs" not in tables:
        op.create_table(
            "workflow_jobs",
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("incident_id", sa.String(), nullable=False),
            sa.Column("run_id", sa.String(), nullable=True),
            sa.Column("job_type", sa.String(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("actor_id", sa.String(), nullable=False),
            sa.Column("worker_id", sa.String(), nullable=True),
            sa.Column("lease_expires_at", sa.DateTime(), nullable=True),
            sa.Column("attempt", sa.Integer(), nullable=False),
            sa.Column("max_attempts", sa.Integer(), nullable=False),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("cancel_requested", sa.Boolean(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.Column("started_at", sa.DateTime(), nullable=True),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["incident_id"], ["incidents.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
    if "ix_workflow_jobs_status_lease" not in _index_names("workflow_jobs"):
        op.create_index(
            "ix_workflow_jobs_status_lease",
            "workflow_jobs",
            ["status", "lease_expires_at"],
            unique=False,
        )
    if "uq_active_job_per_incident" not in _index_names("workflow_jobs"):
        op.create_index(
            "uq_active_job_per_incident",
            "workflow_jobs",
            ["incident_id"],
            unique=True,
            sqlite_where=sa.text("status IN ('queued', 'claimed', 'running')"),
        )
    if "incident_runs" in tables and "uq_active_run_per_incident" not in _index_names("incident_runs"):
        op.create_index(
            "uq_active_run_per_incident",
            "incident_runs",
            ["incident_id"],
            unique=True,
            sqlite_where=sa.text("finished_at IS NULL"),
        )


def downgrade() -> None:
    """Drop workflow queue objects."""
    if "uq_active_run_per_incident" in _index_names("incident_runs"):
        op.drop_index(
            "uq_active_run_per_incident",
            table_name="incident_runs",
            sqlite_where=sa.text("finished_at IS NULL"),
        )
    for index_name in ("uq_active_job_per_incident", "ix_workflow_jobs_status_lease"):
        if index_name in _index_names("workflow_jobs"):
            op.drop_index(index_name, table_name="workflow_jobs")
    if "workflow_jobs" in _table_names():
        op.drop_table("workflow_jobs")
