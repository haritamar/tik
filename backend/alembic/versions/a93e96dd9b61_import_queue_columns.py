"""import queue columns: who uploaded a file, when it was queued, read and ready, its stored
preview and why it failed (old#502)

All nullable and none read by the previous release, which ignores them: a rollback to it keeps
working (it asks for staged imports only, and a stored preview it doesn't know is never read).
The index is for the queue's lookups by status.

Revision ID: a93e96dd9b61
Revises: b5e2d7a9c3f1
Create Date: 2026-12-10 03:12:40.324747

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

# revision identifiers, used by Alembic.
revision: str = "a93e96dd9b61"
down_revision: str | Sequence[str] | None = "b5e2d7a9c3f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("imports", schema=None) as batch_op:
        batch_op.add_column(sa.Column("uploaded_by", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("file_modified", tik.db.types.UTCDateTime(), nullable=True))
        batch_op.add_column(sa.Column("queued_at", tik.db.types.UTCDateTime(), nullable=True))
        batch_op.add_column(
            sa.Column("processing_since", tik.db.types.UTCDateTime(), nullable=True)
        )
        batch_op.add_column(sa.Column("ready_at", tik.db.types.UTCDateTime(), nullable=True))
        batch_op.add_column(sa.Column("preview_json", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("preview_due", tik.db.types.UTCDateTime(), nullable=True))
        batch_op.add_column(sa.Column("error_json", sa.JSON(), nullable=True))
        batch_op.create_index("ix_imports_status", ["status"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("imports", schema=None) as batch_op:
        batch_op.drop_index("ix_imports_status")
        batch_op.drop_column("error_json")
        batch_op.drop_column("preview_due")
        batch_op.drop_column("preview_json")
        batch_op.drop_column("ready_at")
        batch_op.drop_column("processing_since")
        batch_op.drop_column("queued_at")
        batch_op.drop_column("file_modified")
        batch_op.drop_column("uploaded_by")
