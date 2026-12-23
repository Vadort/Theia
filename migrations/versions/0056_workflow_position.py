"""Workflows : ordre de la liste choisi par les utilisateurs (vide : par nom, après les autres)

Revision ID: 0056
Revises: 0055
Create Date: 2026-12-23
"""
import sqlalchemy as sa
from alembic import op

revision = "0056"
down_revision = "0055"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workflows", sa.Column("position", sa.Integer()))


def downgrade() -> None:
    op.drop_column("workflows", "position")
