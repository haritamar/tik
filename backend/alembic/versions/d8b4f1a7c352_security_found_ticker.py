"""a security's found ticker (old#547)

One nullable column, `securities.found_ticker`: a Yahoo ticker the refresh job found and verified
against holdings report prices. Existing rows stay NULL. Nullable column only, so the previous
release works on the new schema (it never reads it) and a rollback leaves it unused.

Written for both dialects: plain ADD COLUMN, with no table rebuild.

Revision ID: d8b4f1a7c352
Revises: a3f9d2c6b851
Create Date: 2026-12-11 15:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d8b4f1a7c352"
down_revision: str | Sequence[str] | None = "a3f9d2c6b851"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("securities") as batch_op:
        batch_op.add_column(sa.Column("found_ticker", sa.String(length=64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("securities") as batch_op:
        batch_op.drop_column("found_ticker")
