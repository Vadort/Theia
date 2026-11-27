"""« Send to » : envoi d'un média vers un stockage de playout (étiquette `ply`, SMB ou NFS monté en écriture).

Droits, vérifiés ici (jamais seulement dans l'interface) :
- lecture du média (le droit qui permet déjà de télécharger l'original) ;
- dépôt (`upload`) dans le dossier rattaché au stockage de playout : c'est ce dossier qui définit qui peut envoyer
  vers ce stockage. Les administrateurs peuvent tout envoyer.
Un token d'API doit avoir la permission `upload`.

Anti-écrasement : un nom déjà présent sur la destination est refusé (409, code `exists`) avec un nom libre proposé,
sauf confirmation explicite (`overwrite: true`). Un envoi identique déjà en attente ou en cours n'est pas dupliqué
(409, code `duplicate`)."""
import logging
import os
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from mam.api.asset_routes import _asset_for, _deny, _folder_rights
from mam.api.deps import audit_event, get_db, require_scope
from mam.api.ingest_routes import field_error
from mam.api.storage_routes import require_mount
from mam.auth import Principal
from mam.config import get_settings
from mam.models import Asset, SendJob, Storage
from mam.permissions import Right
from mam.queue import TaskQueue, get_queue
from mam.send import ACTIVE, default_filename, destination, ensure_pivot, plan_source, suggest_name, validate_filename
from mam.storages.spec import SpecError, validate_subdir

log = logging.getLogger(__name__)
router = APIRouter(tags=["send"])


class TargetOut(BaseModel):
    id: uuid.UUID
    name: str
    protocol: str
    state: str = Field(description="unmounted | mounted | error")
    free_bytes: int | None
    total_bytes: int | None


class SourceOut(BaseModel):
    state: str = Field(description="ready (envoi immédiat) | wait (format pivot à produire ou en cours) | failed")
    source: str | None = Field(description="pivot | original")
    label: str
    size_bytes: int | None
    extension: str | None


class SendOptionsOut(BaseModel):
    targets: list[TargetOut]
    source: SourceOut
    default_filename: str


class SendIn(BaseModel):
    storage_id: uuid.UUID
    storage_subdir: str | None = Field(None, max_length=200, description="sous-dossier du stockage (créé si besoin)")
    filename: str | None = Field(None, max_length=200, description="nom du fichier ; défaut : titre du média + extension")
    overwrite: bool = Field(False, description="true : remplacer un fichier existant de même nom (confirmation explicite)")


class RetryIn(BaseModel):
    filename: str | None = Field(None, max_length=200, description="nouveau nom (par exemple après un conflit de nom)")
    overwrite: bool | None = None


class SendOut(BaseModel):
    id: uuid.UUID
    asset_id: uuid.UUID
    storage_id: uuid.UUID
    storage_name: str | None
    storage_subdir: str | None
    filename: str
    path: str = Field(description="emplacement sur le stockage (sous-dossier/nom)")
    overwrite: bool
    status: str = Field(description="pending | processing | done | failed")
    status_label: str
    detail: str | None
    source: str | None
    source_label: str | None
    bytes_total: int | None
    bytes_done: int
    progress: int | None = Field(description="pourcentage copié (en cours)")
    error: str | None
    attempts: int
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    can_retry: bool


STATUS_LABELS = {"pending": "En attente", "processing": "En cours", "done": "Terminé", "failed": "En échec"}


def _out(db: Session, job: SendJob) -> SendOut:
    storage = db.get(Storage, job.storage_id)
    progress = None
    if job.bytes_total:
        progress = min(100, int(job.bytes_done * 100 / job.bytes_total)) if job.status != "done" else 100
    return SendOut(id=job.id, asset_id=job.asset_id, storage_id=job.storage_id, storage_name=storage.name if storage else None,
                   storage_subdir=job.storage_subdir, filename=job.filename,
                   path=f"{job.storage_subdir}/{job.filename}" if job.storage_subdir else job.filename,
                   overwrite=job.overwrite, status=job.status, status_label=STATUS_LABELS.get(job.status, job.status),
                   detail=job.detail, source=job.source, source_label=job.source_label, bytes_total=job.bytes_total,
                   bytes_done=job.bytes_done or 0, progress=progress, error=job.error, attempts=job.attempts,
                   created_at=job.created_at, started_at=job.started_at, finished_at=job.finished_at,
                   can_retry=job.status == "failed")


