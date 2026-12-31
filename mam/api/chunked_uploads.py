"""Envoi d'un gros fichier par morceaux (/uploads) : pour les clients qui ne savent pas envoyer un fichier d'un seul tenant, comme le
panneau Premiere Pro. Les morceaux vont directement dans le stockage objet (envoi multipart S3) : rien n'est assemblé sur l'API, et un
envoi coupé reprend au morceau manquant. La fin de l'envoi crée le média, comme un dépôt ordinaire."""
import logging
import math
import tempfile
import uuid
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from mam import object_quota
from mam.api.deps import audit_event, get_db, require_scope
from mam.auth import Principal, as_utc, utcnow
from mam.config import get_settings
from mam.mediatypes import extension, resolve
from mam.models import Asset, ChunkedUpload, Folder, IngestAgent
from mam.permissions import Right, default_folder, effective_rights
from mam.projects import LUT_KINDS
from mam.queue import TaskQueue, get_queue
from mam.storage import S3Storage, StorageError, get_storage

log = logging.getLogger(__name__)
router = APIRouter(prefix="/uploads", tags=["assets"])
Uploader = Annotated[Principal, Depends(require_scope("upload"))]
Db = Annotated[Session, Depends(get_db)]
Store = Annotated[S3Storage, Depends(get_storage)]
PART = 16 * 1024 * 1024
MAX_PARTS = 9000                               # S3 : 10 000 au plus
LIFETIME = timedelta(hours=24)
MAX_OPEN = 10                                  # envois en cours par personne


class UploadIn(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    filename: str = Field(min_length=1, max_length=255)
    size_bytes: int = Field(gt=0)
    folder_id: uuid.UUID | None = Field(None, description="dossier cible ; défaut : « Médias »")
    agent_id: uuid.UUID | None = Field(None, description="poste d'ingest qui envoie : son nom est inscrit sur la fiche")

    @field_validator("title", "filename")
    @classmethod
    def _text(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("texte vide")
        return v.strip()


class UploadOut(BaseModel):
    id: uuid.UUID
    part_size: int = Field(description="taille de chaque morceau en octets (le dernier est plus court)")
    parts: int
    done: list[int] = Field(description="morceaux déjà reçus, numérotés à partir de 1")
    expires_at: datetime


class UploadedOut(BaseModel):
    id: uuid.UUID
    code: str
    title: str


def _folder(db: Session, principal: Principal, folder_id: uuid.UUID | None) -> Folder:
    folder = db.get(Folder, folder_id) if folder_id else default_folder(db)
    rights = effective_rights(db, principal, folder) if folder else frozenset()
    if not rights:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "dossier introuvable")
    if Right.UPLOAD not in rights:
        audit_event(db, "access_denied", user_id=str(principal.user.id), target_type="folder", target_id=str(folder.id), right="upload")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "droit de dépôt requis sur ce dossier")
    return folder


def _mine(db: Session, principal: Principal, upload_id: uuid.UUID) -> ChunkedUpload:
    row = db.get(ChunkedUpload, upload_id)
    if row is None or row.user_id != principal.user.id or as_utc(row.created_at) + LIFETIME <= utcnow():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "envoi introuvable ou expiré")
    return row


def _parts(row: ChunkedUpload) -> int:
    return math.ceil(row.size_bytes / row.part_size)


def _length(row: ChunkedUpload, number: int) -> int:
    return min(row.part_size, row.size_bytes - (number - 1) * row.part_size)


def _down(exc: StorageError):
    return HTTPException(status.HTTP_502_BAD_GATEWAY, "stockage objet indisponible")


def _purge(db: Session, storage: S3Storage) -> None:
    """Envois abandonnés : leurs morceaux sont effacés du stockage."""
    for row in db.scalars(select(ChunkedUpload).where(ChunkedUpload.created_at < utcnow() - LIFETIME).limit(50)):
        try:
            storage.multipart_abort(f"originals/{row.id}", row.s3_id)
        except StorageError:
            continue
        db.delete(row)
    db.commit()


@router.post("", response_model=UploadOut, status_code=status.HTTP_201_CREATED)
def start(body: UploadIn, principal: Uploader, db: Db, storage: Store) -> UploadOut:
    """Annonce un fichier. Envoyer ensuite chaque morceau (`PUT /uploads/{id}/parts/{n}`), puis `POST /uploads/{id}/complete`."""
    folder = _folder(db, principal, body.folder_id)
    if body.size_bytes > get_settings().max_upload_bytes:
        raise HTTPException(413, "fichier trop volumineux")
    if extension(body.filename) in LUT_KINDS:
        raise HTTPException(422, "une LUT n'a pas de fiche : ajoutez-la dans un projet DaVinci Resolve (.drp)")
    full = object_quota.refusal(db, body.size_bytes)
    if full:
        raise HTTPException(507, full)
    _purge(db, storage)
    if db.scalar(select(func.count()).select_from(ChunkedUpload).where(ChunkedUpload.user_id == principal.user.id)) >= MAX_OPEN:
        raise HTTPException(status.HTTP_409_CONFLICT, "trop d'envois en cours : terminez-en ou annulez-en un")
    new_id, mime = uuid.uuid4(), resolve(None, body.filename)
    try:
        s3_id = storage.multipart_start(f"originals/{new_id}", mime)
    except StorageError as exc:
        raise _down(exc) from exc
    agent = db.get(IngestAgent, body.agent_id) if body.agent_id else None
    if agent is not None and agent.user_id != principal.user.id:
        agent = None
    row = ChunkedUpload(id=new_id, user_id=principal.user.id, folder_id=folder.id, title=body.title, filename=body.filename, mime_type=mime,
                        size_bytes=body.size_bytes, part_size=max(PART, math.ceil(body.size_bytes / MAX_PARTS)), s3_id=s3_id, agent_id=agent.id if agent else None, created_at=utcnow())
    db.add(row)
    db.commit()
    return UploadOut(id=row.id, part_size=row.part_size, parts=_parts(row), done=[], expires_at=as_utc(row.created_at) + LIFETIME)


