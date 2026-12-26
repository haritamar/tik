"""suggestions about securities: that one is a bond, or has no ticker (#492)

Only widens: `security_suggestions.field` also takes `kind` and `no_ticker`. No row changes, and in
this release nothing writes them (expand, then contract), so the previous release works on the new
schema: it can't load a suggestion of a field it doesn't know, so the next release takes them, and
can go back to this one, which reads them.

Written for both dialects: batch mode rebuilds the table on SQLite and issues plain ALTERs on
Postgres.

Revision ID: f1d6a3b8c952
Revises: c4e81f0a7b25
Create Date: 2026-12-26 23:30:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "f1d6a3b8c952"
down_revision: str | Sequence[str] | None = "c4e81f0a7b25"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen: this migration must not change if the live enum changes later.
FIELDS = (
    "'ticker', 'currency', 'price', 'split', 'fee', 'equity', 'fx', 'bonds', 'asset_class', "
    "'region', 'style', 'manager'"
)
NEW = "'kind', 'no_ticker'"
CHECK = "ck_security_suggestions_suggestion_field"


def _fields(values: str) -> None:
    with op.batch_alter_table("security_suggestions") as batch_op:
        batch_op.drop_constraint(op.f(CHECK), type_="check")
        batch_op.create_check_constraint(op.f(CHECK), f"field IN ({values})")


def upgrade() -> None:
    _fields(f"{FIELDS}, {NEW}")


def downgrade() -> None:
    # Lossy by necessity: the old constraint can't hold these suggestions. What accepting one
    # entered stays. (SQLite doesn't cascade during a migration.)
    of_these = f"SELECT id FROM security_suggestions WHERE field IN ({NEW})"
    for table in ("security_suggestion_senders", "security_suggestion_links"):
        op.execute(f"DELETE FROM {table} WHERE suggestion_id IN ({of_these})")
    op.execute(f"DELETE FROM security_suggestions WHERE field IN ({NEW})")
    _fields(FIELDS)
