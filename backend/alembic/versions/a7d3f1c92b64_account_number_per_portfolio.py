"""an account number is unique per portfolio, not across all of them

`accounts` had one unique constraint on (institution, external_account_no) across every
portfolio, so a number held in one user's portfolio could not be used in another's: an oracle
for what another user holds, and a way to squat a number. It becomes unique per
(portfolio_id, institution, external_account_no). The new constraint is weaker than the old one,
so no row can break it, and the previous release works on the relaxed schema.

Written for both dialects: batch mode rebuilds the table on SQLite and issues plain ALTERs on
Postgres. The downgrade fails (rightly) if two portfolios now hold the same number.

Revision ID: a7d3f1c92b64
Revises: c4e8a1f7b2d6
Create Date: 2026-12-06 15:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "a7d3f1c92b64"
down_revision: str | Sequence[str] | None = "c4e8a1f7b2d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD = "uq_accounts_institution_external_account_no"
NEW = "uq_accounts_portfolio_id_institution_external_account_no"


def _swap(drop: str, create: str, columns: list[str]) -> None:
    with op.batch_alter_table("accounts") as batch_op:
        batch_op.drop_constraint(op.f(drop), type_="unique")
        batch_op.create_unique_constraint(op.f(create), columns)


def upgrade() -> None:
    _swap(OLD, NEW, ["portfolio_id", "institution", "external_account_no"])


def downgrade() -> None:
    _swap(NEW, OLD, ["institution", "external_account_no"])
