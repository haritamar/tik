"""house_index: the house-price series that carry a property's value (#27)

Only adds: a table the refresh job fills, and which series a property follows (nothing writes one
yet). The previous release works on the new schema.

Revision ID: d4a7e1c95f38
Revises: c6f1d8b3a290
Create Date: 2026-12-14 15:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types
from tik.db.migration_util import add_data_version_triggers

revision: str = "d4a7e1c95f38"
down_revision: str | Sequence[str] | None = "c6f1d8b3a290"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "house_index",
        sa.Column("series", sa.String(length=32), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("value", tik.db.types.Money(), nullable=False),
        sa.PrimaryKeyConstraint("series", "date", name=op.f("pk_house_index")),
    )
    add_data_version_triggers("house_index")
    op.add_column("properties", sa.Column("index_series", sa.String(length=32), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("properties") as batch_op:
        batch_op.drop_column("index_series")
    op.drop_table("house_index")
