"""add the client_crash error kind

Revision ID: b5e1d94a7c20
Revises: a5c2e8f13b76
Create Date: 2026-11-28 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import sqlite_only

revision: str = "b5e1d94a7c20"
down_revision: str | Sequence[str] | None = "a5c2e8f13b76"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen value lists: this migration must not change if the live enum changes later.
OLD_KINDS = (
    "import_read",
    "import_parse",
    "import_commit",
    "server_error",
    "rebuild_failed",
    "fetch_failed",
    "price_file_failed",
)
NEW_KINDS = (*OLD_KINDS, "client_crash")


def _enum(values: tuple[str, ...]) -> sa.Enum:
    return sa.Enum(*values, name="error_kind", native_enum=False, create_constraint=True, length=32)


def _swap(before: tuple[str, ...], after: tuple[str, ...]) -> None:
    with op.batch_alter_table("error_log", recreate="always") as batch_op:
        batch_op.alter_column("kind", existing_type=_enum(before), type_=_enum(after))


@sqlite_only
def upgrade() -> None:
    _swap(OLD_KINDS, NEW_KINDS)


@sqlite_only
def downgrade() -> None:
    # Lossy by necessity: the old constraint can't hold screen crashes, so they are deleted.
    op.execute("DELETE FROM error_log WHERE kind = 'client_crash'")
    _swap(NEW_KINDS, OLD_KINDS)
