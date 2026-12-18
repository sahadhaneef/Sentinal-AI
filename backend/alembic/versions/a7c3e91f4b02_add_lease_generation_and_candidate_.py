"""add lease_generation and patch_candidate revision bindings

Revision ID: a7c3e91f4b02
Revises: 69f64c252b64
Create Date: 2026-12-11 20:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7c3e91f4b02"
down_revision: str | Sequence[str] | None = "69f64c252b64"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "patch_candidates",
        sa.Column("revision_id", sa.String(), nullable=True),
    )
    op.add_column(
        "patch_candidates",
        sa.Column("snapshot_id", sa.String(), nullable=True),
    )
    op.add_column(
        "workflow_jobs",
        sa.Column("lease_generation", sa.Integer(), server_default="0", nullable=False),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("workflow_jobs", "lease_generation")
    op.drop_column("patch_candidates", "snapshot_id")
    op.drop_column("patch_candidates", "revision_id")
