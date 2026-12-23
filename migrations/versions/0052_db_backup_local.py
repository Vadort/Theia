"""Sauvegarde locale de la base, en plus d'une autre destination : un créneau peut avoir une sauvegarde par destination

Revision ID: 0052
Revises: 0051
Create Date: 2026-12-23
"""
from alembic import op

revision = "0052"
down_revision = "0051"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("uq_db_backups_slot", "db_backups", type_="unique")
    op.create_unique_constraint("uq_db_backups_slot", "db_backups", ["slot", "destination"])


def downgrade() -> None:
    # Fichiers locaux laissés sur le disque ; sans cela, deux lignes du même créneau empêcheraient l'ancienne contrainte.
    op.execute("DELETE FROM db_backups WHERE destination = 'local'")
    op.drop_constraint("uq_db_backups_slot", "db_backups", type_="unique")
    op.create_unique_constraint("uq_db_backups_slot", "db_backups", ["slot"])
