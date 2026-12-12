"""add the Clal institution (pension funds)

Revision ID: b4d9e2a67c15
Revises: cd5cb6c5ab6e
Create Date: 2026-11-27 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import sqlite_only

revision: str = "b4d9e2a67c15"
down_revision: str | Sequence[str] | None = "cd5cb6c5ab6e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen value lists: this migration must not change if the live enum changes later.
OLD_INSTITUTIONS = ("otsar", "excellence", "spark", "kraken", "phoenix", "ibkr")
NEW_INSTITUTIONS = (*OLD_INSTITUTIONS, "clal")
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
    # Lossy by necessity: Clal's data is deleted (its accounts, their rows and imports, and its
    # mappings), since the old constraint can't hold it.
    accounts = "SELECT id FROM accounts WHERE institution = 'clal'"
    for table in ("transactions", "holdings_snapshots", "cash_snapshots", "quiet_periods"):
        op.execute(f"DELETE FROM {table} WHERE account_id IN ({accounts})")
    imports = f"SELECT id FROM imports WHERE institution = 'clal' OR account_id IN ({accounts})"
    op.execute(f"DELETE FROM staged_transactions WHERE import_id IN ({imports})")
    op.execute(f"DELETE FROM imports WHERE id IN ({imports})")
    op.execute(f"DELETE FROM accounts WHERE id IN ({accounts})")
    op.execute("DELETE FROM action_mappings WHERE institution = 'clal'")
    _swap(NEW_INSTITUTIONS, OLD_INSTITUTIONS)
