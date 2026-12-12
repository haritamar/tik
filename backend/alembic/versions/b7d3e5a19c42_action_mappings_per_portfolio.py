"""action mappings per portfolio

A user's choice made while confirming an import used to be a global row, applied to every
portfolio's imports (and a choice that overrode a seed row mutated it in place). Now seed rows
(`is_seed`) have no portfolio and apply everywhere; every other row belongs to one portfolio.

Existing data: every non-seed row, including a former seed a user overrode, applied to all
portfolios until now. To keep every portfolio's numbers identical, each is copied to every
existing portfolio (one row per portfolio, same type and priority) and the global row is deleted.
A seed row a user overrode was mutated in place, so the original seed is gone; `tik migrate`'s
seed sync recreates it as a seed after this upgrade, and the per-portfolio copies (priority 10)
outrank it, which classifies exactly as before. With no portfolio yet the user rows are dropped:
there is nothing for them to apply to.

Written for both dialects: batch mode rebuilds the table on SQLite and issues plain ALTERs on
Postgres.

Revision ID: b7d3e5a19c42
Revises: f2a427a4b509
Create Date: 2026-12-06 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7d3e5a19c42"
down_revision: str | Sequence[str] | None = "f2a427a4b509"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The unique constraint's name; Postgres cut it to 63 characters (with a hash) when the baseline
# created it, SQLite kept it whole.
LONG_UNIQUE = "uq_action_mappings_institution_raw_action_description_regex_condition"
PG_UNIQUE = "uq_action_mappings_institution_raw_action_description_r_c260"
CHECK = "ck_action_mappings_seed_scope"
FK = "fk_action_mappings_portfolio_id_portfolios"
KEY = ("institution", "raw_action", "description_regex", "condition")


def old_unique() -> str:
    return PG_UNIQUE if op.get_context().dialect.name == "postgresql" else LONG_UNIQUE


def upgrade() -> None:
    with op.batch_alter_table("action_mappings") as batch_op:
        batch_op.add_column(sa.Column("portfolio_id", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            op.f(FK), "portfolios", ["portfolio_id"], ["id"], ondelete="CASCADE"
        )
        batch_op.drop_constraint(op.f(old_unique()), type_="unique")
    op.execute(
        "INSERT INTO action_mappings (institution, raw_action, description_regex, condition,"
        " normalized_type, priority, is_seed, portfolio_id)"
        " SELECT m.institution, m.raw_action, m.description_regex, m.condition,"
        " m.normalized_type, m.priority, m.is_seed, p.id"
        " FROM action_mappings m CROSS JOIN portfolios p"
        " WHERE NOT m.is_seed AND m.portfolio_id IS NULL"
    )
    op.execute("DELETE FROM action_mappings WHERE NOT is_seed AND portfolio_id IS NULL")
    with op.batch_alter_table("action_mappings") as batch_op:
        batch_op.create_check_constraint(
            op.f(CHECK),
            "(is_seed AND portfolio_id IS NULL) OR (NOT is_seed AND portfolio_id IS NOT NULL)",
        )
    for name, columns, where in (
        ("uq_action_mappings_seed_key", KEY, "portfolio_id IS NULL"),
        ("uq_action_mappings_portfolio_key", ("portfolio_id", *KEY), "portfolio_id IS NOT NULL"),
    ):
        op.create_index(
            name,
            "action_mappings",
            list(columns),
            unique=True,
            sqlite_where=sa.text(where),
            postgresql_where=sa.text(where),
        )


def downgrade() -> None:
    op.drop_index("uq_action_mappings_portfolio_key", table_name="action_mappings")
    op.drop_index("uq_action_mappings_seed_key", table_name="action_mappings")
    # Back to global rows: one per key (the lowest id), and a seed a user row overrides goes,
    # as the override once mutated it.
    op.execute(
        "DELETE FROM action_mappings WHERE portfolio_id IS NOT NULL AND id NOT IN"
        " (SELECT MIN(id) FROM action_mappings WHERE portfolio_id IS NOT NULL"
        " GROUP BY institution, raw_action, description_regex, condition)"
    )
    op.execute(
        "DELETE FROM action_mappings WHERE portfolio_id IS NULL AND EXISTS"
        " (SELECT 1 FROM action_mappings u WHERE u.portfolio_id IS NOT NULL"
        " AND u.institution = action_mappings.institution"
        " AND u.raw_action = action_mappings.raw_action"
        " AND u.description_regex = action_mappings.description_regex"
        " AND u.condition = action_mappings.condition)"
    )
    with op.batch_alter_table("action_mappings") as batch_op:
        batch_op.drop_constraint(op.f(CHECK), type_="check")
        batch_op.drop_constraint(op.f(FK), type_="foreignkey")
        batch_op.drop_column("portfolio_id")
        batch_op.create_unique_constraint(op.f(old_unique()), list(KEY))
