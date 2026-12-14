"""save an account's fetched reports automatically (#224)

`accounts.auto_save_fetches`: whether a report tik fetches for the account is saved without a click
when it only adds rows. Not null with a server default of true, so the previous release, which
never names it, can still add accounts, and the accounts there are get it switched on. It means
something only for an account whose source has an API.

Written for both dialects: plain ADD COLUMN, with no table rebuild.

Revision ID: a9d3f5c8e271
Revises: 8706d5aa7d39
Create Date: 2026-12-14 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a9d3f5c8e271"
down_revision: str | Sequence[str] | None = "8706d5aa7d39"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column("auto_save_fetches", sa.Boolean(), server_default=sa.true(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("accounts", "auto_save_fetches")
