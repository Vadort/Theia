"""format pivot : paramètres de l'application, dérivé « pivot »

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-25
"""
import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Ajouts seulement : nouvelle valeur d'énumération, nouvelle table, colonnes nullables / avec défaut.
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TYPE derivative_kind ADD VALUE IF NOT EXISTS 'pivot'")
    op.create_table(
        "app_settings",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("value", sa.JSON(), nullable=False),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.add_column("derivatives", sa.Column("profile", sa.String(32), nullable=True))
    op.add_column("derivatives", sa.Column("uses_original", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    # Les dérivés « pivot » doivent être supprimés avant (PostgreSQL ne retire pas une valeur d'énumération).
    op.drop_column("derivatives", "uses_original")
    op.drop_column("derivatives", "profile")
    op.drop_table("app_settings")
