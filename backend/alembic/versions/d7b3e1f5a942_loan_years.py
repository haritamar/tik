"""loan_years: a property's mortgage, from the bank's yearly statements (#30)

Only widens and adds. `property_item` also takes `mortgage_payment`, and a table holds what each
year's statement says of each loan. No row changes, and in this release nothing writes any of it
(expand, then contract), so the previous release works on the new schema. The next release imports
statements and can go back to this one, which reads them.

Written for both dialects: batch mode rebuilds a table on SQLite and issues plain ALTERs on
Postgres.

Revision ID: d7b3e1f5a942
Revises: d8b3f6a1c927
Create Date: 2026-12-19 21:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types
from tik.db.migration_util import add_data_version_triggers

revision: str = "d7b3e1f5a942"
down_revision: str | Sequence[str] | None = "d8b3f6a1c927"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("transactions", "staged_transactions")
# Frozen: this migration must not change if the live enums change later.
ITEMS = (
    "'rent', 'management_fee', 'repair', 'insurance', 'property_tax', 'accounting', "
    "'other_cost', 'improvement', 'purchase_costs', 'withdrawal', 'deposit'"
)
AMOUNTS = (
    "principal", "principal_indexation", "interest", "interest_indexation", "other_payments",
    "early_repayment_fees", "late_interest",
    "owed_principal", "owed_indexation", "owed_arrears", "owed_late_interest",
)  # fmt: skip


def _items(values: str) -> None:
    for table in TABLES:
        check = op.f(f"ck_{table}_property_item")
        with op.batch_alter_table(table) as batch_op:
            batch_op.drop_constraint(check, type_="check")
            batch_op.create_check_constraint(check, f"property_item IN ({values})")


def upgrade() -> None:
    _items(f"{ITEMS}, 'mortgage_payment'")
    op.create_table(
        "loan_years",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("import_id", sa.Integer(), nullable=False),
        sa.Column("number", sa.String(length=64), nullable=False),
        sa.Column("year", sa.Integer(), nullable=False),
        *(sa.Column(name, tik.db.types.Money(), nullable=False) for name in AMOUNTS),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["properties.account_id"],
            name=op.f("fk_loan_years_account_id_properties"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["import_id"], ["imports.id"], name=op.f("fk_loan_years_import_id_imports")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_loan_years")),
        sa.UniqueConstraint(
            "account_id", "number", "year", name=op.f("uq_loan_years_account_id_number_year")
        ),
    )
    add_data_version_triggers("loan_years")


def downgrade() -> None:
    # Lossy by necessity: the old constraint can't hold a payment's row.
    op.drop_table("loan_years")
    for table in TABLES:
        op.execute(f"DELETE FROM {table} WHERE property_item = 'mortgage_payment'")
    if op.get_bind().dialect.name == "postgresql":
        # The data-version triggers are deferred: fire their pending events now, or Postgres
        # refuses to alter a table with pending trigger events.
        op.execute("SET CONSTRAINTS ALL IMMEDIATE")
    _items(ITEMS)
