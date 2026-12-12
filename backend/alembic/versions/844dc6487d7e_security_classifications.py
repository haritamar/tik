"""security classifications: the owner's class, region, style and manager for a security

Revision ID: 844dc6487d7e
Revises: ae04eae1c6a8
Create Date: 2026-11-28 13:35:16.918992

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types
from tik.db.migration_util import sqlite_only

# revision identifiers, used by Alembic.
revision: str = "844dc6487d7e"
down_revision: str | Sequence[str] | None = "ae04eae1c6a8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


@sqlite_only
def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "security_classifications",
        sa.Column("security_id", sa.Integer(), nullable=False),
        sa.Column(
            "asset_class",
            sa.Enum(
                "stocks",
                "bonds",
                "money_market",
                "cash",
                "crypto",
                "commodities",
                "real_estate",
                "unclassified",
                name="asset_class",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
        sa.Column(
            "region",
            sa.Enum(
                "israel",
                "north_america",
                "europe",
                "asia_pacific",
                "emerging",
                "global",
                "abroad",
                "none",
                "unclassified",
                name="region",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
        sa.Column(
            "style",
            sa.Enum(
                "broad",
                "sector",
                "size",
                "single_stock",
                "government",
                "corporate",
                "mixed_bonds",
                "leveraged",
                "none",
                "unclassified",
                name="style",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
        sa.Column("guaranteed", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("manager", sa.String(length=100), nullable=True),
        sa.Column("updated_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["security_id"],
            ["securities.id"],
            name=op.f("fk_security_classifications_security_id_securities"),
        ),
        sa.PrimaryKeyConstraint("security_id", name=op.f("pk_security_classifications")),
    )


@sqlite_only
def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("security_classifications")
