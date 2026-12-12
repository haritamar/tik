"""account portfolio group (investments or retirement)

Revision ID: a2b98923d226
Revises: d52a8f3c6e21
Create Date: 2026-11-07 20:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import sqlite_only

revision: str = "a2b98923d226"
down_revision: str | Sequence[str] | None = "d52a8f3c6e21"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen: this migration must not change if the live enum changes later.
GROUPS = ("investments", "retirement")


@sqlite_only
def upgrade() -> None:
    # Recreated, so SQLite gets the CHECK constraint too; NULL means the kind's default.
    with op.batch_alter_table("accounts", recreate="always") as batch_op:
        batch_op.add_column(
            sa.Column(
                "portfolio_group",
                sa.Enum(
                    *GROUPS,
                    name="portfolio_group",
                    native_enum=False,
                    create_constraint=True,
                    length=32,
                ),
                nullable=True,
            )
        )


@sqlite_only
def downgrade() -> None:
    with op.batch_alter_table("accounts", recreate="always") as batch_op:
        batch_op.drop_constraint("portfolio_group", type_="check")
        batch_op.drop_column("portfolio_group")
