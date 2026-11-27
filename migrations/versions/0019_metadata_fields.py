"""métadonnées descriptives : schéma configurable (champs TV standards fournis) et valeurs par asset

Revision ID: 0019
Revises: 0018
Create Date: 2026-11-27
"""
import uuid

import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

# Copie figée de mam.metadata_fields.BUILTIN (une migration ne dépend pas du code applicatif courant).
BUILTIN = (
    ("description", "Description", "textarea", "Résumé du contenu : sujet, intervenants, séquences."),
    ("tags", "Mots-clés", "tags", "Mots-clés de recherche, séparés par des virgules."),
    ("programme", "Émission", "text", "Émission ou programme de destination (ex. JT 20h)."),
    ("author", "Journaliste / auteur", "text", "Journaliste, réalisateur ou auteur du sujet."),
    ("shot_date", "Date de tournage", "date", None),
    ("location", "Lieu de tournage", "text", "Ville, lieu ou adresse."),
    ("rights", "Droits / copyright", "text", "Ayant droit, conditions de diffusion, date de fin de droits."),
)


def upgrade() -> None:
    # Ajouts seulement : nouvelle table, nouvelle colonne nullable ; aucune donnée existante modifiée.
    table = op.create_table(
        "metadata_fields",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("key", sa.String(40), nullable=False, unique=True),
        sa.Column("label", sa.String(80), nullable=False),
        sa.Column("type", sa.String(16), nullable=False),
        sa.Column("choices", sa.JSON(), nullable=True),
        sa.Column("required", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("builtin", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("active", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("help", sa.String(200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.bulk_insert(table, [{"id": uuid.uuid4(), "key": k, "label": label, "type": t, "help": hlp, "required": False,
                            "builtin": True, "active": True, "position": i} for i, (k, label, t, hlp) in enumerate(BUILTIN)])
    op.add_column("assets", sa.Column("fields", sa.JSON(), nullable=True))


def downgrade() -> None:
    # Retire les valeurs saisies dans ces champs : à ne faire qu'après sauvegarde (pg_dump).
    op.drop_column("assets", "fields")
    op.drop_table("metadata_fields")
