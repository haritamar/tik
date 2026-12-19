"""a manual bond exposure in a fund's details (#280)

One nullable column, `fund_metadata.bond_exposure_pct`: the bond figure a user types in a fund's
details, ranked above Funder's. NULL (no figure) is what every row has today. The previous release
never names it, so it reads and writes the table as before: a new entry it saves leaves the column
NULL (no figure), and one it saves over an existing row keeps the bond figure there, unseen by it,
which the next release shows again.

Written for both dialects: plain ADD COLUMN, with no table rebuild.

Revision ID: b5e2c8f41a73
Revises: e8b4d1a6f352
Create Date: 2026-12-19 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

revision: str = "b5e2c8f41a73"
down_revision: str | Sequence[str] | None = "e8b4d1a6f352"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "fund_metadata", sa.Column("bond_exposure_pct", tik.db.types.Money(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("fund_metadata", "bond_exposure_pct")
