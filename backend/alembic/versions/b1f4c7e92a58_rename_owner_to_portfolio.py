"""rename owners to portfolios (table, owner_id columns, their indexes and constraints)

In tik, "owner" always meant a portfolio (whose data it is), not a person. Every row is kept; only
names change. The old names stay in the older migrations.

Revision ID: b1f4c7e92a58
Revises: a9d4e6b1c730
Create Date: 2026-11-21 12:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

from tik.db.migration_util import sqlite_only

revision: str = "b1f4c7e92a58"
down_revision: str | Sequence[str] | None = "a9d4e6b1c730"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Tables that point at the portfolio table through a `<name>_id` column.
CHILD_TABLES = ("accounts", "imports", "memberships")


def _rename(old: str, new: str) -> None:
    """Rename the owners/portfolios table, the id columns, and the objects named after them.

    `old` and `new` are the singular words ("owner", "portfolio"); the tables' plural is `+ "s"`.
    """
    old_table, new_table = f"{old}s", f"{new}s"
    op.rename_table(old_table, new_table)
    with op.batch_alter_table(new_table, recreate="always") as batch_op:
        batch_op.drop_constraint(op.f(f"pk_{old_table}"), type_="primary")
        batch_op.create_primary_key(op.f(f"pk_{new_table}"), ["id"])
        batch_op.drop_constraint(op.f(f"ck_{old_table}_locale"), type_="check")
        batch_op.create_check_constraint(op.f(f"ck_{new_table}_locale"), "locale IN ('he', 'en')")
    for table in CHILD_TABLES:
        with op.batch_alter_table(table, recreate="always") as batch_op:
            batch_op.drop_index(op.f(f"ix_{table}_{old}_id"))
            batch_op.drop_constraint(op.f(f"fk_{table}_{old}_id_{old_table}"), type_="foreignkey")
            if table == "memberships":
                batch_op.drop_constraint(op.f(f"uq_memberships_user_id_{old}_id"), type_="unique")
            batch_op.alter_column(f"{old}_id", new_column_name=f"{new}_id")
        # A second batch: SQLite batch mode drops constraints on a column renamed in the same one.
        with op.batch_alter_table(table, recreate="always") as batch_op:
            batch_op.create_foreign_key(
                op.f(f"fk_{table}_{new}_id_{new_table}"), new_table, [f"{new}_id"], ["id"]
            )
            if table == "memberships":
                batch_op.create_unique_constraint(
                    op.f(f"uq_memberships_user_id_{new}_id"), ["user_id", f"{new}_id"]
                )
        op.create_index(op.f(f"ix_{table}_{new}_id"), table, [f"{new}_id"])


@sqlite_only
def upgrade() -> None:
    _rename("owner", "portfolio")


@sqlite_only
def downgrade() -> None:
    _rename("portfolio", "owner")
