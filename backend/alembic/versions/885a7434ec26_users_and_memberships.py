"""users and memberships

Revision ID: 885a7434ec26
Revises: f3a8c5d71e92
Create Date: 2026-11-15 02:05:37.284595

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import sqlite_only

revision: str = "885a7434ec26"
down_revision: str | Sequence[str] | None = "f3a8c5d71e92"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen values: this migration must not change if the live enums or constant change later.
LOCAL_USER_EMAIL = "local@tik.invalid"


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=32)


@sqlite_only
def upgrade() -> None:
    users = op.create_table(
        "users",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("google_sub", sa.String(length=255), nullable=True),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("locale", _enum("locale", "he", "en"), nullable=False),
        sa.Column("is_local", sa.Boolean(), nullable=False),
        sa.CheckConstraint(
            f"NOT is_local OR (google_sub IS NULL AND email = '{LOCAL_USER_EMAIL}')",
            name=op.f("ck_users_local_user"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
        sa.UniqueConstraint("email", name=op.f("uq_users_email")),
        sa.UniqueConstraint("google_sub", name=op.f("uq_users_google_sub")),
    )
    op.create_table(
        "memberships",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("role", _enum("role", "manage", "view"), nullable=False),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["owners.id"], name=op.f("fk_memberships_owner_id_owners")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_memberships_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memberships")),
        sa.UniqueConstraint("user_id", "owner_id", name=op.f("uq_memberships_user_id_owner_id")),
    )
    with op.batch_alter_table("memberships", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_memberships_owner_id"), ["owner_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_memberships_user_id"), ["user_id"], unique=False)

    # A portfolio's name is unique among a user's portfolios, checked in code: a database-wide
    # constraint would reveal another user's portfolio name.
    with op.batch_alter_table("owners", schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f("uq_owners_name"), type_="unique")

    # The local built-in user: a manager of every portfolio, with no membership rows.
    op.bulk_insert(
        users,
        [{"email": LOCAL_USER_EMAIL, "name": "local", "locale": "he", "is_local": True}],
    )


@sqlite_only
def downgrade() -> None:
    # Fails if two portfolios share a name, which only several users' databases can have.
    with op.batch_alter_table("owners", schema=None) as batch_op:
        batch_op.create_unique_constraint(batch_op.f("uq_owners_name"), ["name"])

    with op.batch_alter_table("memberships", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_memberships_user_id"))
        batch_op.drop_index(batch_op.f("ix_memberships_owner_id"))

    op.drop_table("memberships")
    op.drop_table("users")
