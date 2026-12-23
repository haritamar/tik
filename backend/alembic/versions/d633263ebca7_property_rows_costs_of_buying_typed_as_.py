"""property rows: costs of buying typed as dated rows (#396)

A new table only (expand): `properties.purchase_costs` stays, dropped in a later release. No row
changes here: `tik migrate`, which runs this, then moves each property's old sum into one undated
row and clears it (`tik.reconcile.typed_rows.adopt_old_costs`), and derives the rows' transactions.
The previous release (after a rollback) doesn't know the table, and counts those transactions as
rows of a file that state the costs of buying: the same figures, as the column is then empty. It
lists their import (which has no raw file) on Data, and its rebuild refuses while one is there, as
for a missing raw file: nothing is lost. Its import of a property's manual file whose period covers
a typed cost's day takes that cost's transaction as one the file replaces: the cost then counts in
nothing there until the next `tik migrate` derives it again (the typed row itself is kept).

Revision ID: d633263ebca7
Revises: 7380d8d2352e
Create Date: 2026-12-23 08:39:42.305436

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types
from tik.db.migration_util import add_data_version_triggers

# revision identifiers, used by Alembic.
revision: str = "d633263ebca7"
down_revision: str | Sequence[str] | None = "7380d8d2352e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "property_rows",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column(
            "item",
            sa.Enum(
                "rent",
                "management_fee",
                "repair",
                "insurance",
                "property_tax",
                "accounting",
                "other_cost",
                "improvement",
                "purchase_costs",
                "withdrawal",
                "deposit",
                "mortgage_payment",
                name="property_item",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("date", sa.Date(), nullable=True),
        sa.Column("amount", tik.db.types.Money(), nullable=False),
        sa.Column(
            "kind",
            sa.Enum(
                "purchase_tax",
                "lawyer",
                "agent",
                "index_linkage",
                "other",
                name="cost_kind",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["properties.account_id"],
            name=op.f("fk_property_rows_account_id_properties"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_property_rows")),
    )
    with op.batch_alter_table("property_rows", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_property_rows_account_id"), ["account_id"], unique=False
        )
    add_data_version_triggers("property_rows")


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("property_rows", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_property_rows_account_id"))

    op.drop_table("property_rows")  # its triggers go with it
