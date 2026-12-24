"""Marqueurs du lecteur et pièces jointes d'un média, produits par les workflows (briques « Marqueurs » et
« Rapport »).

- Marqueurs : instants (défauts, plans, alertes PSE) affichés sur la timeline de la fiche ; lecture pour lister,
  modification (`edit`) pour supprimer.
- Pièces jointes : fichiers du stockage objet (rapport PDF / HTML…) ; téléchargement avec le droit de lecture
  (toujours en pièce jointe : un HTML n'est jamais affiché dans l'origine de Theia), suppression avec le droit de
  modification.
Droits : ceux du dossier du média (404 s'il n'est pas lisible)."""
import uuid
from datetime import datetime
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from mam.api.asset_routes import _asset_for
from mam.api.deps import audit_event, get_db, require_scope
from mam.api.media_routes import _stream, media_principal
from mam.auth import Principal
from mam.models import AssetAttachment, AssetMarker
from mam.permissions import Right
from mam.storage import S3Storage, StorageError, get_storage

router = APIRouter(tags=["assets"])


class MarkerOut(BaseModel):
    id: uuid.UUID
    tc: float
    duration: float | None
    kind: str
    label: str
    source: str | None
    created_at: datetime | None


class AttachmentOut(BaseModel):
    id: uuid.UUID
    name: str
    mime_type: str
    size_bytes: int
    source: str | None
    created_at: datetime | None


@router.get("/assets/{asset_id}/markers", response_model=list[MarkerOut])
def list_markers(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                 principal: Annotated[Principal, Depends(require_scope("read"))]) -> list[MarkerOut]:
    """Marqueurs du média, dans l'ordre chronologique."""
    asset = _asset_for(db, principal, asset_id, Right.READ)
    rows = db.scalars(select(AssetMarker).where(AssetMarker.asset_id == asset.id).order_by(AssetMarker.tc, AssetMarker.kind))
    return [MarkerOut(id=m.id, tc=m.tc, duration=m.duration, kind=m.kind, label=m.label, source=m.source,
                      created_at=m.created_at) for m in rows]


class TranscriptOut(BaseModel):
    language: str | None
    segments: list[tuple[float, float, str]] = Field(description="[début, fin, texte] ; secondes depuis le début du média")
    outdated: bool = Field(description="faite sur une version précédente du fichier")
    from_parent: bool = Field(description="subclip sans transcription propre : extrait de celle du média d'origine")
    created_at: datetime | None


@router.get("/assets/{asset_id}/transcript", response_model=TranscriptOut | None)
def get_transcript(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                   principal: Annotated[Principal, Depends(require_scope("read"))]) -> dict | None:
    """Transcription minutée du média (brique « Transcription »), ou null."""
    from mam.transcripts import read
    return read(db, _asset_for(db, principal, asset_id, Right.READ))


@router.delete("/assets/{asset_id}/markers", status_code=status.HTTP_204_NO_CONTENT)
def clear_markers(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                  principal: Annotated[Principal, Depends(require_scope("edit"))]) -> Response:
    """Supprime tous les marqueurs du média (droit de modification)."""
    asset = _asset_for(db, principal, asset_id, Right.EDIT)
    n = db.execute(delete(AssetMarker).where(AssetMarker.asset_id == asset.id)).rowcount
    db.commit()
    audit_event(db, "asset_markers_cleared", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                count=n, token_id=str(principal.token.id) if principal.token else None)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/assets/{asset_id}/attachments", response_model=list[AttachmentOut])
def list_attachments(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                     principal: Annotated[Principal, Depends(require_scope("read"))]) -> list[AttachmentOut]:
    """Pièces jointes du média (rapports de workflow…), des plus anciennes aux plus récentes."""
    asset = _asset_for(db, principal, asset_id, Right.READ)
    return [AttachmentOut(id=a.id, name=a.name, mime_type=a.mime_type, size_bytes=a.size_bytes, source=a.source,
                          created_at=a.created_at) for a in asset.attachments]


def _attachment(db: Session, principal: Principal, attachment_id: uuid.UUID, right: Right) -> AssetAttachment:
    att = db.get(AssetAttachment, attachment_id)
    if att is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "pièce jointe introuvable")
    _asset_for(db, principal, att.asset_id, right)
    return att


@router.get("/attachments/{attachment_id}/download", response_class=StreamingResponse)
def download_attachment(attachment_id: uuid.UUID, request: Request, db: Annotated[Session, Depends(get_db)],
                        storage: Annotated[S3Storage, Depends(get_storage)],
                        principal: Annotated[Principal, Depends(media_principal)]) -> StreamingResponse:
    """Télécharge la pièce jointe (en-tête Authorization ou jeton média `access`)."""
    att = _attachment(db, principal, attachment_id, Right.READ)
    name = att.name.rsplit("/", 1)[-1]                     # LUT d'un projet : « LUT/nom.cube »
    ascii_name = name.encode("ascii", "replace").decode().replace('"', "_")
    disposition = f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(name)}'
    return _stream(request, storage, att.storage_key, att.mime_type, disposition, db=db)


@router.delete("/attachments/{attachment_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_attachment(attachment_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                      storage: Annotated[S3Storage, Depends(get_storage)],
                      principal: Annotated[Principal, Depends(require_scope("edit"))]) -> Response:
    """Supprime la pièce jointe (base, puis fichier au mieux)."""
    att = _attachment(db, principal, attachment_id, Right.EDIT)
    key, asset_id, name = att.storage_key, att.asset_id, att.name
    db.delete(att)
    db.commit()
    try:
        storage.delete(key)
    except StorageError:
        pass
    audit_event(db, "asset_attachment_deleted", user_id=str(principal.user.id), target_type="asset", target_id=str(asset_id),
                attachment=name, token_id=str(principal.token.id) if principal.token else None)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
