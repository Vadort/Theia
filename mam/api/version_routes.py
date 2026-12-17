"""Édition d'un média depuis sa fiche : titre et versions successives du fichier original.

- `PATCH /assets/{id}` : renommer (titre affiché et recherché ; le nom de fichier reste celui du dépôt).
- `GET /assets/{id}/versions` : historique, de la plus récente (version courante) à la plus ancienne.
- `POST /assets/{id}/versions` : nouvelle version du fichier. L'original actuel est conservé tel quel
  (asset_versions) ; le nouveau devient l'original, puis indexation et dérivés (vignette, proxy, pivot) sont
  refaits. Le téléchargement d'une version passe par `GET /assets/{id}/versions/{n}/original` (mam.api.media_routes).
Droit `edit` sur le dossier pour modifier (403 audité), `read` pour consulter ; médias indexés en place sur un
stockage SMB/NFS : pas de nouvelle version (le fichier appartient au stockage).
"""
import logging
import uuid
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from mam import object_quota
from mam.api.asset_routes import INDEX_QUEUE, _asset_for, _folder_rights
from mam.api.deps import audit_event, get_db, require_scope
from mam.api.uploads import multipart_schema, read_upload_form, upload_body_max
from mam.auth import Principal
from mam.config import get_settings
from mam.mediatypes import resolve
from mam.models import Asset, AssetStatus, AssetVersion, DerivativeStatus, User
from mam.permissions import Right
from mam.queue import TaskQueue, get_queue
from mam.schemas import AssetOut
from mam.storage import S3Storage, StorageError, get_storage

log = logging.getLogger("mam.api.versions")
router = APIRouter(tags=["versions"])
BUSY = (AssetStatus.PENDING, AssetStatus.PROCESSING)


class RenameIn(BaseModel):
    title: str = Field(min_length=1, max_length=255)

    @field_validator("title")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("le titre ne peut pas être vide")
        return v


class VersionOut(BaseModel):
    number: int
    current: bool
    filename: str
    mime_type: str
    size_bytes: int
    created_at: datetime
    created_by: str | None = Field(description="e-mail de la personne qui a déposé cette version (inconnu : null)")
    comment: str | None
    replaced_at: datetime | None = Field(description="date à laquelle une version plus récente l'a remplacée")


class VersionListOut(BaseModel):
    items: list[VersionOut]
    can_add: bool = Field(description="droit edit et original dans le stockage objet de Theia")


@router.patch("/assets/{asset_id}", response_model=AssetOut)
def rename_asset(asset_id: uuid.UUID, body: RenameIn, db: Annotated[Session, Depends(get_db)],
                 principal: Annotated[Principal, Depends(require_scope("edit"))]) -> Asset:
    """Renomme le média (titre). L'index de recherche suit (synchronisation asynchrone)."""
    asset = _asset_for(db, principal, asset_id, Right.EDIT)
    if asset.title == body.title:
        return asset
    old = asset.title
    asset.title = body.title
    db.commit()
    audit_event(db, "asset_renamed", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                old_title=old, new_title=body.title, token_id=str(principal.token.id) if principal.token else None)
    return asset


def _names(db: Session, ids: set) -> dict:
    """Identifiant de connexion de chaque auteur (affiché dans l'historique)."""
    ids = {i for i in ids if i}
    return dict(db.execute(select(User.id, User.username).where(User.id.in_(ids))).all()) if ids else {}


@router.get("/assets/{asset_id}/versions", response_model=VersionListOut)
def list_versions(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                  principal: Annotated[Principal, Depends(require_scope("read"))]) -> VersionListOut:
    """Historique des versions du fichier original d'un média (la plus récente d'abord)."""
    asset = _asset_for(db, principal, asset_id, Right.READ)
    old = list(asset.versions)
    who = _names(db, {asset.file_version_by, *(v.created_by for v in old)})
    items = [VersionOut(number=asset.file_version, current=True, filename=asset.filename, mime_type=asset.mime_type,
                        size_bytes=asset.size_bytes, created_at=asset.file_version_at or asset.created_at,
                        created_by=who.get(asset.file_version_by), comment=asset.file_version_comment, replaced_at=None)]
    items += [VersionOut(number=v.number, current=False, filename=v.filename, mime_type=v.mime_type, size_bytes=v.size_bytes,
                         created_at=v.created_at, created_by=who.get(v.created_by), comment=v.comment,
                         replaced_at=v.replaced_at) for v in old]
    can_add = asset.storage_id is None and Right.EDIT in _folder_rights(db, principal, asset.folder_id) \
        and (principal.token is None or "edit" in (principal.token.scopes or []))
    return VersionListOut(items=items, can_add=can_add)


