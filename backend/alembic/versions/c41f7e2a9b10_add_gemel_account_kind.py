"""add the gemel account kind (a regular provident fund, e.g. an IRA)

Revision ID: c41f7e2a9b10
Revises: 6a0190e24ad3
Create Date: 2026-11-07 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import sqlite_only

revision: str = "c41f7e2a9b10"
down_revision: str | Sequence[str] | None = "6a0190e24ad3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen value lists: this migration must not change if the live enum changes later.
OLD_KINDS = ("bank_securities", "brokerage", "gemel_lehashkaa", "hishtalmut", "crypto")
NEW_KINDS = ("bank_securities", "brokerage", "gemel", "gemel_lehashkaa", "hishtalmut", "crypto")


def _enum(values: tuple[str, ...]) -> sa.Enum:
    return sa.Enum(
        *values, name="account_kind", native_enum=False, create_constraint=True, length=32
    )


def _swap(old: tuple[str, ...], new: tuple[str, ...]) -> None:
    with op.batch_alter_table("accounts", recreate="always") as batch_op:
        batch_op.alter_column("account_kind", existing_type=_enum(old), type_=_enum(new))


@sqlite_only
def upgrade() -> None:
    _swap(OLD_KINDS, NEW_KINDS)


@sqlite_only
def downgrade() -> None:
    # Both kinds are tax-advantaged, so a gemel becomes the nearest old kind.
    op.execute("UPDATE accounts SET account_kind = 'gemel_lehashkaa' WHERE account_kind = 'gemel'")
    _swap(NEW_KINDS, OLD_KINDS)
