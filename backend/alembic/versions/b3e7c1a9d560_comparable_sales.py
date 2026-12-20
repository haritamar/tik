"""comparable sales: a property's page on nadlan.gov.il, and what an estimate was made of (#31)

Nullable columns only. The previous release never names them: after a rollback the estimates it
finds are plain values with the usual range, and it can't show their sales. An
amount it changes keeps the old range and sales; a range that no longer holds the amount isn't used.

Revision ID: b3e7c1a9d560
Revises: a6d2f8b41c97
Create Date: 2026-12-20 08:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

revision: str = "b3e7c1a9d560"
down_revision: str | Sequence[str] | None = "a6d2f8b41c97"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("properties", sa.Column("nadlan_page", sa.String(length=32), nullable=True))
    op.add_column("property_values", sa.Column("low", tik.db.types.Money(), nullable=True))
    op.add_column("property_values", sa.Column("high", tik.db.types.Money(), nullable=True))
    op.add_column("property_values", sa.Column("sales", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("property_values", "sales")
    op.drop_column("property_values", "high")
    op.drop_column("property_values", "low")
    op.drop_column("properties", "nadlan_page")
