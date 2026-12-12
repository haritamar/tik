"""transfer outcome not_a_transfer (a cash withdrawal that wasn't a move between accounts)

Revision ID: d6b2f8a41c93
Revises: c5a7e1d93b48
Create Date: 2026-11-20 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import sqlite_only

revision: str = "d6b2f8a41c93"
down_revision: str | Sequence[str] | None = "c5a7e1d93b48"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen value lists: this migration must not change if the live enum changes later.
OLD_OUTCOMES = ("sold", "given", "elsewhere")
NEW_OUTCOMES = ("sold", "given", "elsewhere", "not_a_transfer")


def _enum(values: tuple[str, ...]) -> sa.Enum:
    return sa.Enum(
        *values, name="transfer_outcome", native_enum=False, create_constraint=True, length=32
    )


def _swap(old: tuple[str, ...], new: tuple[str, ...]) -> None:
    with op.batch_alter_table("transactions", recreate="always") as batch_op:
        batch_op.alter_column("transfer_outcome", existing_type=_enum(old), type_=_enum(new))


@sqlite_only
def upgrade() -> None:
    _swap(OLD_OUTCOMES, NEW_OUTCOMES)


@sqlite_only
def downgrade() -> None:
    # The answer only stopped a question; without the value the question returns.
    op.execute(
        "UPDATE transactions SET transfer_outcome = NULL, transfer_outcome_at = NULL "
        "WHERE transfer_outcome = 'not_a_transfer'"
    )
    _swap(NEW_OUTCOMES, OLD_OUTCOMES)
