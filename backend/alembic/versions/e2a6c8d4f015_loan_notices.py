"""loan_notices: a mortgage's interest by month, from the bank's notices (#30)

Only adds: a table with what each notice says, and on `properties` the month up to which the user
doesn't want to be asked for notices. The previous release doesn't know them, and its deletes of
an import or a property take a notice along.

Revision ID: e2a6c8d4f015
Revises: fcfc6cf16dd7
Create Date: 2026-12-19 22:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types
from tik.db.migration_util import add_data_version_triggers

revision: str = "e2a6c8d4f015"
down_revision: str | Sequence[str] | None = "fcfc6cf16dd7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "loan_notices",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("import_id", sa.Integer(), nullable=False),
        sa.Column("bank_account", sa.String(length=12), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("interest", tik.db.types.Money(), nullable=False),
        sa.Column("fees", tik.db.types.Money(), nullable=False),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["properties.account_id"],
            name=op.f("fk_loan_notices_account_id_properties"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["import_id"],
            ["imports.id"],
            name=op.f("fk_loan_notices_import_id_imports"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_loan_notices")),
        sa.UniqueConstraint(
            "account_id",
            "bank_account",
            "month",
            name=op.f("uq_loan_notices_account_id_bank_account_month"),
        ),
    )
    add_data_version_triggers("loan_notices")
    op.add_column("properties", sa.Column("notices_dismissed_to", sa.Date(), nullable=True))


def downgrade() -> None:
    op.drop_column("properties", "notices_dismissed_to")
    op.drop_table("loan_notices")
