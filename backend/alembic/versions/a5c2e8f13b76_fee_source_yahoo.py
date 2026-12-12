"""add Yahoo as a fund fee source

Revision ID: a5c2e8f13b76
Revises: 3caec96f7348
Create Date: 2026-11-28 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import sqlite_only

revision: str = "a5c2e8f13b76"
down_revision: str | Sequence[str] | None = "3caec96f7348"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen value lists: this migration must not change if the live enum changes later.
OLD_SOURCES = ("maya_file",)
NEW_SOURCES = (*OLD_SOURCES, "yahoo")


def _enum(values: tuple[str, ...]) -> sa.Enum:
    return sa.Enum(*values, name="fee_source", native_enum=False, create_constraint=True, length=32)


def _swap(before: tuple[str, ...], after: tuple[str, ...]) -> None:
    with op.batch_alter_table("fund_fees", recreate="always") as batch_op:
        batch_op.alter_column("source", existing_type=_enum(before), type_=_enum(after))


@sqlite_only
def upgrade() -> None:
    _swap(OLD_SOURCES, NEW_SOURCES)


@sqlite_only
def downgrade() -> None:
    op.execute("DELETE FROM fund_fees WHERE source = 'yahoo'")
    _swap(NEW_SOURCES, OLD_SOURCES)
