"""add the Interactive Brokers institution

Revision ID: f3a8c5d71e92
Revises: e7c3a91d5b20
Create Date: 2026-11-09 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import sqlite_only

revision: str = "f3a8c5d71e92"
down_revision: str | Sequence[str] | None = "e7c3a91d5b20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen value lists: this migration must not change if the live enum changes later.
OLD_INSTITUTIONS = ("otsar", "excellence", "spark", "kraken", "phoenix")
NEW_INSTITUTIONS = (*OLD_INSTITUTIONS, "ibkr")
TABLES = ("accounts", "imports", "action_mappings")


def _enum(values: tuple[str, ...]) -> sa.Enum:
    return sa.Enum(
        *values, name="institution", native_enum=False, create_constraint=True, length=32
    )


def _swap(before: tuple[str, ...], after: tuple[str, ...]) -> None:
    for table in TABLES:
        with op.batch_alter_table(table, recreate="always") as batch_op:
            batch_op.alter_column("institution", existing_type=_enum(before), type_=_enum(after))


@sqlite_only
def upgrade() -> None:
    _swap(OLD_INSTITUTIONS, NEW_INSTITUTIONS)


@sqlite_only
def downgrade() -> None:
    # Lossy by necessity: Interactive Brokers' data is deleted (its accounts, their rows and
    # imports, and its mappings), since the old constraint can't hold it.
    accounts = "SELECT id FROM accounts WHERE institution = 'ibkr'"
    for table in ("transactions", "holdings_snapshots", "cash_snapshots", "quiet_periods"):
        op.execute(f"DELETE FROM {table} WHERE account_id IN ({accounts})")
    imports = f"SELECT id FROM imports WHERE institution = 'ibkr' OR account_id IN ({accounts})"
    op.execute(f"DELETE FROM staged_transactions WHERE import_id IN ({imports})")
    op.execute(f"DELETE FROM imports WHERE id IN ({imports})")
    op.execute(f"DELETE FROM accounts WHERE id IN ({accounts})")
    op.execute("DELETE FROM action_mappings WHERE institution = 'ibkr'")
    _swap(NEW_INSTITUTIONS, OLD_INSTITUTIONS)
