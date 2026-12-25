"""proposed answers from an assistant (#307)

Only a new table, which nothing writes unless the connector is on (and the demo's build), so the
previous release (after a rollback) ignores it and runs as before; deleting a portfolio takes its
rows along. It doesn't move the data version: a proposal counts in no figure. It runs as is on
SQLite and Postgres.

Revision ID: 710a85c3513b
Revises: b3e7c1a9d560
Create Date: 2026-12-20 09:33:21.068573

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

# revision identifiers, used by Alembic.
revision: str = "710a85c3513b"
down_revision: str | Sequence[str] | None = "b3e7c1a9d560"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "proposals",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("portfolio_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("connection_id", sa.Integer(), nullable=True),
        sa.Column("subject", sa.String(length=150), nullable=False),
        sa.Column("asked", sa.String(length=64), nullable=False),
        sa.Column("question", sa.String(length=100), nullable=True),
        sa.Column("answer", sa.JSON(), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("source", sa.String(length=300), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "waiting",
                "approved",
                "declined",
                "ended",
                name="proposal_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("created_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.Column("decided_at", tik.db.types.UTCDateTime(), nullable=True),
        sa.Column("decided_by", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["connection_id"],
            ["connections.id"],
            name=op.f("fk_proposals_connection_id_connections"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["decided_by"],
            ["users.id"],
            name=op.f("fk_proposals_decided_by_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["portfolio_id"],
            ["portfolios.id"],
            name=op.f("fk_proposals_portfolio_id_portfolios"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_proposals_user_id_users"), ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_proposals")),
    )
    with op.batch_alter_table("proposals", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_proposals_connection_id"), ["connection_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_proposals_decided_by"), ["decided_by"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_proposals_portfolio_id"), ["portfolio_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_proposals_user_id"), ["user_id"], unique=False)
        batch_op.create_index(
            "uq_proposals_waiting",
            ["portfolio_id", "subject"],
            unique=True,
            sqlite_where=sa.text("status = 'waiting'"),
            postgresql_where=sa.text("status = 'waiting'"),
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("proposals", schema=None) as batch_op:
        batch_op.drop_index(
            "uq_proposals_waiting",
            sqlite_where=sa.text("status = 'waiting'"),
            postgresql_where=sa.text("status = 'waiting'"),
        )
        batch_op.drop_index(batch_op.f("ix_proposals_user_id"))
        batch_op.drop_index(batch_op.f("ix_proposals_portfolio_id"))
        batch_op.drop_index(batch_op.f("ix_proposals_decided_by"))
        batch_op.drop_index(batch_op.f("ix_proposals_connection_id"))

    op.drop_table("proposals")
