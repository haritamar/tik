"""connector for AI assistants: the assistants people connected, and how they sign in (#299)

Only new tables, which nothing writes unless the connector is on, so the previous release (after a
rollback) ignores them and runs as before. It runs as is on SQLite and Postgres.

Revision ID: fcfc6cf16dd7
Revises: e3b7c1d9f584
Create Date: 2026-12-20 01:00:07.322672

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

# revision identifiers, used by Alembic.
revision: str = "fcfc6cf16dd7"
down_revision: str | Sequence[str] | None = "e3b7c1d9f584"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "connector_clients",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("address", sa.String(length=500), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("redirect_uris", sa.JSON(), nullable=False),
        sa.Column("fresh_until", tik.db.types.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_connector_clients")),
        sa.UniqueConstraint("address", name=op.f("uq_connector_clients_address")),
    )
    op.create_table(
        "connections",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("portfolio_id", sa.Integer(), nullable=False),
        sa.Column("client_id", sa.Integer(), nullable=False),
        sa.Column("host", sa.String(length=255), nullable=False),
        sa.Column("allowed", sa.String(length=100), nullable=False),
        sa.Column("details_since", tik.db.types.UTCDateTime(), nullable=True),
        sa.Column("session_version", sa.Integer(), nullable=False),
        sa.Column("agreed_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.Column("last_used_at", tik.db.types.UTCDateTime(), nullable=True),
        sa.Column("minute", sa.Integer(), server_default="0", nullable=False),
        sa.Column("calls", sa.Integer(), server_default="0", nullable=False),
        sa.ForeignKeyConstraint(
            ["client_id"],
            ["connector_clients.id"],
            name=op.f("fk_connections_client_id_connector_clients"),
        ),
        sa.ForeignKeyConstraint(
            ["portfolio_id"],
            ["portfolios.id"],
            name=op.f("fk_connections_portfolio_id_portfolios"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_connections_user_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_connections")),
    )
    op.create_index(op.f("ix_connections_client_id"), "connections", ["client_id"], unique=False)
    op.create_index(
        op.f("ix_connections_portfolio_id"), "connections", ["portfolio_id"], unique=False
    )
    op.create_index(op.f("ix_connections_user_id"), "connections", ["user_id"], unique=False)

    op.create_table(
        "connector_requests",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("key_hash", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("client_id", sa.Integer(), nullable=False),
        sa.Column("query", sa.String(length=2000), nullable=False),
        sa.Column("created_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["client_id"],
            ["connector_clients.id"],
            name=op.f("fk_connector_requests_client_id_connector_clients"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_connector_requests_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_connector_requests")),
        sa.UniqueConstraint("key_hash", name=op.f("uq_connector_requests_key_hash")),
    )
    op.create_index(
        op.f("ix_connector_requests_client_id"), "connector_requests", ["client_id"], unique=False
    )
    op.create_index(
        op.f("ix_connector_requests_user_id"), "connector_requests", ["user_id"], unique=False
    )

    op.create_table(
        "connector_codes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("portfolio_id", sa.Integer(), nullable=False),
        sa.Column("client_id", sa.Integer(), nullable=False),
        sa.Column("connection_id", sa.Integer(), nullable=True),
        sa.Column("allowed", sa.String(length=100), nullable=False),
        sa.Column("redirect_uri", sa.String(length=2000), nullable=False),
        sa.Column("code_challenge", sa.String(length=128), nullable=False),
        sa.Column("session_version", sa.Integer(), nullable=False),
        sa.Column("created_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.Column("used_at", tik.db.types.UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["client_id"],
            ["connector_clients.id"],
            name=op.f("fk_connector_codes_client_id_connector_clients"),
        ),
        sa.ForeignKeyConstraint(
            ["connection_id"],
            ["connections.id"],
            name=op.f("fk_connector_codes_connection_id_connections"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["portfolio_id"],
            ["portfolios.id"],
            name=op.f("fk_connector_codes_portfolio_id_portfolios"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_connector_codes_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_connector_codes")),
        sa.UniqueConstraint("code_hash", name=op.f("uq_connector_codes_code_hash")),
    )
    op.create_index(
        op.f("ix_connector_codes_client_id"), "connector_codes", ["client_id"], unique=False
    )
    op.create_index(
        op.f("ix_connector_codes_connection_id"), "connector_codes", ["connection_id"], unique=False
    )
    op.create_index(
        op.f("ix_connector_codes_portfolio_id"), "connector_codes", ["portfolio_id"], unique=False
    )
    op.create_index(
        op.f("ix_connector_codes_user_id"), "connector_codes", ["user_id"], unique=False
    )

    op.create_table(
        "connector_tokens",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("connection_id", sa.Integer(), nullable=False),
        sa.Column("parent_id", sa.Integer(), nullable=True),
        sa.Column("access_hash", sa.String(length=64), nullable=False),
        sa.Column("refresh_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.Column("access_until", tik.db.types.UTCDateTime(), nullable=False),
        sa.Column("used_at", tik.db.types.UTCDateTime(), nullable=True),
        sa.Column("replaced_at", tik.db.types.UTCDateTime(), nullable=True),
        sa.Column("discarded_at", tik.db.types.UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["connection_id"],
            ["connections.id"],
            name=op.f("fk_connector_tokens_connection_id_connections"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_connector_tokens")),
        sa.UniqueConstraint("access_hash", name=op.f("uq_connector_tokens_access_hash")),
        sa.UniqueConstraint("refresh_hash", name=op.f("uq_connector_tokens_refresh_hash")),
    )
    op.create_index(
        op.f("ix_connector_tokens_connection_id"),
        "connector_tokens",
        ["connection_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_connector_tokens_parent_id"), "connector_tokens", ["parent_id"], unique=False
    )


def downgrade() -> None:
    """Downgrade schema."""
    for table in (
        "connector_tokens", "connector_codes", "connector_requests", "connections",
        "connector_clients",
    ):  # fmt: skip
        op.drop_table(table)  # its indexes go with it
