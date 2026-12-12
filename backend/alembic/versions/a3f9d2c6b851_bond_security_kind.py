"""a bond security kind (#36)

`securities.kind` also takes "bond". No row changes, and in this release nothing writes the value
(expand, then contract: what sets it lands in a later release), so the previous release works on
the new schema. Were a bond stored anyway and the release rolled back, the previous release
couldn't load that security until it is set back to the ETF default
(`UPDATE securities SET kind = 'etf' WHERE kind = 'bond'`; the next refresh re-derives it).

Written for both dialects: batch mode rebuilds the table on SQLite and issues plain ALTERs on
Postgres.

Revision ID: a3f9d2c6b851
Revises: b4e81c2d7a39
Create Date: 2026-12-11 12:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "a3f9d2c6b851"
down_revision: str | Sequence[str] | None = "b4e81c2d7a39"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NAME = "ck_securities_security_kind"
# Frozen: this migration must not change if the live enum changes later.
OLD = "kind IN ('etf', 'mutual_fund', 'money_market', 'stock', 'crypto', 'cash')"
NEW = "kind IN ('etf', 'mutual_fund', 'money_market', 'stock', 'bond', 'crypto', 'cash')"


def _swap(condition: str) -> None:
    with op.batch_alter_table("securities") as batch_op:
        batch_op.drop_constraint(op.f(NAME), type_="check")
        batch_op.create_check_constraint(op.f(NAME), condition)


def upgrade() -> None:
    _swap(NEW)


def downgrade() -> None:
    # The old constraint can't hold the value: a bond goes back to the default a TASE number
    # gets (ETF), which the next refresh derives again.
    op.execute("UPDATE securities SET kind = 'etf' WHERE kind = 'bond'")
    if op.get_bind().dialect.name == "postgresql":
        # The data-version trigger (old#530) is deferred: fire its pending events now, or Postgres
        # refuses to alter a table with pending trigger events.
        op.execute("SET CONSTRAINTS ALL IMMEDIATE")
    _swap(OLD)
