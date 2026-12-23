"""Assets : média dont un workflow l'a tiré (anti-boucle, mam.workflows.loops)

Revision ID: 0055
Revises: 0054
Create Date: 2026-12-23
"""
import sqlalchemy as sa
from alembic import op

revision = "0055"
down_revision = "0054"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("assets", sa.Column("origin_id", sa.Uuid()))


def downgrade() -> None:
    op.drop_column("assets", "origin_id")
