"""pension track month and mix history: what a commit replaced, for restoring

Revision ID: b5645bb588ca
Revises: b7d3e5a19c42
Create Date: 2026-12-06 02:30:11.818879

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

# revision identifiers, used by Alembic.
revision: str = "b5645bb588ca"
down_revision: str | Sequence[str] | None = "b7d3e5a19c42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "pension_track_mix_history",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("track_id", sa.Integer(), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("side", sa.String(length=3), nullable=False),
        sa.Column("group_code", sa.Integer(), nullable=False),
        sa.Column("code", sa.Integer(), nullable=False),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("group_name", sa.Text(), nullable=True),
        sa.Column("amount_k", tik.db.types.Money(), nullable=True),
        sa.Column("pct", tik.db.types.Money(), nullable=True),
        sa.Column("file_sha256", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("at", tik.db.types.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["track_id"],
            ["pension_tracks.track_id"],
            name=op.f("fk_pension_track_mix_history_track_id_pension_tracks"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_pension_track_mix_history_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pension_track_mix_history")),
    )
    with op.batch_alter_table("pension_track_mix_history", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_pension_track_mix_history_file_sha256"), ["file_sha256"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_pension_track_mix_history_track_id"), ["track_id"], unique=False
        )

    op.create_table(
        "pension_track_month_history",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("track_id", sa.Integer(), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("old_monthly_return_pct", tik.db.types.Money(), nullable=True),
        sa.Column("old_total_assets_m", tik.db.types.Money(), nullable=True),
        sa.Column("old_mgmt_fee_pct", tik.db.types.Money(), nullable=True),
        sa.Column("old_deposit_fee_pct", tik.db.types.Money(), nullable=True),
        sa.Column("old_stock_exposure_m", tik.db.types.Money(), nullable=True),
        sa.Column("old_foreign_exposure_m", tik.db.types.Money(), nullable=True),
        sa.Column("old_fx_exposure_m", tik.db.types.Money(), nullable=True),
        sa.Column("new_monthly_return_pct", tik.db.types.Money(), nullable=True),
        sa.Column("new_total_assets_m", tik.db.types.Money(), nullable=True),
        sa.Column("new_mgmt_fee_pct", tik.db.types.Money(), nullable=True),
        sa.Column("new_deposit_fee_pct", tik.db.types.Money(), nullable=True),
        sa.Column("new_stock_exposure_m", tik.db.types.Money(), nullable=True),
        sa.Column("new_foreign_exposure_m", tik.db.types.Money(), nullable=True),
        sa.Column("new_fx_exposure_m", tik.db.types.Money(), nullable=True),
        sa.Column("file_sha256", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("at", tik.db.types.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["track_id"],
            ["pension_tracks.track_id"],
            name=op.f("fk_pension_track_month_history_track_id_pension_tracks"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_pension_track_month_history_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pension_track_month_history")),
    )
    with op.batch_alter_table("pension_track_month_history", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_pension_track_month_history_file_sha256"), ["file_sha256"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_pension_track_month_history_track_id"), ["track_id"], unique=False
        )

    op.create_table(
        "shared_history_log",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("file_sha256", sa.String(length=64), nullable=False),
        sa.Column("months", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("at", tik.db.types.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_shared_history_log_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_shared_history_log")),
    )
    with op.batch_alter_table("shared_history_log", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_shared_history_log_file_sha256"), ["file_sha256"], unique=False
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("shared_history_log", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_shared_history_log_file_sha256"))

    op.drop_table("shared_history_log")
    with op.batch_alter_table("pension_track_month_history", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_pension_track_month_history_track_id"))
        batch_op.drop_index(batch_op.f("ix_pension_track_month_history_file_sha256"))

    op.drop_table("pension_track_month_history")
    with op.batch_alter_table("pension_track_mix_history", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_pension_track_mix_history_track_id"))
        batch_op.drop_index(batch_op.f("ix_pension_track_mix_history_file_sha256"))

    op.drop_table("pension_track_mix_history")
