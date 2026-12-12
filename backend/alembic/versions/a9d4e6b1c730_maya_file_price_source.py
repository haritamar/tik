"""the maya_file price source (a fund's price history downloaded by hand from Maya)

Revision ID: a9d4e6b1c730
Revises: d6b2f8a41c93
Create Date: 2026-11-15 20:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import sqlite_only

revision: str = "a9d4e6b1c730"
down_revision: str | Sequence[str] | None = "d6b2f8a41c93"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen value lists: this migration must not change if the live enum changes later.
OLD_SOURCES = (
    "yfinance",
    "funder",
    "gsheet",
    "holdings_report",
    "transaction",
    "manual",
    "other_listing",
)
NEW_SOURCES = (*OLD_SOURCES, "maya_file")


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
    # Lossy by necessity: these prices go. The files are kept in the raw store; import them
    # again after upgrading.
    op.execute("DELETE FROM prices WHERE source = 'maya_file'")
    _swap(NEW_SOURCES, OLD_SOURCES)
