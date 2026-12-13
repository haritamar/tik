"""drop the valuation_cache table nothing uses (#17)

The table was never read, and no release since old#355 names it (its model and every use went
then), so the previous release works without it. It holds no data worth keeping: the downgrade
creates it again, empty.

Written for both dialects. On Postgres the table has no data-version triggers to remove.

Revision ID: e7a2c5d90b34
Revises: c3f8a1d6e920
Create Date: 2026-12-13 23:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

revision: str = "e7a2c5d90b34"
down_revision: str | Sequence[str] | None = "c3f8a1d6e920"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_table("valuation_cache")


def downgrade() -> None:
    op.create_table(
        "valuation_cache",
        sa.Column(
            "scope_kind",
            sa.Enum(
                "account",
                "owner",
                "security",
                name="scope_kind",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("scope_id", sa.Integer(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("value", tik.db.types.Money(), nullable=False),
        sa.Column("net_contributions", tik.db.types.Money(), nullable=False),
        sa.PrimaryKeyConstraint(
            "scope_kind", "scope_id", "date", "currency", name=op.f("pk_valuation_cache")
        ),
    )
