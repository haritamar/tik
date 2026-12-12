"""user session version: "sign out on all devices" (old#354)

A new column with a server default, 0, which is also what a session cookie without a version counts
as, so nobody is signed out by the upgrade and the previous release can still add users. A plain ADD
COLUMN on SQLite and Postgres.

Revision ID: 8ee4f71d16b7
Revises: d63fbaa77048
Create Date: 2026-12-08 07:38:34.918650

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "8ee4f71d16b7"
down_revision: str | Sequence[str] | None = "d63fbaa77048"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("session_version", sa.Integer(), server_default="0", nullable=False)
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.drop_column("session_version")
