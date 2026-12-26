"""foreign bonds: what the refresh job found of a foreign security (#38)

Two columns of `securities`: `found_bond` (a lookup said that it is a bond, which the kind rule then
makes it) and `cusip` (a US Treasury bill's, whose reports state no ISIN). False and NULL are what
every row has today: the next refresh fills them. The previous release never names them, and the
server default covers its inserts; a bond that its kind rule undoes, the next release's restores.

Written for both dialects: plain ADD COLUMN, with no table rebuild.

Revision ID: b6d9f2a4c718
Revises: a3c7e5f1b984
Create Date: 2026-12-26 14:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b6d9f2a4c718"
down_revision: str | Sequence[str] | None = "a3c7e5f1b984"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "securities",
        sa.Column("found_bond", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column("securities", sa.Column("cusip", sa.String(length=9), nullable=True))


def downgrade() -> None:
    op.drop_column("securities", "cusip")
    op.drop_column("securities", "found_bond")
