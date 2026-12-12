"""a security's "no Yahoo ticker" answer (old#565)

One column, `securities.no_ticker`: the user said the security has no Yahoo ticker, so Data's
ticker question for it is settled (undone from its drawer). Not null with a server default of
false, so existing rows read false and the previous release, which never reads it, keeps
inserting securities without it.

Written for both dialects: plain ADD COLUMN, with no table rebuild.

Revision ID: e5a7c3b91f42
Revises: d8b4f1a7c352
Create Date: 2026-12-11 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5a7c3b91f42"
down_revision: str | Sequence[str] | None = "d8b4f1a7c352"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("securities") as batch_op:
        batch_op.add_column(
            sa.Column("no_ticker", sa.Boolean(), server_default=sa.false(), nullable=False)
        )


def downgrade() -> None:
    with op.batch_alter_table("securities") as batch_op:
        batch_op.drop_column("no_ticker")
