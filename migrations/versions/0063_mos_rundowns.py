"""Conduites reçues d'une salle de rédaction (protocole MOS), messages à envoyer, objets annoncés, vidéos attendues ; workflows internes
(boutons « Archiver » et « Restaurer » des fiches)

Revision ID: 0063
Revises: 0062
Create Date: 2026-12-26
"""
import sqlalchemy as sa
from alembic import op

revision = "0063"
down_revision = "0062"
branch_labels = None
depends_on = None


def upgrade() -> None:
    now = dict(server_default=sa.func.now(), nullable=False)
    op.create_table("rundowns", sa.Column("id", sa.Uuid(), primary_key=True), sa.Column("ncs_id", sa.String(128), nullable=False),
                    sa.Column("ro_id", sa.String(128), nullable=False), sa.Column("slug", sa.String(255), nullable=False),
                    sa.Column("channel", sa.String(128)), sa.Column("starts_at", sa.String(40)), sa.Column("duration", sa.String(40)),
                    sa.Column("ready", sa.Boolean(), server_default=sa.false(), nullable=False), sa.Column("stories", sa.JSON(), nullable=False),
                    sa.Column("sent", sa.JSON(), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), **now),
                    sa.Column("updated_at", sa.DateTime(timezone=True), **now), sa.UniqueConstraint("ncs_id", "ro_id", name="uq_rundowns_ncs_ro"))
    op.create_table("mos_queue", sa.Column("id", sa.Integer(), primary_key=True), sa.Column("ncs_id", sa.String(128), nullable=False),
                    sa.Column("port", sa.String(8), nullable=False), sa.Column("body", sa.Text(), nullable=False),
                    sa.Column("created_at", sa.DateTime(timezone=True), **now))
    op.create_index("ix_mos_queue_next", "mos_queue", ["ncs_id", "port", "id"])
    op.create_table("mos_objects", sa.Column("obj_id", sa.String(32), primary_key=True), sa.Column("asset_id", sa.Uuid()),
                    sa.Column("print", sa.String(64), nullable=False))
    op.create_table("mos_placeholders", sa.Column("obj_id", sa.String(32), primary_key=True), sa.Column("ncs_id", sa.String(128), nullable=False),
                    sa.Column("slug", sa.String(255), nullable=False), sa.Column("duration", sa.Float()), sa.Column("description", sa.Text()),
                    sa.Column("created_by", sa.String(128)), sa.Column("asset_id", sa.Uuid(), sa.ForeignKey("assets.id", ondelete="SET NULL")),
                    sa.Column("created_at", sa.DateTime(timezone=True), **now))


    op.create_table("chunked_uploads", sa.Column("id", sa.Uuid(), primary_key=True),
                    sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
                    sa.Column("folder_id", sa.Uuid(), sa.ForeignKey("folders.id", ondelete="CASCADE"), nullable=False),
                    sa.Column("title", sa.String(255), nullable=False), sa.Column("filename", sa.String(255), nullable=False),
                    sa.Column("mime_type", sa.String(255), nullable=False), sa.Column("size_bytes", sa.BigInteger(), nullable=False),
                    sa.Column("part_size", sa.Integer(), nullable=False), sa.Column("s3_id", sa.String(1024), nullable=False),
                    sa.Column("created_at", sa.DateTime(timezone=True), **now))
    op.create_index("ix_chunked_uploads_user_id", "chunked_uploads", ["user_id"])
    op.add_column("workflows", sa.Column("builtin", sa.String(32)))
    op.create_unique_constraint("uq_workflows_builtin", "workflows", ["builtin"])


def downgrade() -> None:
    op.execute("DELETE FROM workflows WHERE builtin IS NOT NULL")
    op.drop_constraint("uq_workflows_builtin", "workflows")
    op.drop_column("workflows", "builtin")
    for name in ("chunked_uploads", "mos_placeholders", "mos_objects", "mos_queue", "rundowns"):
        op.drop_table(name)