def _targets(db: Session, principal: Principal) -> list[Storage]:
    """Stockages de playout vers lesquels la personne peut envoyer (dépôt dans le dossier du stockage)."""
    out = []
    for s in db.scalars(select(Storage).where(Storage.enabled.is_(True), Storage.read_only.is_(False)).order_by(Storage.name)):
        if s.is_playout and Right.UPLOAD in _folder_rights(db, principal, s.folder_id):
            out.append(s)
    return out


def _target(db: Session, principal: Principal, storage_id: uuid.UUID) -> Storage:
    s = db.get(Storage, storage_id)
    if s is None or not s.is_playout:
        raise field_error(["storage_id"], "destination inconnue : choisissez un stockage de playout (étiquette ply)")
    if not s.enabled or s.read_only:
        raise field_error(["storage_id"], f"« {s.name} » est désactivé ou en lecture seule")
    if Right.UPLOAD not in _folder_rights(db, principal, s.folder_id):
        raise _deny(db, principal, "storage", s.id, Right.UPLOAD)
    return s


def _plan_out(db: Session, asset: Asset) -> SourceOut:
    plan = plan_source(db, asset)
    return SourceOut(state=plan.state, source=plan.source, label=plan.label, size_bytes=plan.size, extension=plan.extension)


@router.get("/assets/{asset_id}/send-options", response_model=SendOptionsOut)
def send_options(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                 principal: Annotated[Principal, Depends(require_scope("upload"))]) -> SendOptionsOut:
    """Destinations de playout possibles, fichier qui sera envoyé (pivot ou original conforme) et nom proposé."""
    asset = _asset_for(db, principal, asset_id, Right.READ)
    source = _plan_out(db, asset)
    return SendOptionsOut(targets=[TargetOut(id=s.id, name=s.name, protocol=s.protocol, state=s.state, free_bytes=s.free_bytes,
                                             total_bytes=s.total_bytes) for s in _targets(db, principal)],
                          source=source, default_filename=default_filename(asset.title, source.extension))


def _check_name(db: Session, storage: Storage, subdir: str | None, filename: str, overwrite: bool, must_mount: bool,
                ignore: uuid.UUID | None = None) -> None:
    """Refus (409) si le nom existe déjà sur la destination ou est réservé par un autre envoi actif, sans confirmation."""
    root = get_settings().storage_mount_root
    query = select(SendJob).where(SendJob.storage_id == storage.id, SendJob.filename == filename, SendJob.status.in_(ACTIVE),
                                  SendJob.storage_subdir.is_(None) if subdir is None else SendJob.storage_subdir == subdir)
    if ignore is not None:
        query = query.where(SendJob.id != ignore)
    other = db.scalar(query.limit(1))
    if other is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "duplicate", "message":
                            f"un envoi vers « {filename} » est déjà en attente ou en cours sur ce stockage", "send_id": str(other.id)})
    try:
        path = destination(root, storage.id, subdir, filename, must_mount)
    except FileNotFoundError:
        return                                   # stockage non monté : vérifié par le service avant d'écrire
    except ValueError as exc:
        raise field_error(["filename"], str(exc)) from None
    if os.path.lexists(path) and not overwrite:
        raise HTTPException(status.HTTP_409_CONFLICT, {
            "code": "exists", "message": f"« {filename} » existe déjà sur « {storage.name} »",
            "suggestion": suggest_name(os.path.dirname(path), filename)})


@router.post("/assets/{asset_id}/sends", response_model=SendOut, status_code=status.HTTP_201_CREATED,
             responses={409: {"description": "nom déjà présent (code exists, nom libre proposé) ou envoi identique en cours (duplicate)"}})
