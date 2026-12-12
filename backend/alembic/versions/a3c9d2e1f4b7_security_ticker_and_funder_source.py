"""security ticker (Yahoo or Funder) and the funder price source

Revision ID: a3c9d2e1f4b7
Revises: 5edef31326b0
Create Date: 2026-11-01 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import sqlite_only

revision: str = "a3c9d2e1f4b7"
down_revision: str | Sequence[str] | None = "5edef31326b0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_SOURCES = ("yfinance", "gsheet", "holdings_report", "transaction", "manual")
NEW_SOURCES = ("yfinance", "funder", "gsheet", "holdings_report", "transaction", "manual")


def _enum(values: tuple[str, ...]) -> sa.Enum:
    return sa.Enum(
        *values, name="price_source", native_enum=False, create_constraint=True, length=32
    )


@sqlite_only
def upgrade() -> None:
    with op.batch_alter_table("securities", schema=None) as batch_op:
        batch_op.alter_column("yahoo_ticker", new_column_name="ticker",
                              existing_type=sa.String(length=64))  # fmt: skip
    with op.batch_alter_table("prices", recreate="always") as batch_op:
        batch_op.alter_column("source", existing_type=_enum(OLD_SOURCES), type_=_enum(NEW_SOURCES))


@sqlite_only
def downgrade() -> None:
    # Lossy by necessity: Funder prices go, since the old constraint can't hold them, and so
    # does the FUNDER marker, which isn't a Yahoo ticker.
    op.execute("DELETE FROM prices WHERE source = 'funder'")
    op.execute("UPDATE securities SET ticker = NULL WHERE ticker = 'FUNDER'")
    with op.batch_alter_table("prices", recreate="always") as batch_op:
        batch_op.alter_column("source", existing_type=_enum(NEW_SOURCES), type_=_enum(OLD_SOURCES))
    with op.batch_alter_table("securities", schema=None) as batch_op:
        batch_op.alter_column("ticker", new_column_name="yahoo_ticker",
                              existing_type=sa.String(length=64))  # fmt: skip
