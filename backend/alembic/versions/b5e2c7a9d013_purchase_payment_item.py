"""purchase_payment: a property's price paid in several payments (#397)

Only widens and adds. `property_item` also takes `purchase_payment` (on transactions, staged
transactions and typed property rows), and a typed row gets `paid_by` (owner or mortgage), NULL on
every row there is. No row changes, and in this release nothing writes either (expand, then
contract), so the previous release works on the new schema: it can't load a row with an item it
doesn't know, so the next release writes them, and can go back to this one, which reads them.

Written for both dialects: batch mode rebuilds a table on SQLite and issues plain ALTERs on
Postgres.

Revision ID: b5e2c7a9d013
Revises: d633263ebca7
Create Date: 2026-12-23 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b5e2c7a9d013"
down_revision: str | Sequence[str] | None = "d633263ebca7"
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
    "'other_cost', 'improvement', 'purchase_costs', 'withdrawal', 'deposit', 'mortgage_payment'"
)


def _items(values: str) -> None:
    for table, column in TABLES.items():
        check = op.f(f"ck_{table}_property_item")
        with op.batch_alter_table(table) as batch_op:
            batch_op.drop_constraint(check, type_="check")
            batch_op.create_check_constraint(check, f"{column} IN ({values})")


def upgrade() -> None:
    _items(f"{ITEMS}, 'purchase_payment'")
    with op.batch_alter_table("property_rows") as batch_op:
        batch_op.add_column(
            sa.Column(
                "paid_by",
                sa.Enum(
                    "owner",
                    "mortgage",
                    name="paid_by",
                    native_enum=False,
                    create_constraint=True,
                    length=32,
                ),
                nullable=True,
            )
        )


def downgrade() -> None:
    # Lossy by necessity: the old constraint can't hold a payment's row.
    for table, column in TABLES.items():
        op.execute(f"DELETE FROM {table} WHERE {column} = 'purchase_payment'")
    if op.get_bind().dialect.name == "postgresql":
        # The data-version triggers are deferred: fire their pending events now, or Postgres
        # refuses to alter a table with pending trigger events.
        op.execute("SET CONSTRAINTS ALL IMMEDIATE")
    with op.batch_alter_table("property_rows") as batch_op:
        batch_op.drop_constraint(op.f("ck_property_rows_paid_by"), type_="check")
        batch_op.drop_column("paid_by")
    _items(ITEMS)
