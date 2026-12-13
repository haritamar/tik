"""properties: their account values and tables (#236)

Only widens and adds. `accounts` also takes the kind "property", the group "real_estate" and the
institution "manual" (which `imports` and `action_mappings` take too: one enum), and two tables
hold a property's details and its dated values. No row changes, and in this release nothing writes
any of it (expand, then contract), so the previous release works on the new schema. The next
release writes them and can go back to this one, which reads them.

The foreign keys cascade, so whatever deletes an account deletes its property. Written for both
dialects: batch mode rebuilds a table on SQLite and issues plain ALTERs on Postgres.

Revision ID: c6f1d8b3a290
Revises: e7a2c5d90b34
Create Date: 2026-12-14 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types
from tik.db.migration_util import add_data_version_triggers

revision: str = "c6f1d8b3a290"
down_revision: str | Sequence[str] | None = "e7a2c5d90b34"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen: this migration must not change if the live enums change later.
INSTITUTIONS = "'otsar', 'excellence', 'spark', 'kraken', 'phoenix', 'ibkr', 'clal'"
KINDS = (
    "'bank_securities', 'brokerage', 'gemel', 'gemel_lehashkaa', 'hishtalmut', 'crypto', 'pension'"
)
GROUPS = "'investments', 'retirement'"
# (table, column, the values before, the value added)
WIDENED = (
    ("accounts", "institution", INSTITUTIONS, "manual"),
    ("accounts", "account_kind", KINDS, "property"),
    ("accounts", "portfolio_group", GROUPS, "real_estate"),
    ("imports", "institution", INSTITUTIONS, "manual"),
    ("action_mappings", "institution", INSTITUTIONS, "manual"),
)


def _swap(*, widen: bool) -> None:
    for table in dict.fromkeys(t for t, *_ in WIDENED):
        with op.batch_alter_table(table) as batch_op:
            for name, column, before, added in WIDENED:
                if name == table:
                    values = f"{before}, '{added}'" if widen else before
                    check = op.f(f"ck_{table}_{column}")
                    batch_op.drop_constraint(check, type_="check")
                    batch_op.create_check_constraint(check, f"{column} IN ({values})")


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=32)


def upgrade() -> None:
    _swap(widen=True)
    op.create_table(
        "properties",
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("country", sa.String(length=2), nullable=False),
        sa.Column("city", sa.String(length=200), nullable=True),
        sa.Column("street", sa.String(length=300), nullable=True),
        sa.Column("area_sqm", tik.db.types.Money(), nullable=True),
        sa.Column("occupancy", _enum("occupancy", "rented", "lived_in"), nullable=False),
        sa.Column("has_mortgage", sa.Boolean(), nullable=True),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            name=op.f("fk_properties_account_id_accounts"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("account_id", name=op.f("pk_properties")),
    )
    op.create_table(
        "property_values",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("month_only", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("amount", tik.db.types.Money(), nullable=False),
        sa.Column(
            "kind",
            _enum(
                "property_value_kind",
                "purchase",
                "known_value",
                "appraisal",
                "comparable_sales",
                "tax_assessment",
            ),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["properties.account_id"],
            name=op.f("fk_property_values_account_id_properties"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_property_values")),
        sa.UniqueConstraint(
            "account_id", "date", "kind", name=op.f("uq_property_values_account_id_date_kind")
        ),
    )
    op.create_index(
        "uq_property_values_purchase",
        "property_values",
        ["account_id"],
        unique=True,
        sqlite_where=sa.text("kind = 'purchase'"),
        postgresql_where=sa.text("kind = 'purchase'"),
    )
    add_data_version_triggers("properties")
    add_data_version_triggers("property_values")


def downgrade() -> None:
    # Lossy by necessity: the old constraints can't hold a property's account, so it is deleted
    # with everything of its. Any other account moved to the group follows its kind again.
    op.drop_table("property_values")
    op.drop_table("properties")
    accounts = "SELECT id FROM accounts WHERE account_kind = 'property' OR institution = 'manual'"
    imports = f"SELECT id FROM imports WHERE institution = 'manual' OR account_id IN ({accounts})"
    op.execute(
        f"DELETE FROM staged_transactions WHERE account_id IN ({accounts}) "
        f"OR import_id IN ({imports})"
    )
    for table in ("transactions", "holdings_snapshots", "cash_snapshots"):
        op.execute(
            f"DELETE FROM {table} WHERE account_id IN ({accounts}) OR import_id IN ({imports})"
        )
    for table in ("quiet_periods", "statement_changes", "notifications"):
        op.execute(f"DELETE FROM {table} WHERE account_id IN ({accounts})")
    op.execute(f"DELETE FROM security_claim_sources WHERE import_id IN ({imports})")
    op.execute(f"DELETE FROM imports WHERE id IN ({imports})")
    op.execute(f"DELETE FROM accounts WHERE id IN ({accounts})")
    op.execute("DELETE FROM action_mappings WHERE institution = 'manual'")
    op.execute("UPDATE accounts SET portfolio_group = NULL WHERE portfolio_group = 'real_estate'")
    if op.get_bind().dialect.name == "postgresql":
        # The data-version triggers (old#530) are deferred: fire their pending events now, or
        # Postgres refuses to alter a table with pending trigger events.
        op.execute("SET CONSTRAINTS ALL IMMEDIATE")
    _swap(widen=False)
