"""add INTERNAL_TRANSFER transaction type

Revision ID: 73af2ff276d2
Revises: 6b21c1482590
Create Date: 2026-10-31 23:33:04.328837

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import sqlite_only

# revision identifiers, used by Alembic.
revision: str = "73af2ff276d2"
down_revision: str | Sequence[str] | None = "6b21c1482590"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# Frozen value lists: this migration must not change if the live enum changes later.
OLD_TYPES = (
    "BUY",
    "SELL",
    "CASH_DEPOSIT",
    "CASH_WITHDRAWAL",
    "SECURITY_TRANSFER_IN",
    "SECURITY_TRANSFER_OUT",
    "DIVIDEND",
    "INTEREST",
    "STAKING_REWARD",
    "FEE_MGMT",
    "FEE_ACCOUNT",
    "FEE_CUSTODY",
    "FEE_OTHER",
    "TAX",
    "TAX_REFUND",
    "CRYPTO_BUY",
    "UNKNOWN",
)
NEW_TYPES = (*OLD_TYPES[:-1], "INTERNAL_TRANSFER", "UNKNOWN")

# (table, column) pairs that store a transaction type.
COLUMNS = (
    ("transactions", "type"),
    ("staged_transactions", "type"),
    ("action_mappings", "normalized_type"),
)


def _enum(values: tuple[str, ...]) -> sa.Enum:
    return sa.Enum(
        *values, name="transaction_type", native_enum=False, create_constraint=True, length=32
    )


def _swap(old: tuple[str, ...], new: tuple[str, ...]) -> None:
    for table, column in COLUMNS:
        with op.batch_alter_table(table, recreate="always") as batch_op:
            batch_op.alter_column(column, existing_type=_enum(old), type_=_enum(new))


@sqlite_only
def upgrade() -> None:
    _swap(OLD_TYPES, NEW_TYPES)


@sqlite_only
def downgrade() -> None:
    # Lossy by necessity: INTERNAL_TRANSFER mappings (seed and user) are deleted and such
    # transactions become UNKNOWN, since the old constraint can't hold them.
    op.execute("DELETE FROM action_mappings WHERE normalized_type = 'INTERNAL_TRANSFER'")
    for table, column in COLUMNS[:2]:
        op.execute(f"UPDATE {table} SET {column} = 'UNKNOWN' WHERE {column} = 'INTERNAL_TRANSFER'")
    _swap(NEW_TYPES, OLD_TYPES)
