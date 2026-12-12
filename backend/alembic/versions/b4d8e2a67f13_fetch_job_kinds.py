"""add the fetch job kinds (Kraken, Interactive Brokers)

Revision ID: b4d8e2a67f13
Revises: a91c6e4b2d37
Create Date: 2026-11-20 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import sqlite_only

revision: str = "b4d8e2a67f13"
down_revision: str | Sequence[str] | None = "a91c6e4b2d37"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen value lists: this migration must not change if the live enum changes later.
OLD_KINDS = ("marketdata_refresh", "rebuild")
NEW_KINDS = (*OLD_KINDS, "fetch_kraken", "fetch_ibkr")


def _enum(values: tuple[str, ...]) -> sa.Enum:
    return sa.Enum(*values, name="job_kind", native_enum=False, create_constraint=True, length=32)


def _swap(before: tuple[str, ...], after: tuple[str, ...]) -> None:
    with op.batch_alter_table("jobs", recreate="always") as batch_op:
        batch_op.alter_column("kind", existing_type=_enum(before), type_=_enum(after))


@sqlite_only
def upgrade() -> None:
    _swap(OLD_KINDS, NEW_KINDS)


@sqlite_only
def downgrade() -> None:
    # Fetch jobs are only a record of what ran (a fetched report is its own import), so they
    # are dropped: the old constraint can't hold them.
    op.execute("DELETE FROM jobs WHERE kind IN ('fetch_kraken', 'fetch_ibkr')")
    _swap(NEW_KINDS, OLD_KINDS)
