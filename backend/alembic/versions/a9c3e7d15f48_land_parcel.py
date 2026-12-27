"""a property's block, parcel and sub-parcel (#362)

A nullable column only. The previous release never names it.

Revision ID: a9c3e7d15f48
Revises: f1d6a3b8c952
Create Date: 2026-12-27 15:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a9c3e7d15f48"
down_revision: str | Sequence[str] | None = "f1d6a3b8c952"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("properties", sa.Column("land_parcel", sa.String(length=32), nullable=True))


def downgrade() -> None:
    op.drop_column("properties", "land_parcel")
