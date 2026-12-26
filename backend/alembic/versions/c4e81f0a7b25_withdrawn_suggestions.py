"""suggestions about securities: taking one back (#510)

Nullable columns: the previous release (after a rollback) never names them, and its rows have none.
It reads a suggestion that was taken back as one that waits, so an admin may be asked about it
again until the newer release is back. One that is sent again meanwhile is still marked as taken
back afterwards, and its sender, who sees that, can send it once more. No value of an enum is
needed, which that release couldn't read. Ending a connection deletes its row, and the reference is
then cleared. It runs as is on SQLite and Postgres.

Revision ID: c4e81f0a7b25
Revises: 35e7fd903ba1
Create Date: 2026-12-26 22:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

revision: str = "c4e81f0a7b25"
down_revision: str | Sequence[str] | None = "35e7fd903ba1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("security_suggestion_links", schema=None) as batch_op:
        batch_op.add_column(sa.Column("withdrawn_at", tik.db.types.UTCDateTime(), nullable=True))
    with op.batch_alter_table("security_suggestion_senders", schema=None) as batch_op:
        batch_op.add_column(sa.Column("withdrawn_at", tik.db.types.UTCDateTime(), nullable=True))
        batch_op.add_column(sa.Column("connection_id", sa.Integer(), nullable=True))
        batch_op.create_index(
            batch_op.f("ix_security_suggestion_senders_connection_id"), ["connection_id"]
        )
        batch_op.create_foreign_key(
            batch_op.f("fk_security_suggestion_senders_connection_id_connections"),
            "connections",
            ["connection_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("security_suggestion_senders", schema=None) as batch_op:
        batch_op.drop_constraint(
            batch_op.f("fk_security_suggestion_senders_connection_id_connections"),
            type_="foreignkey",
        )
        batch_op.drop_index(batch_op.f("ix_security_suggestion_senders_connection_id"))
        batch_op.drop_column("connection_id")
        batch_op.drop_column("withdrawn_at")
    with op.batch_alter_table("security_suggestion_links", schema=None) as batch_op:
        batch_op.drop_column("withdrawn_at")
