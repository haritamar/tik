"""security splits: stock splits per security, to undo Yahoo's split-adjusted closes

Revision ID: a91c6e4b2d37
Revises: c8f1a3e57d20
Create Date: 2026-11-16 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types
from tik.db.migration_util import sqlite_only

revision: str = "a91c6e4b2d37"
down_revision: str | Sequence[str] | None = "c8f1a3e57d20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


@sqlite_only
def upgrade() -> None:
    op.create_table(
        "security_splits",
        sa.Column("security_id", sa.Integer(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("ratio", tik.db.types.Money(), nullable=False),
        sa.Column(
            "source",
            sa.Enum(
                "yfinance",
                "manual",
                name="split_source",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["security_id"], ["securities.id"]),
        sa.PrimaryKeyConstraint("security_id", "date"),
    )


@sqlite_only
def downgrade() -> None:
    op.drop_table("security_splits")
