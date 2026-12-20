"""suggested changes to shared security data (#308)

Only new tables, which nothing of the previous release (after a rollback) reads or writes: it merges
and deletes securities, people and portfolios as before, and their rows here go along (CASCADE).
They don't move the data version: a suggestion counts in no figure until an admin accepts it, and
then the security's own rows change. It runs as is on SQLite and Postgres.

Revision ID: d22be6383d3c
Revises: 710a85c3513b
Create Date: 2026-12-20 11:03:21.797775

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

# revision identifiers, used by Alembic.
revision: str = "d22be6383d3c"
down_revision: str | Sequence[str] | None = "710a85c3513b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "security_suggestions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("security_id", sa.Integer(), nullable=False),
        sa.Column(
            "field",
            sa.Enum(
                "ticker",
                "currency",
                "price",
                "split",
                "fee",
                "equity",
                "fx",
                "bonds",
                "asset_class",
                "region",
                "style",
                "manager",
                name="suggestion_field",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("value", sa.String(length=200), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "waiting",
                "accepted",
                "declined",
                name="suggestion_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("created_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.Column("answered_at", tik.db.types.UTCDateTime(), nullable=True),
        sa.Column("replaced", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("settled_by", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["security_id"],
            ["securities.id"],
            name=op.f("fk_security_suggestions_security_id_securities"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_security_suggestions")),
        sa.UniqueConstraint(
            "security_id",
            "field",
            "value",
            name=op.f("uq_security_suggestions_security_id_field_value"),
        ),
    )
    op.create_table(
        "security_suggestion_links",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("suggestion_id", sa.Integer(), nullable=False),
        sa.Column("url", sa.String(length=500), nullable=False),
        sa.Column("first_sent_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.Column("declined_at", tik.db.types.UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["suggestion_id"],
            ["security_suggestions.id"],
            name="fk_security_suggestion_links_suggestion",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_security_suggestion_links")),
        sa.UniqueConstraint(
            "suggestion_id", "url", name=op.f("uq_security_suggestion_links_suggestion_id_url")
        ),
    )
    op.create_table(
        "security_suggestion_senders",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("suggestion_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("portfolio_id", sa.Integer(), nullable=False),
        sa.Column("link_id", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("sent_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.Column("decline_shows_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.Column("accepted_at", tik.db.types.UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["link_id"],
            ["security_suggestion_links.id"],
            name="fk_security_suggestion_senders_link",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["portfolio_id"],
            ["portfolios.id"],
            name=op.f("fk_security_suggestion_senders_portfolio_id_portfolios"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["suggestion_id"],
            ["security_suggestions.id"],
            name="fk_security_suggestion_senders_suggestion",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_security_suggestion_senders_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_security_suggestion_senders")),
        sa.UniqueConstraint(
            "suggestion_id", "user_id", "portfolio_id", name="uq_security_suggestion_senders_sender"
        ),
    )
    with op.batch_alter_table("security_suggestion_senders", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_security_suggestion_senders_link_id"), ["link_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_security_suggestion_senders_portfolio_id"),
            ["portfolio_id"],
            unique=False,
        )
        batch_op.create_index(
            batch_op.f("ix_security_suggestion_senders_user_id"), ["user_id"], unique=False
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("security_suggestion_senders", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_security_suggestion_senders_user_id"))
        batch_op.drop_index(batch_op.f("ix_security_suggestion_senders_portfolio_id"))
        batch_op.drop_index(batch_op.f("ix_security_suggestion_senders_link_id"))

    op.drop_table("security_suggestion_senders")
    op.drop_table("security_suggestion_links")
    op.drop_table("security_suggestions")
