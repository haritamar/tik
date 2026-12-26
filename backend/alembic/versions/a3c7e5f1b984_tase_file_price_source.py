"""tase_file: a bond's closing prices downloaded by hand from TASE's site (#37)

Only widens: `prices.source` also takes `tase_file`. No row changes, and in this release nothing
writes the value (expand, then contract), so the previous release works on the new schema: it can't
load a price with a source it doesn't know, so the next release writes them, and can go back to this
one, which reads them.

Written for both dialects: batch mode rebuilds the table on SQLite and issues plain ALTERs on
Postgres.

Revision ID: a3c7e5f1b984
Revises: c7e1a4d8b326
Create Date: 2026-12-26 12:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "a3c7e5f1b984"
down_revision: str | Sequence[str] | None = "c7e1a4d8b326"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen: this migration must not change if the live enum changes later.
SOURCES = (
    "'yfinance', 'funder', 'gsheet', 'holdings_report', 'transaction', 'manual', "
    "'other_listing', 'maya_file'"
)
CHECK = "ck_prices_price_source"


def _sources(values: str) -> None:
    with op.batch_alter_table("prices") as batch_op:
        batch_op.drop_constraint(op.f(CHECK), type_="check")
        batch_op.create_check_constraint(op.f(CHECK), f"source IN ({values})")


def upgrade() -> None:
    _sources(f"{SOURCES}, 'tase_file'")


def downgrade() -> None:
    # Lossy by necessity: the old constraint can't hold these prices. The files stay in the raw
    # store; import them again after upgrading.
    op.execute("DELETE FROM prices WHERE source = 'tase_file'")
    if op.get_bind().dialect.name == "postgresql":
        # The data-version triggers are deferred: fire their pending events now, or Postgres
        # refuses to alter a table with pending trigger events.
        op.execute("SET CONSTRAINTS ALL IMMEDIATE")
    _sources(SOURCES)
