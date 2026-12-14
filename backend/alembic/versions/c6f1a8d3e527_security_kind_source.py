"""where a security's kind came from: a report, the user's answer, or TASE's bond lists (#36)

One nullable column. NULL is what every row has today: the default kind or the kind rule's, or one
a report set before this. The previous release never names the column. After a rollback its kind
rule may turn an answered "mutual fund" back into an ETF, as it does today; nothing fails.

Written for both dialects: a plain ADD COLUMN whose CHECK comes with it, the only way SQLite adds
one without rebuilding the table. Dropping the column drops it too.

Revision ID: c6f1a8d3e527
Revises: b4e7d2a9c613
Create Date: 2026-12-14 13:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "c6f1a8d3e527"
down_revision: str | Sequence[str] | None = "b4e7d2a9c613"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE securities ADD COLUMN kind_source VARCHAR(32) "
        "CONSTRAINT ck_securities_kind_source "
        "CHECK (kind_source IN ('report', 'manual', 'catalog'))"
    )


def downgrade() -> None:
    op.drop_column("securities", "kind_source")
