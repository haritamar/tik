"""files an assistant sends (#421)

Only a new table, which nothing writes unless the connector is on, so the previous release (after a
rollback) ignores it and runs as before: a portfolio it deletes takes the rows along, and a person,
a connection or an import only its name off them. A file that waits then stays an import like any
other. It doesn't move the data version: nothing in it counts. It runs as is on SQLite and Postgres.

Revision ID: 35e7fd903ba1
Revises: b6d9f2a4c718
Create Date: 2026-12-26 12:29:51.002500

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

# revision identifiers, used by Alembic.
revision: str = "35e7fd903ba1"
down_revision: str | Sequence[str] | None = "b6d9f2a4c718"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "connector_files",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("key_hash", sa.String(length=64), nullable=False),
        sa.Column("portfolio_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("connection_id", sa.Integer(), nullable=True),
        sa.Column("assistant", sa.String(length=100), nullable=True),
        sa.Column("file_name", sa.String(length=500), nullable=False),
        sa.Column("created_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.Column("until", tik.db.types.UTCDateTime(), nullable=False),
        sa.Column("used_at", tik.db.types.UTCDateTime(), nullable=True),
        sa.Column(
            "kind",
            sa.Enum(
                "report",
                "prices",
                "sales",
                name="sent_kind",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "address",
                "waiting",
                "saved",
                "declined",
                "ended",
                "refused",
                name="sent_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("import_id", sa.Integer(), nullable=True),
        sa.Column("raw_path", sa.String(length=1000), nullable=True),
        sa.Column("settled_at", tik.db.types.UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["connection_id"],
            ["connections.id"],
            name=op.f("fk_connector_files_connection_id_connections"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["import_id"],
            ["imports.id"],
            name=op.f("fk_connector_files_import_id_imports"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["portfolio_id"],
            ["portfolios.id"],
            name=op.f("fk_connector_files_portfolio_id_portfolios"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_connector_files_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_connector_files")),
        sa.UniqueConstraint("key_hash", name=op.f("uq_connector_files_key_hash")),
    )
    with op.batch_alter_table("connector_files", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_connector_files_connection_id"), ["connection_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_connector_files_import_id"), ["import_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_connector_files_portfolio_id"), ["portfolio_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_connector_files_user_id"), ["user_id"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("connector_files", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_connector_files_user_id"))
        batch_op.drop_index(batch_op.f("ix_connector_files_portfolio_id"))
        batch_op.drop_index(batch_op.f("ix_connector_files_import_id"))
        batch_op.drop_index(batch_op.f("ix_connector_files_connection_id"))

    op.drop_table("connector_files")
