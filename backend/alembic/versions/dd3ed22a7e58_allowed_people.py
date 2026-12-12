"""allowed people: who may sign in, kept by admins in the app (old#356)

Besides the operator's settings, which keep working. Only a new table, so the previous release
(after a rollback) ignores it and runs as before; it runs as is on SQLite and Postgres.

Revision ID: dd3ed22a7e58
Revises: fdc1f5f601d6
Create Date: 2026-12-07 01:28:29.648217

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

# revision identifiers, used by Alembic.
revision: str = "dd3ed22a7e58"
down_revision: str | Sequence[str] | None = "fdc1f5f601d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "allowed_people",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("created_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_allowed_people")),
        sa.UniqueConstraint("email", name=op.f("uq_allowed_people_email")),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("allowed_people")
