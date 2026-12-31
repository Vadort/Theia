"""Édition d'un média depuis sa fiche : titre et versions successives du fichier original.

- `PATCH /assets/{id}` : renommer (titre affiché et recherché ; le nom de fichier reste celui du dépôt).
- `GET /assets/{id}/versions` : historique, de la plus récente (version courante) à la plus ancienne.
- `GET /assets/{id}/history` : qui a fait quoi sur le média (journal d'audit et jobs de workflow lancés dessus).
- `POST /assets/{id}/versions` : nouvelle version du fichier. L'original actuel est conservé tel quel
  (asset_versions) ; le nouveau devient l'original, puis indexation et dérivés (vignette, proxy, pivot) sont
  refaits. Le téléchargement d'une version passe par `GET /assets/{id}/versions/{n}/original` (mam.api.media_routes).
Droit `edit` sur le dossier pour modifier (403 audité), `read` pour consulter ; médias indexés en place sur un
stockage SMB/NFS : pas de nouvelle version (le fichier appartient au stockage).
"""
import logging
import uuid
from datetime import datetime, timezone
from typing import Any
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from mam import object_quota
from mam.api.asset_routes import INDEX_QUEUE, _asset_for, _folder_rights
from mam.api.deps import audit_event, get_db, not_archived, require_scope
from mam.api.uploads import multipart_schema, read_upload_form, upload_body_max
from mam.auth import Principal
from mam.config import get_settings
from mam.mediatypes import resolve
from mam.models import (Asset, AssetStatus, AssetVersion, AuditEvent, DerivativeStatus, Folder, Storage, User, Workflow,
                        WorkflowRun)
from mam.permissions import Right
from mam.queue import TaskQueue, get_queue
from mam.schemas import AssetOut
from mam.storage import S3Storage, StorageError, get_storage
from mam.storage_refs import archived_reason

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


# Actions affichées dans l'historique d'un média : seules ces clés des détails d'audit sont renvoyées (jamais de
# valeur de métadonnée, jamais de jeton).
HISTORY_ACTIONS = ("asset_uploaded", "asset_renamed", "asset_moved", "asset_metadata_updated", "asset_fields_updated",
                   "asset_version_added", "asset_retried", "asset_pivot_requested", "asset_downloaded",
                   "job_retried", "job_deleted", "derivative_regenerated",
                   "asset_send_requested", "asset_send_retried", "asset_send_forced_pivot", "send_deleted",
                   "subclip_created", "subclip_updated", "subclip_deleted",
                   "asset_markers_cleared", "asset_attachment_deleted", "asset_linked", "asset_lut_added", "asset_unlinked", "workflow_report_downloaded")
HISTORY_KEYS = {"kind", "version", "old_title", "new_title", "items", "keys", "profile", "count", "attachment",
                "tc_in", "tc_out", "replaced", "cancelled", "previous_status", "overwrite", "queued", "size_bytes",
                "send_filename", "agent"}
HISTORY_MAX = 100


class HistoryUser(BaseModel):
    id: uuid.UUID
    username: str


class HistoryItem(BaseModel):
    at: datetime
    action: str = Field(description="action d'audit, ou « workflow_run » pour un job de workflow sur ce média")
    user: HistoryUser | None = Field(description="auteur ; null : action automatique ou compte supprimé")
    via_token: bool = Field(False, description="faite avec un token d'API")
    details: dict[str, Any] = Field(default_factory=dict)


class HistoryOut(BaseModel):
    items: list[HistoryItem]
    next_before: datetime | None = Field(description="à repasser dans `before` pour la page suivante ; null : fin")


