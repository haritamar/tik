"""drop security_claims.newest_security, which nothing uses (#313)

No code has read or written the column since #243, and #481 took it out of the model, so the
previous release no longer names it in its queries and works without it. Its values are worth
nothing now: the downgrade adds the column again, empty. The claims and their sources stay.

Written for both dialects: batch mode rebuilds the table on SQLite and issues a plain ALTER on
Postgres.

Revision ID: a6e2d9c4b713
Revises: a9c3e7d15f48
Create Date: 2026-12-27 15:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a6e2d9c4b713"
down_revision: str | Sequence[str] | None = "a9c3e7d15f48"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("security_claims") as batch_op:
        batch_op.drop_column("newest_security")


def downgrade() -> None:
    with op.batch_alter_table("security_claims") as batch_op:
        batch_op.add_column(sa.Column("newest_security", sa.Integer(), nullable=True))
