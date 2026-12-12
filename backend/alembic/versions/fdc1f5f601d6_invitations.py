"""invitations: a manager invites an email to a portfolio; only accepting gives access (old#336)

A table of its own, apart from `memberships`, so the previous release (after a rollback) never
reads a pending invitation as access. Plain create_table and create_index, so it runs as is on
SQLite and Postgres.

Revision ID: fdc1f5f601d6
Revises: a7d3f1c92b64
Create Date: 2026-12-06 23:59:57.289119

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

# revision identifiers, used by Alembic.
revision: str = "fdc1f5f601d6"
down_revision: str | Sequence[str] | None = "a7d3f1c92b64"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "invitations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("portfolio_id", sa.Integer(), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column(
            "role",
            sa.Enum(
                "manage", "view", name="role", native_enum=False, create_constraint=True, length=32
            ),
            nullable=False,
        ),
        sa.Column("invited_by", sa.Integer(), nullable=True),
        sa.Column("created_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["invited_by"], ["users.id"], name=op.f("fk_invitations_invited_by_users")
        ),
        sa.ForeignKeyConstraint(
            ["portfolio_id"], ["portfolios.id"], name=op.f("fk_invitations_portfolio_id_portfolios")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_invitations")),
        sa.UniqueConstraint(
            "portfolio_id", "email", name=op.f("uq_invitations_portfolio_id_email")
        ),
    )
    op.create_index(op.f("ix_invitations_email"), "invitations", ["email"], unique=False)
    op.create_index(
        op.f("ix_invitations_portfolio_id"), "invitations", ["portfolio_id"], unique=False
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_invitations_portfolio_id"), table_name="invitations")
    op.drop_index(op.f("ix_invitations_email"), table_name="invitations")
    op.drop_table("invitations")
