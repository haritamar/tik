"""pension track link

Revision ID: ae04eae1c6a8
Revises: b4d9e2a67c15
Create Date: 2026-11-28 01:54:34.899923

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types
from tik.db.migration_util import sqlite_only

# revision identifiers, used by Alembic.
revision: str = "ae04eae1c6a8"
down_revision: str | Sequence[str] | None = "b4d9e2a67c15"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


@sqlite_only
def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("accounts", schema=None) as batch_op:
        batch_op.add_column(sa.Column("pension_track_id", sa.Integer(), nullable=True))
        batch_op.add_column(
            sa.Column("pension_track_answered_at", tik.db.types.UTCDateTime(), nullable=True)
        )
        batch_op.add_column(sa.Column("pension_track_basis", sa.Text(), nullable=True))
        batch_op.create_foreign_key(
            batch_op.f("fk_accounts_pension_track_id_pension_tracks"),
            "pension_tracks",
            ["pension_track_id"],
            ["track_id"],
        )


@sqlite_only
def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("accounts", schema=None) as batch_op:
        batch_op.drop_constraint(
            batch_op.f("fk_accounts_pension_track_id_pension_tracks"), type_="foreignkey"
        )
        batch_op.drop_column("pension_track_basis")
        batch_op.drop_column("pension_track_answered_at")
        batch_op.drop_column("pension_track_id")
