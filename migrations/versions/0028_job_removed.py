"""Jobs retirés de la liste (« Supprimer le job », page Jobs)

Un job est la ligne du dérivé (vignette, proxy, format pivot) : le retirer ne détruit rien (fichier produit conservé),
il disparaît seulement de la page Jobs ; un job en attente est annulé. Une nouvelle demande (relance, régénération,
réindexation) le fait réapparaître.

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-02
"""
import sqlalchemy as sa
from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("derivatives") as b:
        b.add_column(sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("derivatives") as b:
        b.drop_column("removed_at")
