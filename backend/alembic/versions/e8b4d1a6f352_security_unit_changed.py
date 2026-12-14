"""whether a security's ticker changed its unit (#274)

One column, `securities.unit_changed`, so a refresh can say that a ticker's prices now come in
another unit than the stored ones, and the ticker can be reset. False is what every row has today:
the next refresh sets it where it is so. The previous release never names it, and the server
default covers its inserts; what it left behind while a rollback ran, the next refresh corrects.

Written for both dialects: plain ADD COLUMN, with no table rebuild.

Revision ID: e8b4d1a6f352
Revises: d3f7b2c9e641
Create Date: 2026-12-14 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e8b4d1a6f352"
down_revision: str | Sequence[str] | None = "d3f7b2c9e641"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "securities",
        sa.Column("unit_changed", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("securities", "unit_changed")
