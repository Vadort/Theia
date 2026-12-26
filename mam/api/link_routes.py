"""Projets de montage d'un média, fichiers et LUT d'un projet (mam.projects). Droits : lecture des deux assets pour voir ou créer
un lien, modification de celui dont on ouvre la fiche pour le créer ou le retirer."""
import uuid
from datetime import datetime
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from mam.api.annotation_routes import AttachmentOut
from mam.api.asset_routes import _asset_for
from mam.api.deps import audit_event, check_capability, get_db, not_archived, require_scope
from mam.api.media_routes import media_principal
from mam.api.uploads import MULTIPART_OVERHEAD, multipart_schema, read_upload_form
from mam import object_quota
from mam.auth import Principal
from mam.mediatypes import extension, mime_for
from mam.models import Asset, AssetAttachment, AssetLink
from mam.permissions import Right, effective_rights
from mam.projects import LUT_KINDS, LUT_SOURCE, clean_path, kind_of, link, linked, tree, unlink, zip_stream
from mam.storage import S3Storage, StorageError, get_storage

router = APIRouter(tags=["assets"])
MAX_LUT = 64 * 1024 ** 2


class LinkIn(BaseModel):
    asset_id: uuid.UUID
    path: str | None = Field(None, max_length=1000, description="place de cet asset dans le dossier du projet affiché (« Audio/voix.wav ») ; "
                             "avec l'identifiant du projet lui-même : sa propre place")

    @field_validator("path")
    @classmethod
    def _path(cls, v: str | None) -> str | None:
        return clean_path(v) if v else None


class LinkedOut(BaseModel):
    id: uuid.UUID
    code: str
    title: str
    filename: str
    mime_type: str
    size_bytes: int
    status: str
    file_version: int
    file_version_at: datetime | None = Field(description="dépôt de la version actuelle ; null : version d'origine")
    can_edit: bool = Field(description="droit d'y déposer une nouvelle version")
    software: str | None = Field(description="logiciel d'un projet de montage ; null : autre asset")
    path: str | None = Field(description="place dans le dossier du projet affiché ; null : inconnue")
    created_at: datetime | None


@router.get("/assets/{asset_id}/links", response_model=list[LinkedOut])
def list_links(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
               principal: Annotated[Principal, Depends(require_scope("read"))]) -> list[LinkedOut]:
    """Média : ses projets. Projet : les fichiers de son dossier. Ceux que l'utilisateur ne peut pas lire n'apparaissent pas."""
    asset = _asset_for(db, principal, asset_id, Right.READ)
    known: dict = {}

    def rights(a: Asset):
        if a.folder_id not in known:
            known[a.folder_id] = effective_rights(db, principal, a.folder) if a.folder is not None else frozenset()
        return known[a.folder_id]
    return [LinkedOut(id=a.id, code=a.code, title=a.title, filename=a.filename, mime_type=a.mime_type, size_bytes=a.size_bytes,
                      status=a.status.value, file_version=a.file_version, file_version_at=a.file_version_at,
                      can_edit=Right.EDIT in rights(a), software=kind_of(a.filename),
                      path=ln.path if ln.document_id == asset.id else None, created_at=ln.created_at)
            for a, ln in linked(db, asset) if Right.READ in rights(a)]


@router.post("/assets/{asset_id}/links", status_code=status.HTTP_204_NO_CONTENT)
def create_link(asset_id: uuid.UUID, body: LinkIn, db: Annotated[Session, Depends(get_db)],
                principal: Annotated[Principal, Depends(require_scope("edit"))]) -> Response:
    """Rattache un projet à une fiche, ou un fichier au dossier d'un projet (sans effet si c'est déjà fait)."""
    asset = _asset_for(db, principal, asset_id, Right.EDIT)
    other = _asset_for(db, principal, body.asset_id, Right.READ)
    if other.id == asset.id and not body.path:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "un asset ne peut pas être lié à lui-même")
    if kind_of(asset.filename) is None and (body.path or kind_of(other.filename) is None):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "projet attendu : Premiere Pro (.prproj), After Effects (.aep, .aepx) ou DaVinci Resolve (.drp)")
    if link(db, asset, other, path=body.path):
        db.commit()
        audit_event(db, "asset_linked", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                    other_id=str(other.id), token_id=str(principal.token.id) if principal.token else None)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _lut_upload(asset_id: uuid.UUID, request: Request, db: Annotated[Session, Depends(get_db)],
                      principal: Annotated[Principal, Depends(require_scope("edit"))]):
    asset = await run_in_threadpool(_asset_for, db, principal, asset_id, Right.EDIT)
    if extension(asset.filename) != "drp":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "une LUT s'ajoute seulement à un projet DaVinci Resolve (.drp)")
    await run_in_threadpool(db.commit)
    async with read_upload_form(request, ("path",)) as form:
        yield principal, asset, form


