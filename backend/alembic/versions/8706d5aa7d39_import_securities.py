"""import_securities: which security each name in an import's file was matched to (#240)

Only adds the table. The app writes it at every commit from this release on, and works out what
earlier imports lack when it first reads it (`ingest/stored_matches.py`). The previous release
ignores it: the foreign keys cascade, so a merge or a delete there takes the rows along.

Revision ID: 8706d5aa7d39
Revises: c6f1d8b3a290
Create Date: 2026-12-14 04:07:28.764514

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tik.db.migration_util import add_data_version_triggers

# revision identifiers, used by Alembic.
revision: str = "8706d5aa7d39"
down_revision: str | Sequence[str] | None = "c6f1d8b3a290"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "import_securities",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("import_id", sa.Integer(), nullable=False),
        sa.Column("security_id", sa.Integer(), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("isin", sa.Text(), nullable=True),
        sa.Column("symbol", sa.Text(), nullable=True),
        sa.Column("currency", sa.Text(), nullable=True),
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
            nullable=False,
        ),
        sa.Column(
            "kind",
            sa.Enum(
                "etf",
                "mutual_fund",
                "money_market",
                "stock",
                "bond",
                "crypto",
                "cash",
                name="security_kind",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
        sa.ForeignKeyConstraint(
            ["import_id"],
            ["imports.id"],
            name=op.f("fk_import_securities_import_id_imports"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["security_id"],
            ["securities.id"],
            name=op.f("fk_import_securities_security_id_securities"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_import_securities")),
    )
    with op.batch_alter_table("import_securities", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_import_securities_import_id"), ["import_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_import_securities_security_id"), ["security_id"], unique=False
        )
    add_data_version_triggers("import_securities")


def downgrade() -> None:
    op.drop_table("import_securities")
