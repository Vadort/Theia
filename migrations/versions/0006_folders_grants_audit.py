"""folders, folder grants, audit events

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-24
"""
import uuid

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

DEFAULT_FOLDER_NAME = "Médias"  # = mam.permissions.DEFAULT_FOLDER_NAME


def upgrade() -> None:
    op.create_table(
        "folders",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("parent_id", sa.Uuid(), sa.ForeignKey("folders.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("path", sa.String(2048), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("parent_id", "name", name="uq_folders_parent_name"),
    )
    op.create_index("ix_folders_parent_id", "folders", ["parent_id"])
    op.create_index("ix_folders_path", "folders", ["path"])
    op.create_index("uq_folders_root_name", "folders", ["name"], unique=True,
                    postgresql_where=sa.text("parent_id IS NULL"), sqlite_where=sa.text("parent_id IS NULL"))

    role = sa.Enum("reader", "contributor", "editor", "manager", "none", name="folder_role")
    op.create_table(
        "folder_grants",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("folder_id", sa.Uuid(), sa.ForeignKey("folders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("role", role, nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("folder_id", "user_id", name="uq_folder_grants_folder_user"),
    )
    op.create_index("ix_folder_grants_folder_id", "folder_grants", ["folder_id"])
    op.create_index("ix_folder_grants_user_id", "folder_grants", ["user_id"])

    op.create_table(
        "audit_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), nullable=True),
        sa.Column("actor_token_id", sa.Uuid(), nullable=True),
        sa.Column("ip", sa.String(64), nullable=True),
        sa.Column("target_type", sa.String(32), nullable=True),
        sa.Column("target_id", sa.String(64), nullable=True),
        sa.Column("details", sa.JSON(), nullable=True),
    )
    op.create_index("ix_audit_events_created_at", "audit_events", ["created_at"])
    op.create_index("ix_audit_events_action", "audit_events", ["action"])
    op.create_index("ix_audit_events_actor_user_id", "audit_events", ["actor_user_id"])

    # Dossier par défaut ; les assets existants y sont rattachés.
    root = uuid.uuid4()
    op.execute(f"INSERT INTO folders (id, parent_id, name, path) VALUES ('{root}', NULL, '{DEFAULT_FOLDER_NAME}', '/{root}/')")
    op.add_column("assets", sa.Column("folder_id", sa.Uuid(), nullable=True))
    op.create_foreign_key("fk_assets_folder_id", "assets", "folders", ["folder_id"], ["id"], ondelete="RESTRICT")
    op.create_index("ix_assets_folder_id", "assets", ["folder_id"])
    op.execute(f"UPDATE assets SET folder_id = '{root}' WHERE folder_id IS NULL")

    op.add_column("api_tokens", sa.Column("root_folder_id", sa.Uuid(), nullable=True))
    op.create_foreign_key("fk_api_tokens_root_folder_id", "api_tokens", "folders", ["root_folder_id"], ["id"],
                          ondelete="CASCADE")


def downgrade() -> None:
    op.drop_constraint("fk_api_tokens_root_folder_id", "api_tokens", type_="foreignkey")
    op.drop_column("api_tokens", "root_folder_id")
    op.drop_index("ix_assets_folder_id", "assets")
    op.drop_constraint("fk_assets_folder_id", "assets", type_="foreignkey")
    op.drop_column("assets", "folder_id")
    op.drop_table("audit_events")
    op.drop_table("folder_grants")
    sa.Enum(name="folder_role").drop(op.get_bind(), checkfirst=True)
    op.drop_table("folders")
