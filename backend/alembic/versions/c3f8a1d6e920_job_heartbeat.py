"""when the app's process last said it is running a job (#139)

One nullable column, `jobs.heartbeat_at`, written only by a server's app process that runs its long
tasks itself. Existing rows, and those of every other process, have none and are judged by the clock
as before; the previous release never reads it.

Written for both dialects: plain ADD COLUMN, with no table rebuild.

Revision ID: c3f8a1d6e920
Revises: b8c4d1e7f52a
Create Date: 2026-12-13 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

revision: str = "c3f8a1d6e920"
down_revision: str | Sequence[str] | None = "b8c4d1e7f52a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("jobs") as batch_op:
        batch_op.add_column(sa.Column("heartbeat_at", tik.db.types.UTCDateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("jobs") as batch_op:
        batch_op.drop_column("heartbeat_at")
