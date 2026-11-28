"""« Send to » : envoi forcé du format pivot (« Envoyer quand même ») après un échec

Revision ID: 0025
Revises: 0024
Create Date: 2026-11-28
"""
import sqlalchemy as sa
from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("send_jobs", sa.Column("kind", sa.String(8), nullable=False, server_default="pad"))
    op.add_column("send_jobs", sa.Column("forced_from", sa.Uuid()))


def downgrade() -> None:
    op.drop_column("send_jobs", "forced_from")
    op.drop_column("send_jobs", "kind")
