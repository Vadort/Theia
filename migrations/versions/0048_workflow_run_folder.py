"""Dossier du média gardé sur les exécutions de workflow (droits après la suppression du média)

Revision ID: 0048
Revises: 0047
Create Date: 2026-12-22
"""
import uuid

import sqlalchemy as sa
from alembic import op

revision = "0048"
down_revision = "0047"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workflow_runs", sa.Column("folder_id", sa.Uuid(), nullable=True))
    runs = sa.table("workflow_runs", sa.column("folder_id", sa.Uuid()), sa.column("asset_id", sa.Uuid()))
    assets = sa.table("assets", sa.column("id", sa.Uuid()), sa.column("folder_id", sa.Uuid()))
    folder = sa.select(assets.c.folder_id).where(assets.c.id == runs.c.asset_id).scalar_subquery()
    # Exécutions déjà sans média : rien ne dit si le média a été supprimé, donc administrateurs seulement.
    op.execute(runs.update().values(folder_id=sa.func.coalesce(folder, sa.literal(uuid.UUID(int=0), sa.Uuid()))))


def downgrade() -> None:
    op.drop_column("workflow_runs", "folder_id")