async def _version_upload(asset_id: uuid.UUID, request: Request, db: Annotated[Session, Depends(get_db)],
                          principal: Annotated[Principal, Depends(require_scope("edit"))]):
    """Droits et état de l'asset vérifiés, PUIS formulaire lu (mam.api.uploads) : rien n'est écrit sur disque pour un
    client non authentifié, sans droit, ou si la version serait refusée."""
    asset = await run_in_threadpool(_asset_for, db, principal, asset_id, Right.EDIT)
    if asset.storage_id is not None:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "média indexé sur un stockage réseau : déposez la nouvelle version sur le stockage")
    if asset.status in BUSY or any(d.status is DerivativeStatus.PROCESSING for d in asset.derivatives):
        raise HTTPException(status.HTTP_409_CONFLICT, "traitement en cours : réessayez quand il sera terminé")
    await run_in_threadpool(db.commit)      # connexion rendue pendant la lecture du fichier (envoi parfois long)
    async with read_upload_form(request, ("comment",)) as form:
        yield principal, asset, form


@router.post("/assets/{asset_id}/versions", response_model=VersionListOut, status_code=status.HTTP_201_CREATED,
             responses={409: {"description": "média en cours de traitement, indexé sur un stockage, ou version concurrente"}},
             max_body_size=upload_body_max(),
             openapi_extra=multipart_schema(["file"], {"comment": {"type": "string", "maxLength": 500}}))
def add_version(asset_id: uuid.UUID, upload: Annotated[tuple, Depends(_version_upload)],
                db: Annotated[Session, Depends(get_db)],
                storage: Annotated[S3Storage, Depends(get_storage)],
                queue: Annotated[TaskQueue, Depends(get_queue)]) -> VersionListOut:
    """Dépose une nouvelle version du fichier : l'original actuel est conservé, le nouveau le remplace."""
    principal, asset, form = upload
    file, comment = form.file, form.text("comment", 500)
    size = file.size or 0
    if size == 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "fichier vide")
    if size > get_settings().max_upload_bytes:
        raise HTTPException(413, "fichier trop volumineux")
    full = object_quota.refusal(db, size)               # espace des médias (MINIO_MAX_SIZE) : refus clair
    if full:
        raise HTTPException(507, full)
    filename = (file.filename or "").strip()[:255]
    if not filename:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "nom de fichier manquant")
    comment = " ".join((comment or "").split())[:500] or None
    mime_type = resolve(file.content_type, filename)
    current = asset.file_version
    key = f"originals/{asset.id}/{uuid.uuid4()}"                 # aucune donnée utilisateur dans la clé
    try:
        storage.put(key, file.file, mime_type)
    except StorageError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "stockage objet indisponible") from exc

    # Une seule nouvelle version à la fois : passage conditionnel de la version courante (quelle que soit la base).
    won = db.execute(update(Asset).where(Asset.id == asset.id, Asset.file_version == current)
                     .values(file_version=current + 1).execution_options(synchronize_session=False)).rowcount
    if won != 1:
        db.rollback()
        _drop(storage, [key])
        raise HTTPException(status.HTTP_409_CONFLICT, "une autre version vient d'être déposée : rechargez la fiche")
    now = datetime.now(timezone.utc)
    db.add(AssetVersion(asset_id=asset.id, number=current, storage_key=asset.storage_key, filename=asset.filename,
                        mime_type=asset.mime_type, size_bytes=asset.size_bytes,
                        created_at=asset.file_version_at or asset.created_at, created_by=asset.file_version_by,
                        comment=asset.file_version_comment, replaced_at=now))
    # Dérivés de l'ancienne version : supprimés (refaits par l'indexation) ; leurs fichiers aussi, après validation.
    stale = [d.storage_key for d in asset.derivatives if not d.uses_original]
    for d in list(asset.derivatives):
        db.delete(d)
    asset.file_version = current + 1
    asset.storage_key, asset.filename, asset.mime_type, asset.size_bytes = key, filename, mime_type, size
    asset.file_version_at, asset.file_version_by, asset.file_version_comment = now, principal.user.id, comment
    asset.status, asset.error, asset.duration_seconds, asset.media_metadata = AssetStatus.PENDING, None, None, None
    try:
        db.commit()
    except Exception:
        db.rollback()
        _drop(storage, [key])
        raise
    _drop(storage, stale)
    try:
        queue.enqueue(INDEX_QUEUE, "index", str(asset.id))
    except Exception:
        log.exception("nouvelle version enregistrée mais retraitement non mis en file (Redis indisponible) : le rattrapage le reprendra", extra={"event": "version_queue_unavailable", "action": "si le message se répète : vérifier le service Redis", "asset_id": str(asset.id)})
    audit_event(db, "asset_version_added", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                version=current + 1, size_bytes=size, token_id=str(principal.token.id) if principal.token else None)
    db.refresh(asset)
    return list_versions(asset.id, db, principal)


def _drop(storage: S3Storage, keys: list[str]) -> None:
    for key in keys:
        try:
            storage.delete(key)
        except StorageError:
            log.warning("fichier d'une version non supprimé du stockage objet (orphelin)", extra={"event": "version_file_orphan", "action": "supprimer l'objet indiqué dans « key » du stockage objet si l'espace est nécessaire", "key": key})
