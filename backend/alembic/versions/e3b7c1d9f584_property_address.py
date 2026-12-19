"""where a property is: its address as a lookup found it (#34)

Four nullable columns on `properties`. The previous release never names them, so it reads and
writes the table as before. After a rollback an address that waits to be looked up waits until the
next release is back, and one changed meanwhile keeps the old address's point until it is changed
again.

Written for both dialects: plain ADD COLUMN, with the CHECK in it, the only way SQLite adds one
without rebuilding the table. Dropping the column drops it too.

Revision ID: e3b7c1d9f584
Revises: d7b3e1f5a942
Create Date: 2026-12-19 23:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e3b7c1d9f584"
down_revision: str | Sequence[str] | None = "d7b3e1f5a942"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE properties ADD COLUMN address_check VARCHAR(32) "
        "CONSTRAINT ck_properties_address_check "
        "CHECK (address_check IN ('waiting', 'suggested', 'confirmed', 'not_found', 'failed'))"
    )
    op.add_column("properties", sa.Column("matched_address", sa.String(600), nullable=True))
    op.add_column("properties", sa.Column("latitude", sa.Float(), nullable=True))
    op.add_column("properties", sa.Column("longitude", sa.Float(), nullable=True))


def downgrade() -> None:
    for column in ("longitude", "latitude", "matched_address", "address_check"):
        op.drop_column("properties", column)
