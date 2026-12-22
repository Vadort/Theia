"""Sauvegardes de la base planifiées depuis l'interface

Revision ID: 0047
Revises: 0046
Create Date: 2026-12-22
"""
import sqlalchemy as sa
from alembic import op

revision = "0047"
down_revision = "0046"
branch_labels = None
depends_on = None


def upgrade() -> None:
    at = sa.DateTime(timezone=True)
    op.create_table(
        "db_backups",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.Column("slot", at, nullable=True),
        sa.Column("requested_by", sa.Uuid(), nullable=True),
        sa.Column("destination", sa.String(16), nullable=False),
        sa.Column("destination_id", sa.String(64), nullable=False),
        sa.Column("destination_name", sa.String(255), nullable=False),
        sa.Column("folder", sa.String(500), nullable=False, server_default=""),
        sa.Column("path", sa.Text(), nullable=True),
        sa.Column("size", sa.BigInteger(), nullable=True),
        sa.Column("tables", sa.Integer(), nullable=True),
        sa.Column("sha256", sa.String(64), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_at", at, nullable=True),
        sa.Column("heartbeat_at", at, nullable=True),
        sa.Column("created_at", at, nullable=False, server_default=sa.func.now()),
        sa.Column("started_at", at, nullable=True),
        sa.Column("finished_at", at, nullable=True),
        sa.UniqueConstraint("slot", name="uq_db_backups_slot"),
    )
    op.create_index("ix_db_backups_status", "db_backups", ["status", "created_at"])


def downgrade() -> None:
    op.drop_table("db_backups")
