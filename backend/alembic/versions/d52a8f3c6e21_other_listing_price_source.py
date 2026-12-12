"""the other_listing price source (the same fund listed abroad, converted)

Revision ID: d52a8f3c6e21
Revises: c41f7e2a9b10
Create Date: 2026-11-07 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import sqlite_only

revision: str = "d52a8f3c6e21"
down_revision: str | Sequence[str] | None = "c41f7e2a9b10"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen value lists: this migration must not change if the live enum changes later.
OLD_SOURCES = ("yfinance", "funder", "gsheet", "holdings_report", "transaction", "manual")
NEW_SOURCES = (*OLD_SOURCES, "other_listing")


def _enum(values: tuple[str, ...]) -> sa.Enum:
    return sa.Enum(
        *values, name="price_source", native_enum=False, create_constraint=True, length=32
    )


def _swap(old: tuple[str, ...], new: tuple[str, ...]) -> None:
    with op.batch_alter_table("prices", recreate="always") as batch_op:
        batch_op.alter_column("source", existing_type=_enum(old), type_=_enum(new))


@sqlite_only
def upgrade() -> None:
    _swap(OLD_SOURCES, NEW_SOURCES)


@sqlite_only
def downgrade() -> None:
    # Lossy by necessity: these prices go; the next refresh fetches them again after upgrading.
    op.execute("DELETE FROM prices WHERE source = 'other_listing'")
    _swap(NEW_SOURCES, OLD_SOURCES)
