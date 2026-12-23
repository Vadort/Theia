"""Empreintes des fichiers originaux, recontrôlées régulièrement (mam.fixity)

Revision ID: 0053
Revises: 0052
Create Date: 2026-12-23
"""
import sqlalchemy as sa
from alembic import op

revision = "0053"
down_revision = "0052"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "file_checks",
        sa.Column("storage_key", sa.String(512), primary_key=True),
        sa.Column("sha256", sa.String(64)),
        sa.Column("size_bytes", sa.BigInteger()),
        sa.Column("signature", sa.String(200)),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("accepted", sa.Boolean(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True)),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.Column("found_at", sa.DateTime(timezone=True)),
        sa.Column("retry_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_file_checks_state", "file_checks", ["state"])
    op.create_index("ix_file_checks_checked_at", "file_checks", ["checked_at"])


def downgrade() -> None:
    op.drop_table("file_checks")
