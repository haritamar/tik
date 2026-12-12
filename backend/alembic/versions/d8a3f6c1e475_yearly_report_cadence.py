"""a yearly report cadence (old#417)

`accounts.report_cadence` also takes "yearly". No row changes: an account that follows its source
keeps NULL, and a managers' insurance policy is told from its reports when read
(`tik.reconcile.cadence`), so only a person's own choice ever stores the value. The previous
release (after a rollback) works on the new schema, unless someone chose yearly meanwhile: it
can't load that account, so the pages of its portfolio fail until the row is set back to NULL
(`UPDATE accounts SET report_cadence = NULL WHERE report_cadence = 'yearly'`).

Written for both dialects: batch mode rebuilds the table on SQLite and issues plain ALTERs on
Postgres.

Revision ID: d8a3f6c1e475
Revises: 4318dcbf6885
Create Date: 2026-12-08 18:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "d8a3f6c1e475"
down_revision: str | Sequence[str] | None = "4318dcbf6885"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NAME = "ck_accounts_report_cadence"
# Frozen: this migration must not change if the live enum changes later.
OLD = "report_cadence IN ('monthly', 'quarterly', 'on_fetch')"
NEW = "report_cadence IN ('monthly', 'quarterly', 'yearly', 'on_fetch')"


def _swap(condition: str) -> None:
    with op.batch_alter_table("accounts") as batch_op:
        batch_op.drop_constraint(op.f(NAME), type_="check")
        batch_op.create_check_constraint(op.f(NAME), condition)


def upgrade() -> None:
    _swap(NEW)


def downgrade() -> None:
    # The old constraint can't hold the value: the account follows its source again.
    op.execute("UPDATE accounts SET report_cadence = NULL WHERE report_cadence = 'yearly'")
    _swap(OLD)
