"""add_idempotency_records

Revision ID: edb3328a710f
Revises: 2dbc2c39ef2d
Create Date: 2026-11-23 14:11:59.929377

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "edb3328a710f"
down_revision: Union[str, Sequence[str], None] = "2dbc2c39ef2d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_exists(table_name: str) -> bool:
    return table_name in sa.inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    """Create idempotency records if not already present in legacy schemas."""
    if not _table_exists("idempotency_records"):
        op.create_table(
            "idempotency_records",
            sa.Column("key", sa.String(), nullable=False),
            sa.Column("endpoint", sa.String(), nullable=False),
            sa.Column("actor_id", sa.String(), nullable=False),
            sa.Column("response_status", sa.Integer(), nullable=False),
            sa.Column("response_json", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("key"),
        )


def downgrade() -> None:
    """Drop the idempotency table."""
    if _table_exists("idempotency_records"):
        op.drop_table("idempotency_records")
