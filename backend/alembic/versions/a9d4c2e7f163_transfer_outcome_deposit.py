"""a "not a transfer" answer tied to the deposit it was given for

Revision ID: a9d4c2e7f163
Revises: b5e1d94a7c20
Create Date: 2026-11-29 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import sqlite_only

revision: str = "a9d4c2e7f163"
down_revision: str | Sequence[str] | None = "b5e1d94a7c20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


@sqlite_only
def upgrade() -> None:
    # NULL: the answer covers every deposit, as every answer given before this column did.
    with op.batch_alter_table("transactions") as batch_op:
        batch_op.add_column(
            sa.Column("transfer_outcome_in_key", sa.String(length=96), nullable=True)
        )


@sqlite_only
def downgrade() -> None:
    with op.batch_alter_table("transactions") as batch_op:
        batch_op.drop_column("transfer_outcome_in_key")
