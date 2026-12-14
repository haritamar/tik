"""the ticker a security's fetched closes came from (#275)

One nullable column, `securities.priced_ticker`, so a refresh can tell that a default ticker changed
by itself and the stored closes are another symbol's. NULL is what every row has today: the next
refresh judges those from the fetch log, then records it. The previous release never names it,
so a ticker changed while a rollback runs leaves the old one recorded: after rolling forward, the
next refresh replaces that security's closes, and a bond's start again from its latest day.

Written for both dialects: plain ADD COLUMN, with no table rebuild.

Revision ID: d3f7b2c9e641
Revises: c6f1a8d3e527
Create Date: 2026-12-14 16:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d3f7b2c9e641"
down_revision: str | Sequence[str] | None = "c6f1a8d3e527"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("securities", sa.Column("priced_ticker", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("securities", "priced_ticker")
