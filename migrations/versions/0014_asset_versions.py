"""versions des médias (originaux remplacés conservés) ; version courante du fichier sur l'asset

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-26
"""
import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Ajouts seulement : chaque asset existant est en version 1 (son original actuel), rien n'est modifié.
    op.add_column("assets", sa.Column("file_version", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("assets", sa.Column("file_version_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("assets", sa.Column("file_version_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True))
    op.add_column("assets", sa.Column("file_version_comment", sa.String(500), nullable=True))
    op.create_table(
        "asset_versions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("storage_key", sa.String(512), nullable=False, unique=True),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("mime_type", sa.String(127), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("comment", sa.String(500), nullable=True),
        sa.Column("replaced_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("asset_id", "number", name="uq_asset_versions_number"),
    )


def downgrade() -> None:
    # Les fichiers des versions archivées restent dans le stockage objet (non supprimés par la migration).
    op.drop_table("asset_versions")
    op.drop_column("assets", "file_version_comment")
    op.drop_column("assets", "file_version_by")
    op.drop_column("assets", "file_version_at")
    op.drop_column("assets", "file_version")
