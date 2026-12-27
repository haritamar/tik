"""drop users.google_sub and properties.purchase_costs (#560)

What only they hold moves first. A person with only a `google_sub` gets the same account in
`oidc_issuer` and `oidc_sub`, so they still sign in to the same portfolios. The costs of buying a
property typed as one sum become its one undated row in `property_rows`; a sum is there only from a
release before the rows, so it replaces the rows. Without a purchase it counted in nothing, and
goes.
`tik migrate`, which runs this, then derives the rows' transactions (`derive_all_typed_rows`).

Written for both dialects: batch mode rebuilds `users` on SQLite, where the column is in two of the
table's constraints, and issues plain ALTERs on Postgres.

Revision ID: f5c8b2e7a419
Revises: a6e2d9c4b713
Create Date: 2026-12-27 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

revision: str = "f5c8b2e7a419"
down_revision: str | Sequence[str] | None = "a6e2d9c4b713"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GOOGLE = "https://accounts.google.com"
LOCAL_USER = "ck_users_local_user"
OF_A_SUM = (
    "SELECT p.account_id FROM properties p JOIN property_values v ON v.account_id = p.account_id"
    " WHERE p.purchase_costs IS NOT NULL AND v.kind = 'purchase'"
)


def upgrade() -> None:
    op.execute(
        f"UPDATE users SET oidc_issuer = '{GOOGLE}', oidc_sub = google_sub"
        " WHERE google_sub IS NOT NULL AND oidc_sub IS NULL"
    )
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_constraint(op.f(LOCAL_USER), type_="check")
        batch_op.drop_constraint(op.f("uq_users_google_sub"), type_="unique")
        batch_op.drop_column("google_sub")
        batch_op.create_check_constraint(
            op.f(LOCAL_USER), "NOT is_local OR email = 'local@tik.invalid'"
        )

    op.execute(
        f"DELETE FROM property_rows WHERE item = 'purchase_costs' AND account_id IN ({OF_A_SUM})"
    )
    op.execute(
        "INSERT INTO property_rows (account_id, item, amount)"
        " SELECT account_id, 'purchase_costs', purchase_costs FROM properties"
        f" WHERE account_id IN ({OF_A_SUM}) ORDER BY account_id"
    )
    if op.get_bind().dialect.name == "postgresql":
        # The data-version triggers are deferred: fire their pending events now, or Postgres
        # refuses to alter the table in a later migration of the same run.
        op.execute("SET CONSTRAINTS ALL IMMEDIATE")
    op.drop_column("properties", "purchase_costs")


def downgrade() -> None:
    # Empty: the sums are rows now, which the release before this one counts.
    op.add_column("properties", sa.Column("purchase_costs", tik.db.types.Money(), nullable=True))
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_constraint(op.f(LOCAL_USER), type_="check")
        batch_op.add_column(sa.Column("google_sub", sa.String(length=255), nullable=True))
        batch_op.create_unique_constraint(op.f("uq_users_google_sub"), ["google_sub"])
        batch_op.create_check_constraint(
            op.f(LOCAL_USER), "NOT is_local OR (google_sub IS NULL AND email = 'local@tik.invalid')"
        )
    op.execute(f"UPDATE users SET google_sub = oidc_sub WHERE oidc_issuer = '{GOOGLE}'")
