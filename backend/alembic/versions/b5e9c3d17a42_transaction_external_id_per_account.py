"""a transaction's external id is unique per account, not across all of them (old#339)

`transactions` had one unique constraint on external_id (a Kraken txid, an IBKR transaction id)
across every portfolio, so one such account couldn't be imported into two portfolios, and the
refusal told whoever held the file that tik has its trades. It becomes unique per (account_id,
external_id). The new constraint is weaker than the old one, so no row can break it, and the
previous release works on the relaxed schema. After a rollback, though, its check across all
accounts refuses further imports (and a rebuild) of an account already in two portfolios, until
the newer release is back.

Written for both dialects: batch mode rebuilds the table on SQLite and issues plain ALTERs on
Postgres. The downgrade refuses if two accounts now hold the same id, before touching the table
(a batch that fails midway leaves its temporary table behind on SQLite).

Revision ID: b5e9c3d17a42
Revises: dd3ed22a7e58
Create Date: 2026-12-07 03:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b5e9c3d17a42"
down_revision: str | Sequence[str] | None = "dd3ed22a7e58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD = "uq_transactions_external_id"
NEW = "uq_transactions_account_id_external_id"


def _swap(drop: str, create: str, columns: list[str]) -> None:
    with op.batch_alter_table("transactions") as batch_op:
        batch_op.drop_constraint(op.f(drop), type_="unique")
        batch_op.create_unique_constraint(op.f(create), columns)


def upgrade() -> None:
    _swap(OLD, NEW, ["account_id", "external_id"])


def downgrade() -> None:
    repeated = op.get_bind().execute(
        sa.text(
            "SELECT 1 FROM transactions WHERE external_id IS NOT NULL "
            "GROUP BY external_id HAVING COUNT(*) > 1 LIMIT 1"
        )
    )
    if repeated.first() is not None:
        raise RuntimeError("two accounts hold the same transaction ids: can't downgrade")
    _swap(NEW, OLD, ["external_id"])
