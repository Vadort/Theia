"""Assets liés à un média : projets de montage et documents (mam.projects). Droits : lecture des deux assets pour voir ou créer
un lien, modification de celui dont on ouvre la fiche pour le créer ou le retirer."""
import uuid
from datetime import datetime
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from mam.api.asset_routes import _asset_for
from mam.api.deps import audit_event, check_capability, get_db, not_archived, require_scope
from mam.api.media_routes import media_principal
from mam.auth import Principal
from mam.mediatypes import extension
from mam.models import Asset, AssetLink
from mam.permissions import Right, effective_rights
from mam.projects import GRADE_KINDS, clean_path, kind_of, link, linked, tree, unlink, zip_stream
from mam.storage import S3Storage, get_storage

router = APIRouter(tags=["assets"])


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
    grade: str | None = Field(description="LUT ou CDL (étalonnage) ; null : autre asset")
    path: str | None = Field(description="place dans le dossier du projet affiché ; null : inconnue")
    auto: bool = Field(description="trouvé dans le projet (nom de fichier cité)")
    created_at: datetime | None


@router.get("/assets/{asset_id}/links", response_model=list[LinkedOut])
def list_links(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
               principal: Annotated[Principal, Depends(require_scope("read"))]) -> list[LinkedOut]:
    """Assets liés, projets d'abord ; ceux que l'utilisateur ne peut pas lire n'apparaissent pas."""
    asset = _asset_for(db, principal, asset_id, Right.READ)
    known: dict = {}

    def rights(a: Asset):
        if a.folder_id not in known:
            known[a.folder_id] = effective_rights(db, principal, a.folder) if a.folder is not None else frozenset()
        return known[a.folder_id]
    return [LinkedOut(id=a.id, code=a.code, title=a.title, filename=a.filename, mime_type=a.mime_type, size_bytes=a.size_bytes,
                      status=a.status.value, file_version=a.file_version, file_version_at=a.file_version_at,
                      can_edit=Right.EDIT in rights(a), software=kind_of(a.filename), grade=GRADE_KINDS.get(extension(a.filename)),
                      path=ln.path if ln.document_id == asset.id else None, auto=ln.auto, created_at=ln.created_at)
            for a, ln in linked(db, asset.id) if Right.READ in rights(a)]


@router.post("/assets/{asset_id}/links", status_code=status.HTTP_204_NO_CONTENT)
def create_link(asset_id: uuid.UUID, body: LinkIn, db: Annotated[Session, Depends(get_db)],
                principal: Annotated[Principal, Depends(require_scope("edit"))]) -> Response:
    """Relie un autre asset à celui-ci (sans effet s'il l'est déjà)."""
    asset = _asset_for(db, principal, asset_id, Right.EDIT)
    other = _asset_for(db, principal, body.asset_id, Right.READ)
    if other.id == asset.id and not body.path:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "un asset ne peut pas être lié à lui-même")
    if link(db, asset, other, path=body.path):
        db.commit()
        audit_event(db, "asset_linked", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                    other_id=str(other.id), token_id=str(principal.token.id) if principal.token else None)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/assets/{asset_id}/project.zip", response_class=StreamingResponse)
def download_project(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)], storage: Annotated[S3Storage, Depends(get_storage)],
                     principal: Annotated[Principal, Depends(media_principal)]) -> StreamingResponse:
    """Dossier du projet en un fichier ZIP : le projet et les assets liés que l'utilisateur peut lire, avec leur arborescence.
    Archive produite en flux, sans compression ni fichier temporaire (en-tête Authorization ou jeton média `access`)."""
    check_capability(db, principal, "assets.download")
    project = _asset_for(db, principal, asset_id, Right.READ)
    rows = [(a, ln.path if ln.document_id == project.id else None) for a, ln in linked(db, project.id)
            if a.folder is not None and Right.READ in effective_rights(db, principal, a.folder)]
    own = db.get(AssetLink, (project.id, project.id))
    files = tree(project, rows, own.path if own else None)
    for _, a in files:
        not_archived(a)
    listed = [(path, a.storage_key, a.file_version_at or a.created_at) for path, a in files]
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
