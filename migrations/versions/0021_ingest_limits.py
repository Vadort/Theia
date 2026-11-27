"""ingest : plus de limite de taille par défaut, durée maximale portée à 12 h

Les sources créées avec les anciennes valeurs par défaut (4 h, 4 Gio) reçoivent les nouvelles : aucune limite de
taille (max_bytes NULL), 12 h. Une limite choisie explicitement (autre valeur) est conservée.

Revision ID: 0021
Revises: 0020
Create Date: 2026-11-27
"""
import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

OLD_BYTES, OLD_SECONDS, NEW_SECONDS = 4 * 1024 ** 3, 4 * 3600, 12 * 3600


def upgrade() -> None:
    op.alter_column("ingest_sources", "max_bytes", existing_type=sa.BigInteger(), nullable=True)
    op.execute(f"UPDATE ingest_sources SET max_bytes = NULL WHERE max_bytes = {OLD_BYTES}")
    op.execute(f"UPDATE ingest_sources SET max_duration_seconds = {NEW_SECONDS} WHERE max_duration_seconds = {OLD_SECONDS}")


def downgrade() -> None:
    # Retour aux anciens plafonds (4 h, 4 Gio) : une limite plus grande est ramenée au plafond.
    op.execute(f"UPDATE ingest_sources SET max_bytes = {OLD_BYTES} WHERE max_bytes IS NULL OR max_bytes > {OLD_BYTES}")
    op.execute(f"UPDATE ingest_sources SET max_duration_seconds = {OLD_SECONDS} WHERE max_duration_seconds > {OLD_SECONDS}")
    op.alter_column("ingest_sources", "max_bytes", existing_type=sa.BigInteger(), nullable=False)
