"""transaction transfer outcome (sold, given or elsewhere) and when it was given

Revision ID: c8f1a3e57d20
Revises: b7e4d2c19a05
Create Date: 2026-11-15 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types
from tik.db.migration_util import sqlite_only

revision: str = "c8f1a3e57d20"
down_revision: str | Sequence[str] | None = "b7e4d2c19a05"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen: this migration must not change if the live enum changes later.
OUTCOMES = ("sold", "given", "elsewhere")


@sqlite_only
def upgrade() -> None:
    # Recreated, so SQLite gets the CHECK constraint too; NULL means not answered.
    with op.batch_alter_table("transactions", recreate="always") as batch_op:
        batch_op.add_column(
            sa.Column(
                "transfer_outcome",
                sa.Enum(
                    *OUTCOMES,
                    name="transfer_outcome",
                    native_enum=False,
                    create_constraint=True,
                    length=32,
                ),
                nullable=True,
            )
        )
        batch_op.add_column(
            sa.Column("transfer_outcome_at", tik.db.types.UTCDateTime(), nullable=True)
        )


@sqlite_only
def downgrade() -> None:
    with op.batch_alter_table("transactions", recreate="always") as batch_op:
        batch_op.drop_column("transfer_outcome_at")
        batch_op.drop_constraint("transfer_outcome", type_="check")
        batch_op.drop_column("transfer_outcome")
