"""a user's account at any OpenID Connect provider (#58)

Two nullable columns on `users`: `oidc_issuer` and `oidc_sub`, unique together. Every row with a
`google_sub` gets Google's issuer and the same subject. `google_sub` stays, and the app writes it in
step, for the previous release; a row that release adds has only a `google_sub`, and the app fills
in the new columns at that person's next sign-in.

Written for both dialects: plain ADD COLUMN and CREATE INDEX, with no table rebuild (on SQLite one
would lose the CHECK on the local user). The new CHECK comes with its column, the only way SQLite
adds one to an existing table. The downgrade drops it by name in batch mode, since a later revision
(`f5c8b2e7a419`) rebuilds the table, which leaves the CHECK the table's and not the column's.

Revision ID: e6b3d9f2a714
Revises: a4d7e9c2b615
Create Date: 2026-12-13 08:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e6b3d9f2a714"
down_revision: str | Sequence[str] | None = "a4d7e9c2b615"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "uq_users_oidc_identity"


def upgrade() -> None:
    op.add_column("users", sa.Column("oidc_issuer", sa.String(255), nullable=True))
    op.execute(
        "ALTER TABLE users ADD COLUMN oidc_sub VARCHAR(255) "
        "CONSTRAINT ck_users_oidc_identity CHECK ("
        "(oidc_issuer IS NULL) = (oidc_sub IS NULL) AND (NOT is_local OR oidc_sub IS NULL))"
    )
    op.execute(
        "UPDATE users SET oidc_issuer = 'https://accounts.google.com', oidc_sub = google_sub "
        "WHERE google_sub IS NOT NULL"
    )
    op.create_index(INDEX, "users", ["oidc_issuer", "oidc_sub"], unique=True)


def downgrade() -> None:
    op.drop_index(INDEX, table_name="users")
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_constraint(op.f("ck_users_oidc_identity"), type_="check")
        batch_op.drop_column("oidc_sub")
        batch_op.drop_column("oidc_issuer")
