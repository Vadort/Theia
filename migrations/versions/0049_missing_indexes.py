"""Index manquants : suppression d'exécutions, de subclips et de médias sans relire des tables entières

Revision ID: 0049
Revises: 0048
Create Date: 2026-12-22
"""
import sqlalchemy as sa
from alembic import op

revision = "0049"
down_revision = "0048"
branch_labels = None
depends_on = None

# Colonnes « ON DELETE SET NULL » : sans index, PostgreSQL relit toute la table pour chaque ligne supprimée en face.
COLUMNS = (("workflow_media_jobs", "step_id"), ("workflow_runs", "subclip_id"), ("send_jobs", "subclip_id"),
           ("asset_attachments", "run_id"), ("workflow_watch_files", "run_id"), ("workflow_watch_files", "asset_id"))


def upgrade() -> None:
    for table, column in COLUMNS:
        op.create_index(f"ix_{table}_{column}", table, [column])
    # Fichiers de travail à nettoyer : quelques lignes parmi des milliers déjà nettoyées.
    op.create_index("ix_workflow_media_jobs_to_clean", "workflow_media_jobs", ["created_at", "id"],
                    postgresql_where=sa.text("NOT cleaned"), sqlite_where=sa.text("NOT cleaned"))


def downgrade() -> None:
    op.drop_index("ix_workflow_media_jobs_to_clean", table_name="workflow_media_jobs")
    for table, column in reversed(COLUMNS):
        op.drop_index(f"ix_{table}_{column}", table_name=table)
