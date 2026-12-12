"""notification kinds per device, and what each user was told (old#360)

Only a new table and new columns. The devices there are already get what they did, approvals: the
default, so the previous release (after a rollback) also saves devices as before; it ignores the
rest. It runs as is on SQLite and Postgres.

Revision ID: 4318dcbf6885
Revises: df126464b9ff
Create Date: 2026-12-08 08:59:57.035193

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

# revision identifiers, used by Alembic.
revision: str = "4318dcbf6885"
down_revision: str | Sequence[str] | None = "df126464b9ff"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "notifications",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("key", sa.String(length=100), nullable=False),
        sa.Column("portfolio_id", sa.Integer(), nullable=True),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("created_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.Column("sent_at", tik.db.types.UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["accounts.id"],
            name=op.f("fk_notifications_account_id_accounts"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["portfolio_id"],
            ["portfolios.id"],
            name=op.f("fk_notifications_portfolio_id_portfolios"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_notifications_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_notifications")),
        sa.UniqueConstraint(
            "user_id", "code", "key", name=op.f("uq_notifications_user_id_code_key")
        ),
    )
    with op.batch_alter_table("notifications", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_notifications_account_id"), ["account_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_notifications_portfolio_id"), ["portfolio_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_notifications_user_id"), ["user_id"], unique=False)

    with op.batch_alter_table("push_devices", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("approvals", sa.Boolean(), server_default=sa.true(), nullable=False)
        )
        batch_op.add_column(
            sa.Column("report_due_since", tik.db.types.UTCDateTime(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("invitations_since", tik.db.types.UTCDateTime(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("updates_failing_since", tik.db.types.UTCDateTime(), nullable=True)
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("push_devices", schema=None) as batch_op:
        batch_op.drop_column("updates_failing_since")
        batch_op.drop_column("invitations_since")
        batch_op.drop_column("report_due_since")
        batch_op.drop_column("approvals")

    with op.batch_alter_table("notifications", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_notifications_user_id"))
        batch_op.drop_index(batch_op.f("ix_notifications_portfolio_id"))
        batch_op.drop_index(batch_op.f("ix_notifications_account_id"))

    op.drop_table("notifications")
