"""account settings changed by an assistant (#309)

Only a new table, which nothing writes unless the connector is on, so the previous release (after a
rollback) ignores it and runs as before: an account, a person or a portfolio it deletes takes the
rows along, or its name off them. It doesn't move the data version: the account's own row does. It
runs as is on SQLite and Postgres.

Revision ID: 8395184b210f
Revises: d22be6383d3c
Create Date: 2026-12-20 13:26:25.877166

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

# revision identifiers, used by Alembic.
revision: str = "8395184b210f"
down_revision: str | Sequence[str] | None = "d22be6383d3c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "connector_changes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("portfolio_id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("connection_id", sa.Integer(), nullable=True),
        sa.Column("assistant", sa.String(length=100), nullable=False),
        sa.Column(
            "setting",
            sa.Enum(
                "name",
                "expected_report",
                name="account_setting",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("old_value", sa.String(length=200), nullable=True),
        sa.Column("new_value", sa.String(length=200), nullable=True),
        sa.Column("created_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.Column("undone_at", tik.db.types.UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            name=op.f("fk_connector_changes_account_id_accounts"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["connection_id"],
            ["connections.id"],
            name=op.f("fk_connector_changes_connection_id_connections"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["portfolio_id"],
            ["portfolios.id"],
            name=op.f("fk_connector_changes_portfolio_id_portfolios"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_connector_changes_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_connector_changes")),
    )
    with op.batch_alter_table("connector_changes", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_connector_changes_account_id"), ["account_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_connector_changes_connection_id"), ["connection_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_connector_changes_portfolio_id"), ["portfolio_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_connector_changes_user_id"), ["user_id"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("connector_changes", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_connector_changes_user_id"))
        batch_op.drop_index(batch_op.f("ix_connector_changes_portfolio_id"))
        batch_op.drop_index(batch_op.f("ix_connector_changes_connection_id"))
        batch_op.drop_index(batch_op.f("ix_connector_changes_account_id"))

    op.drop_table("connector_changes")
