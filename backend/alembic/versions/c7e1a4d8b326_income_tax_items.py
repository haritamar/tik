"""income_tax and income_tax_refund: the income tax on a property's rent (#465)

Only widens: `property_item` also takes the two (on transactions, staged transactions and typed
property rows). No row changes, and in this release nothing writes either (expand, then contract),
so the previous release works on the new schema: it can't load a row with an item it doesn't know,
so the next release writes them, and can go back to this one, which reads them.

Written for both dialects: batch mode rebuilds a table on SQLite and issues plain ALTERs on
Postgres.

Revision ID: c7e1a4d8b326
Revises: d4a8e6c2f917
Create Date: 2026-12-26 12:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "c7e1a4d8b326"
down_revision: str | Sequence[str] | None = "d4a8e6c2f917"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Each table and its column of the item.
TABLES = {
    "transactions": "property_item",
    "staged_transactions": "property_item",
    "property_rows": "item",
}
# Frozen: this migration must not change if the live enums change later.
ITEMS = (
    "'rent', 'management_fee', 'repair', 'insurance', 'property_tax', 'accounting', "
    "'other_cost', 'improvement', 'purchase_costs', 'withdrawal', 'deposit', 'mortgage_payment', "
    "'purchase_payment'"
)
NEW = "'income_tax', 'income_tax_refund'"


def _items(values: str) -> None:
    for table, column in TABLES.items():
        check = op.f(f"ck_{table}_property_item")
        with op.batch_alter_table(table) as batch_op:
            batch_op.drop_constraint(check, type_="check")
            batch_op.create_check_constraint(check, f"{column} IN ({values})")


def upgrade() -> None:
    _items(f"{ITEMS}, {NEW}")


def downgrade() -> None:
    # Lossy by necessity: the old constraint can't hold such a row.
    for table, column in TABLES.items():
        op.execute(f"DELETE FROM {table} WHERE {column} IN ({NEW})")
    if op.get_bind().dialect.name == "postgresql":
        # The data-version triggers are deferred: fire their pending events now, or Postgres
        # refuses to alter a table with pending trigger events.
        op.execute("SET CONSTRAINTS ALL IMMEDIATE")
    _items(ITEMS)
