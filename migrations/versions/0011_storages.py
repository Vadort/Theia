"""stockages SMB/NFS : storages, storage_scans ; emplacement physique des assets ; ingest vers un stockage

Revision ID: 0011
Revises: 0010
Create Date: 2026-11-25
"""
import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nouvelles tables et colonnes nullables seulement : aucune donnée existante modifiée.
    op.create_table(
        "storages",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False, unique=True),
        sa.Column("protocol", sa.String(8), nullable=False),
        sa.Column("host", sa.String(253), nullable=False),
        sa.Column("share", sa.String(255), nullable=False),
        sa.Column("options", sa.JSON(), nullable=False),
        sa.Column("read_only", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("folder_id", sa.Uuid(), sa.ForeignKey("folders.id", ondelete="RESTRICT"), nullable=False, index=True),
        sa.Column("credentials_set", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("scan_interval_minutes", sa.Integer(), nullable=False, server_default="60"),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("state", sa.String(16), nullable=False, server_default="unmounted"),
        sa.Column("state_message", sa.Text(), nullable=True),
        sa.Column("state_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("mounted_revision", sa.Integer(), nullable=True),
        sa.Column("total_bytes", sa.BigInteger(), nullable=True),
        sa.Column("free_bytes", sa.BigInteger(), nullable=True),
        sa.Column("last_scan_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "storage_scans",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("storage_id", sa.Uuid(), sa.ForeignKey("storages.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("status", sa.String(16), nullable=False, index=True),
        sa.Column("trigger", sa.String(16), nullable=False),
        sa.Column("requested_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(), index=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("files_seen", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("added", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("missing", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("restored", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("skipped", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("errors", sa.JSON(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
    )
    with op.batch_alter_table("assets") as b:
        b.add_column(sa.Column("storage_id", sa.Uuid(), nullable=True))
        b.add_column(sa.Column("location_path", sa.String(400), nullable=True))
        b.add_column(sa.Column("location_mtime", sa.Float(), nullable=True))
        b.add_column(sa.Column("missing_since", sa.DateTime(timezone=True), nullable=True))
        b.create_foreign_key("fk_assets_storage_id", "storages", ["storage_id"], ["id"], ondelete="RESTRICT")
        b.create_index("ix_assets_storage_id", ["storage_id"])
        b.create_unique_constraint("uq_assets_storage_location", ["storage_id", "location_path"])
    with op.batch_alter_table("ingest_sources") as b:
        b.add_column(sa.Column("storage_id", sa.Uuid(), nullable=True))
        b.add_column(sa.Column("storage_subdir", sa.String(200), nullable=True))
        b.create_foreign_key("fk_ingest_sources_storage_id", "storages", ["storage_id"], ["id"], ondelete="RESTRICT")
    with op.batch_alter_table("ingest_recordings") as b:
        b.add_column(sa.Column("storage_id", sa.Uuid(), nullable=True))
        b.add_column(sa.Column("storage_subdir", sa.String(200), nullable=True))


def downgrade() -> None:
    # Attention : supprime la configuration des stockages et le lien des assets à leur emplacement physique.
    with op.batch_alter_table("ingest_recordings") as b:
        b.drop_column("storage_subdir")
        b.drop_column("storage_id")
    with op.batch_alter_table("ingest_sources") as b:
        b.drop_constraint("fk_ingest_sources_storage_id", type_="foreignkey")
        b.drop_column("storage_subdir")
        b.drop_column("storage_id")
    with op.batch_alter_table("assets") as b:
        b.drop_constraint("uq_assets_storage_location", type_="unique")
        b.drop_index("ix_assets_storage_id")
        b.drop_constraint("fk_assets_storage_id", type_="foreignkey")
        b.drop_column("missing_since")
        b.drop_column("location_mtime")
        b.drop_column("location_path")
        b.drop_column("storage_id")
    op.drop_table("storage_scans")
    op.drop_table("storages")
