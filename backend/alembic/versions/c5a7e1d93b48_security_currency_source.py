"""where a security's currency came from (a report, the owner's pick, or assumed)

Revision ID: c5a7e1d93b48
Revises: b4d8e2a67f13
Create Date: 2026-11-20 15:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import sqlite_only

revision: str = "c5a7e1d93b48"
down_revision: str | Sequence[str] | None = "b4d8e2a67f13"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen: this migration must not change if the live enum changes later.
SOURCES = ("report", "manual")


@sqlite_only
def upgrade() -> None:
    # Recreated, so SQLite gets the CHECK constraint too; NULL while the currency is unknown.
    with op.batch_alter_table("securities", recreate="always") as batch_op:
        batch_op.add_column(
            sa.Column(
                "currency_source",
                sa.Enum(
                    *SOURCES,
                    name="currency_source",
                    native_enum=False,
                    create_constraint=True,
                    length=32,
                ),
                nullable=True,
            )
        )
    # Existing currencies stay NULL ("assumed"): some were first stored from a manual-history
    # row's cash currency, so none is known to be stated by a report. The next report that does
    # state it confirms or replaces it quietly.


@sqlite_only
def downgrade() -> None:
    with op.batch_alter_table("securities", recreate="always") as batch_op:
        batch_op.drop_constraint("currency_source", type_="check")
        batch_op.drop_column("currency_source")