@router.get("/{upload_id}", response_model=UploadOut)
def state(upload_id: uuid.UUID, principal: Uploader, db: Db, storage: Store) -> UploadOut:
    """Morceaux déjà reçus, pour reprendre un envoi coupé."""
    row = _mine(db, principal, upload_id)
    try:
        done = [p["PartNumber"] for p in storage.multipart_parts(f"originals/{row.id}", row.s3_id) if p["Size"] == _length(row, p["PartNumber"])]
    except StorageError as exc:
        raise _down(exc) from exc
    return UploadOut(id=row.id, part_size=row.part_size, parts=_parts(row), done=done, expires_at=as_utc(row.created_at) + LIFETIME)


@router.put("/{upload_id}/parts/{number}", status_code=status.HTTP_204_NO_CONTENT, max_body_size=64 * 1024 * 1024,
            openapi_extra={"requestBody": {"required": True, "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}})
async def put_part(upload_id: uuid.UUID, number: int, request: Request, principal: Uploader, db: Db, storage: Store) -> Response:
    """Un morceau (octets bruts). Renvoyer le même numéro le remplace."""
    row = await run_in_threadpool(_mine, db, principal, upload_id)
    if not 1 <= number <= _parts(row):
        raise HTTPException(422, "numéro de morceau hors du fichier")
    expected, key, s3_id = _length(row, number), f"originals/{row.id}", row.s3_id
    await run_in_threadpool(db.commit)                          # connexion rendue pendant la réception
    with tempfile.SpooledTemporaryFile(max_size=1024 * 1024) as f:
        got = 0
        async for chunk in request.stream():
            got += len(chunk)
            if got > expected:
                raise HTTPException(413, "morceau trop long")
            await run_in_threadpool(f.write, chunk)
        if got != expected:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"morceau incomplet : {got} octets reçus sur {expected}")
        f.seek(0)
        try:
            await run_in_threadpool(storage.multipart_put, key, s3_id, number, f, expected)
        except StorageError as exc:
            raise _down(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{upload_id}/complete", response_model=UploadedOut, status_code=status.HTTP_201_CREATED)
def complete(upload_id: uuid.UUID, principal: Uploader, db: Db, storage: Store, queue: Annotated[TaskQueue, Depends(get_queue)]) -> UploadedOut:
    """Assemble le fichier et crée le média. Répéter l'appel après une coupure rend le même média."""
    made = db.get(Asset, upload_id)
    if made is not None and db.get(ChunkedUpload, upload_id) is None:
        if Right.READ in effective_rights(db, principal, db.get(Folder, made.folder_id)):
            return UploadedOut(id=made.id, code=made.code, title=made.title)
    row = _mine(db, principal, upload_id)
    folder, key = _folder(db, principal, row.folder_id), f"originals/{row.id}"
    try:
        parts = storage.multipart_parts(key, row.s3_id)
        missing = [n for n in range(1, _parts(row) + 1) if next((p["Size"] for p in parts if p["PartNumber"] == n), None) != _length(row, n)]
        if missing:
            raise HTTPException(status.HTTP_409_CONFLICT, f"morceaux manquants : {', '.join(map(str, missing[:20]))}")
        storage.multipart_complete(key, row.s3_id, parts)
    except StorageError as exc:
        raise _down(exc) from exc
    agent = db.get(IngestAgent, row.agent_id) if row.agent_id else None
    post = agent.name if agent else None
    asset = Asset(id=row.id, title=row.title, filename=row.filename, mime_type=row.mime_type, size_bytes=row.size_bytes, storage_key=key, folder_id=folder.id,
                  custom_metadata=[{"key": "Origine", "value": "Agent d'ingest"}, {"key": "Poste d'ingest", "value": post}] if post else None)
    size = row.size_bytes
    db.add(asset)
    db.delete(row)
    try:
        db.commit()
    except Exception:
        db.rollback()
        try:
            storage.delete(key)
        except StorageError:
            pass
        raise
    object_quota.note(size)
    db.refresh(asset)
    try:
        queue.enqueue("index", "index", str(asset.id))
    except Exception:                                           # « pending » : le rattrapage remettra la tâche en file
        log.warning("média importé mais tâche d'indexation non créée : le rattrapage la créera", extra={"event": "index_task_not_queued", "asset_id": str(asset.id)})
    audit_event(db, "asset_uploaded", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id), folder_id=str(asset.folder_id),
                size_bytes=size, agent=post, token_id=str(principal.token.id) if principal.token else None)
    return UploadedOut(id=asset.id, code=asset.code, title=asset.title)


@router.delete("/{upload_id}", status_code=status.HTTP_204_NO_CONTENT)
def cancel(upload_id: uuid.UUID, principal: Uploader, db: Db, storage: Store) -> Response:
    """Annule l'envoi et efface les morceaux reçus."""
    row = _mine(db, principal, upload_id)
    try:
        storage.multipart_abort(f"originals/{row.id}", row.s3_id)
    except StorageError as exc:
        raise _down(exc) from exc
    db.delete(row)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
