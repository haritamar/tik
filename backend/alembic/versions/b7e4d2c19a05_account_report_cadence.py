"""account report cadence (monthly, quarterly or on fetch)

Revision ID: b7e4d2c19a05
Revises: 885a7434ec26
Create Date: 2026-11-15 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import sqlite_only

revision: str = "b7e4d2c19a05"
down_revision: str | Sequence[str] | None = "885a7434ec26"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen: this migration must not change if the live enum changes later.
CADENCES = ("monthly", "quarterly", "on_fetch")


@sqlite_only
def upgrade() -> None:
    # Recreated, so SQLite gets the CHECK constraint too; NULL follows the account's source.
    with op.batch_alter_table("accounts", recreate="always") as batch_op:
        batch_op.add_column(
            sa.Column(
                "report_cadence",
                sa.Enum(
                    *CADENCES,
                    name="report_cadence",
                    native_enum=False,
                    create_constraint=True,
                    length=32,
                ),
                nullable=True,
            )
        )


@sqlite_only
def downgrade() -> None:
    with op.batch_alter_table("accounts", recreate="always") as batch_op:
        batch_op.drop_constraint("report_cadence", type_="check")
        batch_op.drop_column("report_cadence")
