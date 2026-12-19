"""the costs of buying a property, as typed with its purchase (#33)

One nullable column on `properties`. The previous release never names it, so it reads and writes
the table as before; after a rollback it leaves these costs out of a property's return until the
next release is back.

Revision ID: d8b3f6a1c927
Revises: c4d9a7e2b618
Create Date: 2026-12-19 20:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

revision: str = "d8b3f6a1c927"
down_revision: str | Sequence[str] | None = "c4d9a7e2b618"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("properties", sa.Column("purchase_costs", tik.db.types.Money(), nullable=True))


def downgrade() -> None:
    op.drop_column("properties", "purchase_costs")
