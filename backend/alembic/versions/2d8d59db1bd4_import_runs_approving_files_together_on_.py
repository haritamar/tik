"""import runs: files approved together are saved by the import worker (old#502)

A new table (the run's progress) and three nullable columns on `imports` (a file's place in a
run, cleared as the worker handles it). Nothing the previous release reads: a rollback to it
keeps working (it ignores the table and the columns).

Revision ID: 2d8d59db1bd4
Revises: a93e96dd9b61
Create Date: 2026-12-10 04:33:45.776467

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

# revision identifiers, used by Alembic.
revision: str = "2d8d59db1bd4"
down_revision: str | Sequence[str] | None = "a93e96dd9b61"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "import_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("portfolio_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("created_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.Column("finished_at", tik.db.types.UTCDateTime(), nullable=True),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("saved", sa.Integer(), nullable=False),
        sa.Column("not_saved", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(
            ["portfolio_id"], ["portfolios.id"], name=op.f("fk_import_runs_portfolio_id_portfolios")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_import_runs")),
    )
    with op.batch_alter_table("import_runs", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_import_runs_portfolio_id"), ["portfolio_id"], unique=False
        )

    with op.batch_alter_table("imports", schema=None) as batch_op:
        batch_op.add_column(sa.Column("commit_run_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("commit_seen", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("commit_order", sa.Integer(), nullable=True))
        batch_op.create_index(
            batch_op.f("ix_imports_commit_run_id"), ["commit_run_id"], unique=False
        )


def downgrade() -> None:
    with op.batch_alter_table("imports", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_imports_commit_run_id"))
        batch_op.drop_column("commit_order")
        batch_op.drop_column("commit_seen")
        batch_op.drop_column("commit_run_id")

    with op.batch_alter_table("import_runs", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_import_runs_portfolio_id"))

    op.drop_table("import_runs")
