"""Subclips : extraits virtuels [IN, OUT[ d'un asset vidéo, enregistrés sans fichier ni réencodage.

- L'aperçu d'un subclip lit le proxy de l'asset parent entre ses deux points (interface).
- Seul un « Send to » du subclip (POST /assets/{id}/sends avec `subclip_id`, même fonction que pour le média entier)
  produit un fichier physique du segment, sur le stockage de playout (mam.send).

Droits, vérifiés ici : ceux du dossier de l'asset parent — lecture pour lister, modification (`edit`) pour créer,
modifier ou supprimer. Asset non lisible : 404 ; lecture seule : 403 audité.
Anti-doublon : un même segment (mêmes IN et OUT, à la milliseconde) n'existe qu'une fois par asset (409 `duplicate`)."""
import logging
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from mam.api.asset_routes import _asset_for
from mam import subclips
from mam.api.deps import audit_event, get_db, require_scope
from mam.api.ingest_routes import field_error
from mam.auth import Principal
from mam.models import Asset, Subclip
from mam.permissions import Right
from mam.queue import TaskQueue, get_queue
from mam.storage import S3Storage, StorageError, get_storage

log = logging.getLogger(__name__)
router = APIRouter(tags=["subclips"])
MIN_DURATION = 0.04          # une image à 25 i/s
MAX_PER_ASSET = 500


class SubclipIn(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    tc_in: float = Field(ge=0, description="point d'entrée, en secondes depuis le début du média")
    tc_out: float = Field(gt=0, description="point de sortie (exclu), en secondes")


class SubclipPatch(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=255)
    tc_in: float | None = Field(None, ge=0)
    tc_out: float | None = Field(None, gt=0)


class SubclipOut(BaseModel):
    id: uuid.UUID
    asset_id: uuid.UUID
    title: str
    tc_in: float
    tc_out: float
    duration: float
    created_at: datetime | None
    updated_at: datetime | None
    child_id: uuid.UUID | None = Field(None, description="média enfant du subclip (fiche, proxy, vignette et métadonnées propres)")


def _out(c: Subclip, child_id: uuid.UUID | None = None) -> SubclipOut:
    return SubclipOut(child_id=child_id, id=c.id, asset_id=c.asset_id, title=c.title, tc_in=c.tc_in, tc_out=c.tc_out,
                      duration=round(c.tc_out - c.tc_in, 3), created_at=c.created_at, updated_at=c.updated_at)


def check_range(asset: Asset, tc_in: float, tc_out: float) -> tuple[float, float]:
    """Segment valide pour cet asset (vidéo, IN < OUT, au moins une image, dans la durée connue). 422 sinon."""
    if (asset.media_metadata or {}).get("detected_kind") != "video":
        raise field_error(["asset"], "les subclips concernent les vidéos indexées")
    tc_in, tc_out = round(tc_in, 3), round(tc_out, 3)
    if tc_out - tc_in < MIN_DURATION:
        raise field_error(["tc_out"], "le point de sortie doit suivre le point d'entrée d'au moins une image")
    if asset.duration_seconds and tc_out > round(asset.duration_seconds, 3) + 0.001:
        raise field_error(["tc_out"], f"le point de sortie dépasse la durée du média ({asset.duration_seconds:.3f} s)")
    return tc_in, tc_out


def _duplicate(db: Session, asset_id: uuid.UUID, tc_in: float, tc_out: float, ignore: uuid.UUID | None = None) -> None:
    q = select(Subclip).where(Subclip.asset_id == asset_id, Subclip.tc_in == tc_in, Subclip.tc_out == tc_out)
    if ignore is not None:
        q = q.where(Subclip.id != ignore)
    other = db.scalar(q.limit(1))
    if other is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "duplicate", "subclip_id": str(other.id),
                                                       "message": f"ce segment existe déjà : « {other.title} »"})


def subclip_for(db: Session, principal: Principal, subclip_id: uuid.UUID, right: Right) -> tuple[Subclip, Asset]:
    """Subclip et asset parent, droits du dossier du parent vérifiés (404 si le parent n'est pas lisible)."""
    clip = db.get(Subclip, subclip_id)
    if clip is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "subclip introuvable")
    return clip, _asset_for(db, principal, clip.asset_id, right)


@router.get("/assets/{asset_id}/subclips", response_model=list[SubclipOut])
def list_subclips(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                  principal: Annotated[Principal, Depends(require_scope("read"))]) -> list[SubclipOut]:
    """Subclips de l'asset, dans l'ordre du point d'entrée."""
    asset = _asset_for(db, principal, asset_id, Right.READ)
    return [_out(c, child) for c, child in db.execute(
        select(Subclip, Asset.id).outerjoin(Asset, Asset.subclip_id == Subclip.id).where(Subclip.asset_id == asset.id)
        .order_by(Subclip.tc_in, Subclip.tc_out))]


