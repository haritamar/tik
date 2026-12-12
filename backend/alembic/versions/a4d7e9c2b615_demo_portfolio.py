"""the demo portfolio's flag (#46)

Two columns on `portfolios`: `is_demo`, true for the one portfolio `tik demo build` makes, and
`hidden_since`, set while nobody may open a portfolio (a demo being built, or the one it replaced
until its rows are deleted). `is_demo` is not null with a server default of false and
`hidden_since` is nullable, so existing rows read as ordinary portfolios and the previous release,
which reads neither, keeps inserting portfolios without them. A partial unique index allows at most
one demo.

Written for both dialects: plain ADD COLUMN and CREATE INDEX, with no table rebuild.

Revision ID: a4d7e9c2b615
Revises: e5a7c3b91f42
Create Date: 2026-12-13 01:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.types import UTCDateTime

revision: str = "a4d7e9c2b615"
down_revision: str | Sequence[str] | None = "e5a7c3b91f42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "uq_portfolios_is_demo"


def upgrade() -> None:
    op.add_column(
        "portfolios",
        sa.Column("is_demo", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column("portfolios", sa.Column("hidden_since", UTCDateTime(), nullable=True))
    op.create_index(
        INDEX,
        "portfolios",
        ["is_demo"],
        unique=True,
        sqlite_where=sa.text("is_demo"),
        postgresql_where=sa.text("is_demo"),
    )


def downgrade() -> None:
    op.drop_index(INDEX, table_name="portfolios")
    op.drop_column("portfolios", "hidden_since")
    op.drop_column("portfolios", "is_demo")
