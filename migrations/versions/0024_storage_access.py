"""stockages : droits réellement constatés (lecture/écriture) par le service de montage

Revision ID: 0024
Revises: 0023
Create Date: 2026-11-28
"""
import sqlalchemy as sa
from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Valeur inconnue au départ (non confirmée) : mesurée au prochain passage du service de montage.
    op.add_column("storages", sa.Column("access", sa.String(8)))
    op.add_column("storages", sa.Column("access_checked_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("storages", "access_checked_at")
    op.drop_column("storages", "access")