@router.post("/assets/{asset_id}/subclips", response_model=SubclipOut, status_code=status.HTTP_201_CREATED,
             responses={409: {"description": "segment déjà enregistré pour cet asset (code duplicate)"}})
def create_subclip(asset_id: uuid.UUID, body: SubclipIn, db: Annotated[Session, Depends(get_db)],
                   queue: Annotated[TaskQueue, Depends(get_queue)],
                   principal: Annotated[Principal, Depends(require_scope("edit"))]) -> SubclipOut:
    """Crée un subclip et son média enfant (fiche, proxy et vignette propres ; original partagé). Droit de modification du
    dossier de l'asset."""
    asset = _asset_for(db, principal, asset_id, Right.EDIT)
    if asset.subclip_id:
        raise field_error(["asset"], "ce média est déjà un subclip : créez le nouveau depuis le média d'origine")
    tc_in, tc_out = check_range(asset, body.tc_in, body.tc_out)
    _duplicate(db, asset.id, tc_in, tc_out)
    count = len(db.scalars(select(Subclip.id).where(Subclip.asset_id == asset.id)).all())
    if count >= MAX_PER_ASSET:
        raise field_error(["asset"], f"{MAX_PER_ASSET} subclips au plus par média")
    clip = Subclip(asset_id=asset.id, title=body.title.strip(), tc_in=tc_in, tc_out=tc_out, created_by=principal.user.id)
    db.add(clip)
    db.flush()
    child_id = subclips.create_child(db, asset, clip).id
    db.commit()
    db.refresh(clip)
    subclips.enqueue(queue, [child_id])
    audit_event(db, "subclip_created", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                subclip_id=str(clip.id), tc_in=tc_in, tc_out=tc_out,
                token_id=str(principal.token.id) if principal.token else None)
    return _out(clip, child_id)


@router.patch("/subclips/{subclip_id}", response_model=SubclipOut,
              responses={409: {"description": "segment déjà enregistré pour cet asset (code duplicate)"}})
def update_subclip(subclip_id: uuid.UUID, body: SubclipPatch, db: Annotated[Session, Depends(get_db)],
                   queue: Annotated[TaskQueue, Depends(get_queue)],
                   principal: Annotated[Principal, Depends(require_scope("edit"))]) -> SubclipOut:
    """Renomme le subclip ou déplace ses points. Les envois déjà demandés gardent le segment d'origine."""
    clip, asset = subclip_for(db, principal, subclip_id, Right.EDIT)
    tc_in, tc_out = check_range(asset, clip.tc_in if body.tc_in is None else body.tc_in,
                                clip.tc_out if body.tc_out is None else body.tc_out)
    _duplicate(db, asset.id, tc_in, tc_out, ignore=clip.id)
    moved = (clip.tc_in, clip.tc_out) != (tc_in, tc_out)
    clip.tc_in, clip.tc_out = tc_in, tc_out
    if body.title is not None:
        clip.title = body.title.strip()
    child = subclips.refresh_child(db, asset, clip)
    child.title, child_id = clip.title, child.id
    db.commit()
    db.refresh(clip)
    if moved:
        subclips.enqueue(queue, [child_id])
    audit_event(db, "subclip_updated", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                subclip_id=str(clip.id), tc_in=tc_in, tc_out=tc_out)
    return _out(clip, child_id)


@router.delete("/subclips/{subclip_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_subclip(subclip_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                   storage: Annotated[S3Storage, Depends(get_storage)],
                   principal: Annotated[Principal, Depends(require_scope("edit"))]) -> Response:
    """Supprime le subclip et son média enfant (proxy, vignette) ; l'original est conservé. Les envois existants et les fichiers livrés sont conservés."""
    clip, asset = subclip_for(db, principal, subclip_id, Right.EDIT)
    child = db.scalar(select(Asset).where(Asset.subclip_id == clip.id))
    keys = subclips.delete_child(db, child) if child is not None else []
    if child is None:
        db.delete(clip)
    db.commit()
    for key in keys:
        try:
            storage.delete(key)
        except StorageError:
            log.warning("fichier d'un subclip supprimé resté dans le stockage objet", extra={"event": "storage_orphans", "orphans": [key]})
    audit_event(db, "subclip_deleted", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                subclip_id=str(subclip_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)
