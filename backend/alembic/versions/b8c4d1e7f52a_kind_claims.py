"""a report's claim that a shared security is a bond (#61)

`security_claims.field` also takes "kind", and one nullable column, `settled_by`: the currency
claim a kind was accepted with. No row changes, and nothing writes the value in this release (a new
value goes in a release before anything writes it, AGENTS.md, "Migrations"), so the release after it
can be rolled back to this one, which reads, answers and undoes such claims.

Written for both dialects: batch mode rebuilds the table on SQLite and issues plain ALTERs on
Postgres.

Revision ID: b8c4d1e7f52a
Revises: e6b3d9f2a714
Create Date: 2026-12-13 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b8c4d1e7f52a"
down_revision: str | Sequence[str] | None = "e6b3d9f2a714"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NAME = "ck_security_claims_claim_field"
# Frozen: this migration must not change if the live enum changes later.
OLD = "field IN ('isin', 'symbol', 'currency')"
NEW = "field IN ('isin', 'symbol', 'currency', 'kind')"


def upgrade() -> None:
    with op.batch_alter_table("security_claims") as batch_op:
        batch_op.drop_constraint(op.f(NAME), type_="check")
        batch_op.create_check_constraint(op.f(NAME), NEW)
        batch_op.add_column(sa.Column("settled_by", sa.Integer(), nullable=True))


def downgrade() -> None:
    # The old constraint can't hold them: the questions and answers about a kind are dropped (a
    # security that became a bond stays one).
    op.execute(
        "DELETE FROM security_claim_sources WHERE claim_id IN "
        "(SELECT id FROM security_claims WHERE field = 'kind')"
    )
    op.execute("DELETE FROM security_claims WHERE field = 'kind'")
    if op.get_bind().dialect.name == "postgresql":
        # The data-version trigger (old#530) is deferred: fire its pending events now, or Postgres
        # refuses to alter a table with pending trigger events.
        op.execute("SET CONSTRAINTS ALL IMMEDIATE")
    with op.batch_alter_table("security_claims") as batch_op:
        batch_op.drop_column("settled_by")
        batch_op.drop_constraint(op.f(NAME), type_="check")
        batch_op.create_check_constraint(op.f(NAME), OLD)