@router.post("/assets/{asset_id}/luts", response_model=AttachmentOut, status_code=status.HTTP_201_CREATED, max_body_size=MAX_LUT + MULTIPART_OVERHEAD,
             openapi_extra=multipart_schema(["file"], {"path": {"type": "string", "maxLength": 255, "description": "place dans le dossier du projet ; défaut : LUT/<nom>"}}))
def add_lut(asset_id: uuid.UUID, upload: Annotated[tuple, Depends(_lut_upload)], db: Annotated[Session, Depends(get_db)],
            storage: Annotated[S3Storage, Depends(get_storage)]) -> AttachmentOut:
    """Ajoute une LUT (.cube, .3dl, .cdl) ou une liste de plans Avid (.ale) à un projet Resolve ; à la même place, elle remplace la précédente. Elle n'a pas de fiche :
    pièce jointe du projet (`GET /assets/{id}/attachments`, source « LUT »)."""
    principal, asset, form = upload
    size, filename = form.file.size or 0, (form.file.filename or "").strip()
    if extension(filename) not in LUT_KINDS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "fichier attendu : .cube, .3dl, .cdl ou .ale")
    try:
        path = clean_path(form.text("path", 255) or f"LUT/{filename}")
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from None
    if extension(path) not in LUT_KINDS or len(path) > 255:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "chemin invalide dans le dossier du projet")
    if size == 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "fichier vide")
    if size > MAX_LUT:
        raise HTTPException(413, "fichier trop volumineux")
    full = object_quota.refusal(db, size)
    if full:
        raise HTTPException(507, full)
    key, mime = f"attachments/{asset.id}/{uuid.uuid4().hex}.{extension(path)}", mime_for(path)
    try:
        storage.put(key, form.file.file, mime)
    except StorageError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "stockage objet indisponible") from exc
    old = [a for a in asset.attachments if a.source == LUT_SOURCE and a.name.lower() == path.lower()]
    stale = [a.storage_key for a in old]
    try:
        for a in old:
            db.delete(a)
        att = AssetAttachment(asset_id=asset.id, name=path, storage_key=key, mime_type=mime, size_bytes=size, source=LUT_SOURCE)
        db.add(att)
        db.commit()
    except Exception:
        db.rollback()
        stale = [key]
        raise
    finally:
        for k in stale:
            try:
                storage.delete(k)
            except StorageError:
                pass
    audit_event(db, "asset_lut_added", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                attachment=path, token_id=str(principal.token.id) if principal.token else None)
    return AttachmentOut(id=att.id, name=att.name, mime_type=att.mime_type, size_bytes=att.size_bytes, source=att.source, created_at=att.created_at)


@router.get("/assets/{asset_id}/project.zip", response_class=StreamingResponse)
def download_project(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)], storage: Annotated[S3Storage, Depends(get_storage)],
                     principal: Annotated[Principal, Depends(media_principal)]) -> StreamingResponse:
    """Dossier du projet en un fichier ZIP : le projet, ses LUT et ses fichiers que l'utilisateur peut lire, avec leur arborescence.
    Archive produite en flux, sans compression ni fichier temporaire (en-tête Authorization ou jeton média `access`)."""
    check_capability(db, principal, "assets.download")
    project = _asset_for(db, principal, asset_id, Right.READ)
    rows = [(a, ln.path if ln.document_id == project.id else None) for a, ln in linked(db, project)
            if a.folder is not None and Right.READ in effective_rights(db, principal, a.folder)]
    own = db.get(AssetLink, (project.id, project.id))
    files = tree(project, rows + [(a, a.name) for a in project.attachments if a.source == LUT_SOURCE], own.path if own else None)
    for _, a in files:
        if isinstance(a, Asset):
            not_archived(a)
    listed = [(path, a.storage_key, getattr(a, "file_version_at", None) or a.created_at) for path, a in files]
    audit_event(db, "asset_downloaded", user_id=str(principal.user.id), target_type="asset", target_id=str(project.id),
                count=len(files), token_id=str(principal.token.id) if principal.token else None)
    name = project.title.replace("/", "_").replace("\\", "_") + ".zip"
    ascii_name = name.encode("ascii", "replace").decode().replace('"', "_").replace("?", "_")
    db.close()                                            # connexion rendue avant l'envoi, qui peut être long
    return StreamingResponse(zip_stream(storage, listed), media_type="application/zip", headers={
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}",
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.delete("/assets/{asset_id}/links/{other_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_link(asset_id: uuid.UUID, other_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                principal: Annotated[Principal, Depends(require_scope("edit"))]) -> Response:
    """Retire le lien ; aucun des deux assets n'est modifié."""
    asset = _asset_for(db, principal, asset_id, Right.EDIT)
    if not unlink(db, asset.id, other_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "lien introuvable")
    db.commit()
    audit_event(db, "asset_unlinked", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                other_id=str(other_id), token_id=str(principal.token.id) if principal.token else None)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
