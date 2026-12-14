"""the morning summary's switches: questions, and files waiting (#226)

Only two new nullable columns, NULL being off: a device keeps what it had on, and the previous
release, which never names them, still saves devices. The kinds themselves are columns, not values
checked by the database. Plain ADD COLUMN on both databases, with no table rebuild.

Revision ID: b4e7d2a9c613
Revises: a9d3f5c8e271
Create Date: 2026-12-14 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

revision: str = "b4e7d2a9c613"
down_revision: str | Sequence[str] | None = "a9d3f5c8e271"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for column in ("questions_since", "files_waiting_since"):
        op.add_column("push_devices", sa.Column(column, tik.db.types.UTCDateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("push_devices", "files_waiting_since")
    op.drop_column("push_devices", "questions_since")
