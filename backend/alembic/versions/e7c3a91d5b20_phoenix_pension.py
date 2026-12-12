"""add the Phoenix institution, the pension account kind and the FUND_RETURN and INSURANCE types

Revision ID: e7c3a91d5b20
Revises: a2b98923d226
Create Date: 2026-11-08 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import sqlite_only

revision: str = "e7c3a91d5b20"
down_revision: str | Sequence[str] | None = "a2b98923d226"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen value lists: this migration must not change if the live enums change later.
OLD_INSTITUTIONS = ("otsar", "excellence", "spark", "kraken")
NEW_INSTITUTIONS = (*OLD_INSTITUTIONS, "phoenix")
OLD_KINDS = ("bank_securities", "brokerage", "gemel", "gemel_lehashkaa", "hishtalmut", "crypto")
NEW_KINDS = (*OLD_KINDS, "pension")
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
    "INTERNAL_TRANSFER",
    "FX_CONVERSION",
    "UNKNOWN",
)
NEW_TYPES = (*OLD_TYPES[:-1], "FUND_RETURN", "INSURANCE", "UNKNOWN")

# (table, column, enum name, old values, new values)
COLUMNS = (
    ("accounts", "institution", "institution", OLD_INSTITUTIONS, NEW_INSTITUTIONS),
    ("accounts", "account_kind", "account_kind", OLD_KINDS, NEW_KINDS),
    ("imports", "institution", "institution", OLD_INSTITUTIONS, NEW_INSTITUTIONS),
    ("action_mappings", "institution", "institution", OLD_INSTITUTIONS, NEW_INSTITUTIONS),
    ("transactions", "type", "transaction_type", OLD_TYPES, NEW_TYPES),
    ("staged_transactions", "type", "transaction_type", OLD_TYPES, NEW_TYPES),
    ("action_mappings", "normalized_type", "transaction_type", OLD_TYPES, NEW_TYPES),
)


def _enum(name: str, values: tuple[str, ...]) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=32)


def _swap(upgrade: bool) -> None:
    tables: dict[str, list[tuple[str, str, tuple[str, ...], tuple[str, ...]]]] = {}
    for table, column, name, old, new in COLUMNS:
        before, after = (old, new) if upgrade else (new, old)
        tables.setdefault(table, []).append((column, name, before, after))
    for table, columns in tables.items():
        with op.batch_alter_table(table, recreate="always") as batch_op:
            for column, name, before, after in columns:
                batch_op.alter_column(
                    column, existing_type=_enum(name, before), type_=_enum(name, after)
                )


@sqlite_only
def upgrade() -> None:
    _swap(upgrade=True)


@sqlite_only
def downgrade() -> None:
    # Lossy by necessity: Phoenix's data is deleted (its accounts, their rows and imports, and
    # the Phoenix mappings), and the new types become UNKNOWN, since the old constraints can't
    # hold them.
    accounts = "SELECT id FROM accounts WHERE institution = 'phoenix' OR account_kind = 'pension'"
    for table in ("transactions", "holdings_snapshots", "cash_snapshots", "quiet_periods"):
        op.execute(f"DELETE FROM {table} WHERE account_id IN ({accounts})")
    imports = f"SELECT id FROM imports WHERE institution = 'phoenix' OR account_id IN ({accounts})"
    op.execute(f"DELETE FROM staged_transactions WHERE import_id IN ({imports})")
    op.execute(f"DELETE FROM imports WHERE id IN ({imports})")
    op.execute(f"DELETE FROM accounts WHERE id IN ({accounts})")
    op.execute("DELETE FROM action_mappings WHERE institution = 'phoenix'")
    op.execute("DELETE FROM action_mappings WHERE normalized_type IN ('FUND_RETURN', 'INSURANCE')")
    for table in ("transactions", "staged_transactions"):
        op.execute(
            f"UPDATE {table} SET type = 'UNKNOWN' WHERE type IN ('FUND_RETURN', 'INSURANCE')"
        )
    _swap(upgrade=False)
