"""État des stockages SMB/NFS par nœud (Docker Swarm à plusieurs nœuds)

Ajout seulement : table storage_node_states (un état par stockage et par service de montage). L'état global de
`storages` reste écrit par le service de montage principal : une installation à un nœud est inchangée.
Retour arrière : table supprimée (états recalculés par les services de montage ; aucune donnée perdue).

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-04
"""
import sqlalchemy as sa
from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "storage_node_states",
        sa.Column("storage_id", sa.Uuid(), sa.ForeignKey("storages.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("node", sa.String(128), primary_key=True),
        sa.Column("role", sa.String(32), server_default="all", nullable=False),
        sa.Column("primary", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("state", sa.String(16), server_default="unmounted", nullable=False),
        sa.Column("state_message", sa.Text(), nullable=True),
        sa.Column("state_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("mounted_revision", sa.Integer(), nullable=True),
        sa.Column("total_bytes", sa.BigInteger(), nullable=True),
        sa.Column("free_bytes", sa.BigInteger(), nullable=True),
        sa.Column("access", sa.String(8), nullable=True),
        sa.Column("access_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("storage_node_states")