@router.get("/assets/{asset_id}/history", response_model=HistoryOut)
def asset_history(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                  principal: Annotated[Principal, Depends(require_scope("read"))],
                  limit: int = 50, before: datetime | None = None) -> HistoryOut:
    """Historique d'un média, le plus récent d'abord : actions des utilisateurs (dépôt, renommage, déplacement,
    métadonnées, relance ou régénération d'un proxy, Send to, subclips, téléchargement…) et jobs de workflow lancés
    sur ce média, manuellement ou par un déclencheur. Droit `read`. Les noms des dossiers que le compte ne peut pas
    lire ne sont pas renvoyés ; les valeurs des métadonnées ne sont jamais journalisées."""
    asset = _asset_for(db, principal, asset_id, Right.READ)
    limit = max(1, min(int(limit), HISTORY_MAX))
    audits = select(AuditEvent).where(AuditEvent.target_type == "asset", AuditEvent.target_id == str(asset.id),
                                      AuditEvent.outcome == "success", AuditEvent.action.in_(HISTORY_ACTIONS))
    runs = select(WorkflowRun, Workflow.name).join(Workflow, Workflow.id == WorkflowRun.workflow_id) \
        .where(WorkflowRun.asset_id == asset.id)
    if before is not None:
        audits = audits.where(AuditEvent.created_at < before)
        runs = runs.where(WorkflowRun.created_at < before)
    events = db.scalars(audits.order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(limit + 1)).all()
    run_rows = db.execute(runs.order_by(WorkflowRun.created_at.desc()).limit(limit + 1)).all()

    rows: list[tuple[datetime, str, uuid.UUID | None, bool, dict]] = []
    folder_ids, storage_ids = set(), set()
    for e in events:
        raw = e.details or {}
        details = {k: v for k, v in raw.items() if k in HISTORY_KEYS}
        for key in ("from_folder", "to_folder"):
            if raw.get(key):
                details[key] = raw[key]
                folder_ids.add(raw[key])
        if raw.get("storage_id"):
            details["storage_id"] = raw["storage_id"]
            storage_ids.add(raw["storage_id"])
        rows.append((e.created_at, e.action, e.actor_user_id, e.actor_token_id is not None, details))
    for run, name in run_rows:
        rows.append((run.created_at, "workflow_run", run.started_by, False,
                     {"workflow": name, "workflow_id": str(run.workflow_id), "run_id": str(run.id),
                      "status": run.status, "manual": run.triggered_by == "manual",
                      "subclip": run.subclip_title}))
    rows.sort(key=lambda r: _aware(r[0]), reverse=True)
    more = len(rows) > limit
    rows = rows[:limit]

    names = _names(db, {r[2] for r in rows})
    folders = {}
    for fid in folder_ids:
        try:
            folder = db.get(Folder, uuid.UUID(str(fid)))
        except ValueError:
            continue
        if folder is not None and Right.READ in _folder_rights(db, principal, folder.id):
            folders[str(fid)] = folder.name
    storages = {str(i): n for i, n in db.execute(select(Storage.id, Storage.name).where(
        Storage.id.in_([uuid.UUID(str(x)) for x in storage_ids]))).all()} if storage_ids else {}
    items = []
    for at, action, user_id, via_token, details in rows:
        for key in ("from_folder", "to_folder"):
            if key in details:
                fid = details.pop(key)
                if fid in folders:
                    details[f"{key}_name"] = folders[fid]
        if "storage_id" in details:
            sid = details.pop("storage_id")
            if sid in storages:
                details["storage"] = storages[sid]
        user = HistoryUser(id=user_id, username=names[user_id]) if user_id in names else None
        items.append(HistoryItem(at=at, action=action, user=user, via_token=via_token, details=details))
    return HistoryOut(items=items, next_before=items[-1].at if more and items else None)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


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
    can_add = asset.subclip_id is None and asset.storage_id is None and archived_reason(asset) is None and Right.EDIT in _folder_rights(db, principal, asset.folder_id) \
        and (principal.token is None or "edit" in (principal.token.scopes or []))
    return VersionListOut(items=items, can_add=can_add)


async def _version_upload(asset_id: uuid.UUID, request: Request, db: Annotated[Session, Depends(get_db)],
                          principal: Annotated[Principal, Depends(require_scope("edit"))]):
    """Droits et état de l'asset vérifiés, PUIS formulaire lu (mam.api.uploads) : rien n'est écrit sur disque pour un
    client non authentifié, sans droit, ou si la version serait refusée."""
    asset = await run_in_threadpool(_asset_for, db, principal, asset_id, Right.EDIT)
    if asset.subclip_id is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "subclip : déposez la nouvelle version sur le média d'origine")
    if asset.storage_id is not None:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "média indexé sur un stockage réseau : déposez la nouvelle version sur le stockage")
    not_archived(asset)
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
    # Ligne verrouillée par le passage ci-dessus : l'original a pu être archivé (brique « Archiver ») pendant l'envoi.
    db.refresh(asset)
    if asset.archive or asset.storage_id is not None:
        db.rollback()
        _drop(storage, [key])
        raise HTTPException(status.HTTP_409_CONFLICT, "l'original vient d'être archivé : restaurez-le avant de déposer une version")
    now = datetime.now(timezone.utc)
    db.add(AssetVersion(asset_id=asset.id, number=current, storage_key=asset.storage_key, filename=asset.filename,
                        mime_type=asset.mime_type, size_bytes=asset.size_bytes,
                        created_at=asset.file_version_at or asset.created_at, created_by=asset.file_version_by,
                        comment=asset.file_version_comment, replaced_at=now))
    # Dérivés de l'ancienne version : supprimés (refaits par l'indexation) ; leurs fichiers aussi, après validation.
    stale = [d.storage_key for d in asset.derivatives if not d.uses_original]
    for d in list(asset.derivatives):
        db.delete(d)
    asset.file_version, asset.restored_at = current + 1, None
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
