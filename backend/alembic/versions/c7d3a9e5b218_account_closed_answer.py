"""an emptied account's closed answer (old#416)

Two nullable dates on `accounts`: `closed_through` (answered yes for data through that day) and
`kept_open_through` (answered no). Existing rows stay NULL (not answered); nothing is backfilled.
Nullable columns only, so the previous release works on the new schema (it never reads them) and
a rollback leaves them unused.

Written for both dialects: plain ADD COLUMN, with no table rebuild.

Revision ID: c7d3a9e5b218
Revises: b5e9c3d17a42
Create Date: 2026-12-08 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7d3a9e5b218"
down_revision: str | Sequence[str] | None = "b5e9c3d17a42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("accounts") as batch_op:
        batch_op.add_column(sa.Column("closed_through", sa.Date(), nullable=True))
        batch_op.add_column(sa.Column("kept_open_through", sa.Date(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("accounts") as batch_op:
        batch_op.drop_column("kept_open_through")
        batch_op.drop_column("closed_through")