def create_send(asset_id: uuid.UUID, body: SendIn, db: Annotated[Session, Depends(get_db)],
                queue: Annotated[TaskQueue, Depends(get_queue)],
                principal: Annotated[Principal, Depends(require_scope("upload"))],
                must_mount: Annotated[bool, Depends(require_mount)]) -> SendOut:
    """Envoie le média vers un stockage de playout, au format pivot (sans transcodage si l'original est conforme)."""
    asset = _asset_for(db, principal, asset_id, Right.READ)
    storage = _target(db, principal, body.storage_id)
    try:
        subdir = validate_subdir(body.storage_subdir, "storage_subdir")
    except SpecError as exc:
        raise field_error(["storage_subdir"], str(exc)) from None
    plan = plan_source(db, asset)
    try:
        filename = validate_filename(body.filename or default_filename(asset.title, plan.extension))
    except ValueError as exc:
        raise field_error(["filename"], str(exc)) from None
    _check_name(db, storage, subdir, filename, body.overwrite, must_mount)
    if plan.pivot_requestable:
        try:
            ensure_pivot(db, queue, asset)
        except Exception as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "file de tâches indisponible ; réessayer") from exc
    job = SendJob(asset_id=asset.id, storage_id=storage.id, storage_subdir=subdir, filename=filename,
                  overwrite=body.overwrite, status="pending", created_by=principal.user.id,
                  detail="en attente" if plan.state == "ready" else f"en attente : {plan.label}")
    db.add(job)
    db.commit()
    audit_event(db, "asset_send_requested", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                send_id=str(job.id), storage_id=str(storage.id), overwrite=body.overwrite,
                token_id=str(principal.token.id) if principal.token else None)
    return _out(db, job)


@router.get("/assets/{asset_id}/sends", response_model=list[SendOut])
def list_sends(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
               principal: Annotated[Principal, Depends(require_scope("read"))]) -> list[SendOut]:
    """Envois du média (les 50 plus récents) : état, progression, erreur."""
    asset = _asset_for(db, principal, asset_id, Right.READ)
    return [_out(db, j) for j in db.scalars(select(SendJob).where(SendJob.asset_id == asset.id)
                                              .order_by(SendJob.created_at.desc()).limit(50))]


@router.post("/sends/{send_id}/retry", response_model=SendOut, status_code=status.HTTP_202_ACCEPTED,
             responses={409: {"description": "envoi non en échec, ou nom déjà présent sans confirmation"}})
def retry_send(send_id: uuid.UUID, body: RetryIn, db: Annotated[Session, Depends(get_db)],
               queue: Annotated[TaskQueue, Depends(get_queue)],
               principal: Annotated[Principal, Depends(require_scope("upload"))],
               must_mount: Annotated[bool, Depends(require_mount)]) -> SendOut:
    """Relance un envoi en échec (éventuellement sous un autre nom, ou en confirmant le remplacement)."""
    job = db.get(SendJob, send_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "envoi introuvable")
    asset = _asset_for(db, principal, job.asset_id, Right.READ)
    storage = _target(db, principal, job.storage_id)
    if job.status != "failed":
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "not_failed", "message": "seul un envoi en échec peut être relancé"})
    filename, overwrite = job.filename, job.overwrite if body.overwrite is None else body.overwrite
    if body.filename is not None:
        try:
            filename = validate_filename(body.filename)
        except ValueError as exc:
            raise field_error(["filename"], str(exc)) from None
    _check_name(db, storage, job.storage_subdir, filename, overwrite, must_mount, ignore=job.id)
    plan = plan_source(db, asset)
    if plan.pivot_requestable:
        try:
            ensure_pivot(db, queue, asset)
        except Exception as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "file de tâches indisponible ; réessayer") from exc
    won = db.execute(update(SendJob).where(SendJob.id == job.id, SendJob.status == "failed").values(
        status="pending", filename=filename, overwrite=overwrite, error=None, attempts=0, bytes_done=0, finished_at=None,
        detail="relancé").execution_options(synchronize_session=False)).rowcount
    db.commit()
    if not won:                                    # double clic, ou relance simultanée : une seule passe
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "not_failed", "message": "envoi déjà relancé"})
    db.refresh(job)
    audit_event(db, "asset_send_retried", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                send_id=str(job.id), overwrite=overwrite)
    return _out(db, job)
