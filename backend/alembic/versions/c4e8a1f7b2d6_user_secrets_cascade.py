"""user secrets go with their user

`user_secrets.user_id` now cascades on delete: deleting a user takes their saved keys with them.
Nothing deletes users today. No data changes; a release that doesn't know the cascade only
never deletes a user, so the previous release is compatible.

Written for both dialects: batch mode rebuilds the table on SQLite and issues plain ALTERs on
Postgres.

Revision ID: c4e8a1f7b2d6
Revises: 1f37de578880
Create Date: 2026-12-06 12:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "c4e8a1f7b2d6"
down_revision: str | Sequence[str] | None = "1f37de578880"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FK = "fk_user_secrets_user_id_users"


def _recreate(ondelete: str | None) -> None:
    with op.batch_alter_table("user_secrets") as batch_op:
        batch_op.drop_constraint(op.f(FK), type_="foreignkey")
        batch_op.create_foreign_key(op.f(FK), "users", ["user_id"], ["id"], ondelete=ondelete)


def upgrade() -> None:
    _recreate("CASCADE")


def downgrade() -> None:
    _recreate(None)
