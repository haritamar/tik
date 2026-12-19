"""what a property's row is, and whether it went straight to the owner (#28)

Two columns on `transactions` and `staged_transactions`: `property_item`, NULL for every row but a
property's, and `outside_cash`, false for every row there is today. The previous release never names
them, so it reads and writes both tables as before. After a rollback it counts a property's rent and
running costs in no figure and every money put in as a renovation, until the next release is back;
nothing fails.

Written for both dialects: plain ADD COLUMN, with the CHECK in it, the only way SQLite adds one
without rebuilding the table. Dropping the column drops it too.

Revision ID: c4d9a7e2b618
Revises: b5e2c8f41a73
Create Date: 2026-12-19 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4d9a7e2b618"
down_revision: str | Sequence[str] | None = "b5e2c8f41a73"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("transactions", "staged_transactions")


def upgrade() -> None:
    for table in TABLES:
        op.execute(
            f"ALTER TABLE {table} ADD COLUMN property_item VARCHAR(32) "
            f"CONSTRAINT ck_{table}_property_item "
            "CHECK (property_item IN ('rent', 'management_fee', 'repair', 'insurance', "
            "'property_tax', 'accounting', 'other_cost', 'improvement', 'purchase_costs', "
            "'withdrawal', 'deposit'))"
        )
        op.add_column(
            table,
            sa.Column("outside_cash", sa.Boolean(), server_default=sa.false(), nullable=False),
        )


def downgrade() -> None:
    for table in TABLES:
        op.drop_column(table, "outside_cash")
        # Its check with it: once a later migration has widened it, SQLite holds it on the table,
        # and can't drop a column that one names.
        with op.batch_alter_table(table) as batch_op:
            batch_op.drop_constraint(op.f(f"ck_{table}_property_item"), type_="check")
            batch_op.drop_column("property_item")
