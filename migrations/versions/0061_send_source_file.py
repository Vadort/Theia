"""Send to : fichier produit par un workflow (au lieu de l'original du média)

Les briques « Send to » déjà enregistrées gardent leur comportement : « l'original », écrit dans leur réglage.

Revision ID: 0061
Revises: 0060
Create Date: 2026-12-25
"""
import sqlalchemy as sa
from alembic import op

revision = "0061"
down_revision = "0060"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("send_jobs", sa.Column("source_file", sa.JSON()))
    workflows = sa.table("workflows", sa.column("id", sa.Uuid()), sa.column("graph", sa.JSON()))
    db = op.get_bind()
    for wid, graph in db.execute(sa.select(workflows.c.id, workflows.c.graph)).all():
        changed = False
        for node in (graph or {}).get("nodes") or []:
            if node.get("brick") == "send.to" and not (node.get("params") or {}).get("source"):
                node["params"] = {**(node.get("params") or {}), "source": "original"}
                changed = True
        if changed:
            db.execute(sa.update(workflows).where(workflows.c.id == wid).values(graph=graph))


def downgrade() -> None:
    op.drop_column("send_jobs", "source_file")
