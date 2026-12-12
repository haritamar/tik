"""security claims: what a report says about a security others hold too, for an admin (old#335)

Two new tables, nothing existing changes. Their foreign keys cascade, so the previous release
(after a rollback) can still merge two securities. Plain create_table and create_index: runs as is
on SQLite and Postgres.

Revision ID: d63fbaa77048
Revises: f389809cd99c
Create Date: 2026-12-08 06:36:49.645645

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import tik.db.types

# revision identifiers, used by Alembic.
revision: str = "d63fbaa77048"
down_revision: str | Sequence[str] | None = "f389809cd99c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "security_claims",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("security_id", sa.Integer(), nullable=False),
        sa.Column(
            "field",
            sa.Enum(
                "isin",
                "symbol",
                "currency",
                name="claim_field",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("value", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "pending",
                "kept",
                "accepted",
                name="claim_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("created_at", tik.db.types.UTCDateTime(), nullable=False),
        sa.Column("answered_at", tik.db.types.UTCDateTime(), nullable=True),
        sa.Column(
            "price_unit",
            sa.Enum(
                "agorot",
                "major",
                "crypto",
                name="price_unit",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
        sa.Column("replaced_value", sa.String(length=64), nullable=True),
        sa.Column(
            "replaced_source",
            sa.Enum(
                "report",
                "manual",
                name="currency_source",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
        sa.Column(
            "replaced_unit",
            sa.Enum(
                "agorot",
                "major",
                "crypto",
                name="replaced_unit",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
        sa.Column("newest_security", sa.Integer(), nullable=True),
        sa.Column("final", sa.Boolean(), server_default="0", nullable=False),
        sa.ForeignKeyConstraint(
            ["security_id"],
            ["securities.id"],
            name=op.f("fk_security_claims_security_id_securities"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_security_claims")),
        sa.UniqueConstraint(
            "security_id", "field", "value", name=op.f("uq_security_claims_security_id_field_value")
        ),
    )
    op.create_table(
        "security_claim_sources",
        sa.Column("claim_id", sa.Integer(), nullable=False),
        sa.Column("import_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["claim_id"],
            ["security_claims.id"],
            name=op.f("fk_security_claim_sources_claim_id_security_claims"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["import_id"],
            ["imports.id"],
            name=op.f("fk_security_claim_sources_import_id_imports"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("claim_id", "import_id", name=op.f("pk_security_claim_sources")),
    )
    op.create_index(
        op.f("ix_security_claim_sources_import_id"),
        "security_claim_sources",
        ["import_id"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_security_claim_sources_import_id"), table_name="security_claim_sources")

    op.drop_table("security_claim_sources")
    op.drop_table("security_claims")
