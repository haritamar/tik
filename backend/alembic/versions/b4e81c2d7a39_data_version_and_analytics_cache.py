"""a data version on Postgres, and the analytics cache table (old#528)

Two new tables: `data_version` (one row; on Postgres, triggers on every table the figures read
bump it once per committed transaction, from any process; unused on SQLite) and
`analytics_cache` (the stored analytics responses). Expand-only: the previous release ignores
both, and the triggers only write `data_version`, which it doesn't read. The tables are listed
here by name, not read from the models, so this revision stays what it was when written.

Revision ID: b4e81c2d7a39
Revises: 2d8d59db1bd4
Create Date: 2026-12-11 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types
from tik.db.migration_util import (
    CREATE_DATA_VERSION_FUNCTION,
    DATA_VERSION_FUNCTION,
    add_data_version_triggers,
    drop_data_version_triggers,
)

# revision identifiers, used by Alembic.
revision: str = "b4e81c2d7a39"
down_revision: str | Sequence[str] | None = "2d8d59db1bd4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Every table at this revision whose writes move the data version (the others are the ones
# `DATA_VERSION_EXCLUDED` names).
COUNTED_TABLES = (
    "portfolios", "accounts", "securities", "fund_metadata", "security_classifications",
    "portfolio_tags", "security_tags", "imports", "import_runs", "security_claims",
    "security_pair_answers", "security_claim_sources", "transactions", "staged_transactions",
    "holdings_snapshots", "cash_snapshots", "quiet_periods", "statement_changes", "prices",
    "price_files", "fund_exposure", "fund_yahoo_mix", "fund_fees", "pension_tracks",
    "pension_track_months", "pension_track_month_history", "pension_track_mix",
    "pension_track_mix_history", "shared_history_log", "security_splits", "fx_rates", "cpi",
    "action_mappings", "marketdata_fetches",
)  # fmt: skip


def upgrade() -> None:
    op.create_table(
        "data_version",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("value", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("id = 1", name=op.f("ck_data_version_single_row")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_data_version")),
    )
    op.execute("INSERT INTO data_version (id, value) VALUES (1, 0)")
    op.create_table(
        "analytics_cache",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("portfolio_id", sa.Integer(), nullable=False),
        sa.Column("endpoint", sa.String(length=40), nullable=False),
        sa.Column("params", sa.Text(), nullable=False),
        sa.Column("data_version", sa.String(length=64), nullable=False),
        sa.Column("today", sa.String(length=32), nullable=False),
        sa.Column("code_version", sa.String(length=64), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("computed_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["portfolio_id"],
            ["portfolios.id"],
            name=op.f("fk_analytics_cache_portfolio_id_portfolios"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_analytics_cache")),
        sa.UniqueConstraint(
            "portfolio_id",
            "endpoint",
            "params",
            name=op.f("uq_analytics_cache_portfolio_id_endpoint_params"),
        ),
    )
    with op.batch_alter_table("analytics_cache", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_analytics_cache_portfolio_id"), ["portfolio_id"], unique=False
        )

    if op.get_context().dialect.name == "postgresql":
        op.execute(CREATE_DATA_VERSION_FUNCTION)
        for table in COUNTED_TABLES:
            add_data_version_triggers(table)


def downgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        for table in COUNTED_TABLES:
            for statement in drop_data_version_triggers(table):
                op.execute(statement)
        op.execute(f"DROP FUNCTION IF EXISTS {DATA_VERSION_FUNCTION}()")
    with op.batch_alter_table("analytics_cache", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_analytics_cache_portfolio_id"))
    op.drop_table("analytics_cache")
    op.drop_table("data_version")
