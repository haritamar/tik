"""a connection to the demo has no portfolio id (#310)

`connections.portfolio_id` and `connector_codes.portfolio_id` may be NULL: the demo, whichever
portfolio that is now. No row changes. The previous release (after a rollback) refuses a connection
without a portfolio, as one that may no longer be used, and doesn't list it; every other goes on.

Written for both dialects: batch mode rebuilds the tables on SQLite and issues plain ALTERs on
Postgres.

Revision ID: 7380d8d2352e
Revises: 8395184b210f
Create Date: 2026-12-20 14:13:58.577578

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7380d8d2352e"
down_revision: str | Sequence[str] | None = "8395184b210f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("connections", "connector_codes")


def _portfolio_id(*, nullable: bool) -> None:
    for table in TABLES:
        with op.batch_alter_table(table) as batch_op:
            batch_op.alter_column("portfolio_id", existing_type=sa.INTEGER(), nullable=nullable)


def upgrade() -> None:
    """Upgrade schema."""
    _portfolio_id(nullable=True)


def downgrade() -> None:
    """Downgrade schema."""
    # The old columns can't hold them: these assistants are disconnected. Their tokens and codes
    # go first, as SQLite doesn't cascade here.
    to_demo = "(SELECT id FROM connections WHERE portfolio_id IS NULL)"
    op.execute(f"DELETE FROM connector_tokens WHERE connection_id IN {to_demo}")
    op.execute(
        f"DELETE FROM connector_codes WHERE portfolio_id IS NULL OR connection_id IN {to_demo}"
    )
    op.execute("DELETE FROM connections WHERE portfolio_id IS NULL")
    _portfolio_id(nullable=False)
