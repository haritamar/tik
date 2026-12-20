"""risk_free_rates: what money earned without risk each month (#335)

Only adds a table, which the refresh job fills. The previous release works on the new schema.

Revision ID: a6d2f8b41c97
Revises: e2a6c8d4f015
Create Date: 2026-12-19 23:45:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types
from tik.db.migration_util import add_data_version_triggers

revision: str = "a6d2f8b41c97"
down_revision: str | Sequence[str] | None = "e2a6c8d4f015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "risk_free_rates",
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("month", sa.String(length=7), nullable=False),
        sa.Column("rate", tik.db.types.Money(), nullable=False),
        sa.PrimaryKeyConstraint("currency", "month", name=op.f("pk_risk_free_rates")),
    )
    add_data_version_triggers("risk_free_rates")


def downgrade() -> None:
    op.drop_table("risk_free_rates")
