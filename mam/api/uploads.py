"""Lecture des dépôts de fichiers (multipart) APRÈS l'authentification, et taille des corps bornée.

FastAPI lit le corps d'une requête (multipart écrit sur disque au-delà de 1 Mo, JSON en mémoire) AVANT d'exécuter les
dépendances d'authentification quand la route déclare des paramètres `File` / `Form` / corps JSON : un client anonyme
pouvait ainsi faire écrire des fichiers de taille quelconque sur le disque de l'hôte avant de recevoir son 401.

- Toutes les routes : corps limité à BODY_MAX (`FastAPI(max_body_size=…)`, mam.api.main), envoi en flux compris.
- Dépôts (`POST /assets`, `POST /assets/{id}/versions`) : limite propre (UPLOAD_BODY_MAX) ; le formulaire est lu dans
  une dépendance qui dépend elle-même de l'authentification (et, pour une version, des droits sur l'asset) : rien
  n'est lu ni écrit pour un client non authentifié ou sans droit.
"""
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from fastapi import HTTPException, Request
from starlette.datastructures import FormData
from starlette.datastructures import UploadFile as StarletteUploadFile

from mam.config import get_settings

BODY_MAX = 2 * 1024 * 1024                    # JSON et formulaires ordinaires (le plus gros JSON légitime : ~100 Ko)
MULTIPART_OVERHEAD = 1024 * 1024              # en-têtes multipart et champs texte d'un dépôt


def upload_body_max() -> int:
    """Taille maximale du corps d'un dépôt (lue au démarrage : MAX_UPLOAD_BYTES + marge multipart)."""
    return get_settings().max_upload_bytes + MULTIPART_OVERHEAD


@dataclass
class UploadForm:
    file: StarletteUploadFile
    fields: FormData

    def text(self, name: str, max_length: int, required: bool = False) -> str | None:
        value = self.fields.get(name)
        if isinstance(value, StarletteUploadFile):
            raise HTTPException(422, [{"loc": ["body", name], "type": "string_type", "msg": "texte attendu"}])
        value = (value or "").strip()
        if required and not value:
            raise HTTPException(422, [{"loc": ["body", name], "type": "missing", "msg": "champ obligatoire"}])
        if len(value) > max_length:
            raise HTTPException(422, [{"loc": ["body", name], "type": "string_too_long",
                                       "msg": f"{max_length} caractères au plus"}])
        return value or None


@asynccontextmanager
async def read_upload_form(request: Request, fields: tuple[str, ...]) -> AsyncIterator[UploadForm]:
    """Formulaire d'un dépôt : un seul fichier (`file`) et les champs texte attendus. À appeler depuis une dépendance
    qui a déjà authentifié la requête. Les fichiers temporaires sont fermés (supprimés) après la réponse."""
    form = await request.form(max_files=1, max_fields=len(fields) + 8)   # champs en trop : ignorés, comme avant
    try:
        file = form.get("file")
        if not isinstance(file, StarletteUploadFile):
            raise HTTPException(422, [{"loc": ["body", "file"], "type": "missing", "msg": "fichier obligatoire"}])
        yield UploadForm(file, form)
    finally:
        await form.close()


def multipart_schema(required: list[str], properties: dict) -> dict:
    """Description OpenAPI du corps multipart (les paramètres File/Form ne sont plus déclarés dans la signature)."""
    return {"requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
        "type": "object", "required": required,
        "properties": {"file": {"type": "string", "format": "binary", "description": "fichier du média"}, **properties}}}}}}
