"""imports: the connection that sent a batch of added rows (#303)

A nullable column: the previous release never names it, and its rows have none. Ending a connection
deletes its row, so the reference is then cleared: the batch stays.

Revision ID: d4a8e6c2f917
Revises: b5e2c7a9d013
Create Date: 2026-12-20 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4a8e6c2f917"
down_revision: str | Sequence[str] | None = "b5e2c7a9d013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("imports", schema=None) as batch_op:
        batch_op.add_column(sa.Column("connection_id", sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f("ix_imports_connection_id"), ["connection_id"])
        batch_op.create_foreign_key(
            batch_op.f("fk_imports_connection_id_connections"),
            "connections",
            ["connection_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("imports", schema=None) as batch_op:
        batch_op.drop_constraint(
            batch_op.f("fk_imports_connection_id_connections"), type_="foreignkey"
        )
        batch_op.drop_index(batch_op.f("ix_imports_connection_id"))
        batch_op.drop_column("connection_id")
