"""Paramètres → Logos : images de la brique de workflow « Incrustation ». Lecture : gestionnaires des paramètres ou des
workflows ; écriture : droit « Paramètres → Gérer ». Format reconnu d'après le contenu ; PNG et JPEG seulement."""
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from mam import logos, object_quota
from mam.api.deps import audit_event, get_db, has_capability, require_capability
from mam.api.media_routes import media_principal
from mam.api.settings_routes import _constants_reader
from mam.api.uploads import MULTIPART_OVERHEAD, multipart_schema, read_upload_form
from mam.auth import Principal
from mam.storage import ObjectNotFound, S3Storage, StorageError, get_storage

router = APIRouter(prefix="/settings/logos", tags=["settings"])
_NAME = {"name": {"type": "string", "maxLength": 100, "description": "nom affiché ; défaut : nom du fichier"}}


class LogoOut(BaseModel):
    id: str
    name: str
    width: int
    height: int
    alpha: bool = Field(description="image avec transparence")
    size_bytes: int
    version: str = Field(description="change quand l'image est remplacée")
    used_by: list[str] = Field(default_factory=list, description="workflows qui l'emploient")


class LogosOut(BaseModel):
    items: list[LogoOut]


class LogoIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)


def _out(item: dict, usage: dict) -> LogoOut:
    return LogoOut(**{k: item[k] for k in ("id", "name", "width", "height", "alpha", "size_bytes")},
                   version=item["key"].rsplit("/", 1)[-1][:8], used_by=usage.get(item["id"], []))


def _name(value: str | None, items: list[dict], own: str | None = None) -> str:
    name = " ".join((value or "").split())[:100]
    if not name:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "nom du logo obligatoire")
    if any(x["name"].casefold() == name.casefold() and x["id"] != own for x in items):
        raise HTTPException(status.HTTP_409_CONFLICT, f"un logo s'appelle déjà « {name} »")
    return name


def _find(items: list[dict], logo_id: str) -> dict:
    item = next((x for x in items if x["id"] == logo_id), None)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "logo introuvable")
    return item


def _erase(storage: S3Storage, keys: list[str]) -> None:
    for key in keys:
        try:
            storage.delete(key)
        except StorageError:
            pass


async def _upload(request: Request, db: Annotated[Session, Depends(get_db)],
                  principal: Annotated[Principal, Depends(require_capability("settings.manage"))]):
    await run_in_threadpool(db.commit)
    async with read_upload_form(request, ("name",)) as form:
        yield principal, form


def _store(db: Session, storage: S3Storage, form) -> dict:
    """Contrôle l'image reçue et l'écrit : champs du logo décrivant son fichier."""
    data = form.file.file.read(logos.MAX_BYTES + 1)
    if len(data) > logos.MAX_BYTES:
        raise HTTPException(413, f"image trop lourde ({logos.MAX_BYTES // 1024 ** 2} Mo au plus)")
    info = logos.image_info(data)
    if info is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "image PNG ou JPEG attendue")
    if max(info["width"], info["height"]) > logos.MAX_SIDE:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"image trop grande ({logos.MAX_SIDE} pixels de côté au plus)")
    if full := object_quota.refusal(db, len(data)):
        raise HTTPException(507, full)
    key = f"{logos.PREFIX}{uuid.uuid4().hex}.{info['ext']}"
    form.file.file.seek(0)
    try:
        storage.put(key, form.file.file, logos.MIME[info["ext"]])
    except StorageError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "stockage objet indisponible") from exc
    return {**info, "key": key, "size_bytes": len(data)}


def _save(db: Session, storage: S3Storage, principal: Principal, action: str, logo_id: str, change, new_key: str | None = None) -> LogoOut | None:
    try:
        gone = logos.save(db, change, principal.user.id)
    except Exception:
        db.rollback()
        _erase(storage, [new_key] if new_key else [])
        raise
    _erase(storage, gone)
    item = logos.get_logo(db, logo_id)
    audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=logos.SETTING_KEY,
                change=action, logo=logo_id, label=item["name"] if item else None)
    return _out(item, logos.usage(db)) if item else None


@router.get("", response_model=LogosOut)
def list_logos(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(_constants_reader)]) -> LogosOut:
    """Logos disponibles pour la brique « Incrustation », avec les workflows qui les emploient."""
    usage = logos.usage(db)
    return LogosOut(items=[_out(x, usage) for x in logos.get_logos(db)])


@router.post("", response_model=LogoOut, status_code=status.HTTP_201_CREATED, max_body_size=logos.MAX_BYTES + MULTIPART_OVERHEAD,
             openapi_extra=multipart_schema(["file"], _NAME))
def add_logo(upload: Annotated[tuple, Depends(_upload)], db: Annotated[Session, Depends(get_db)],
             storage: Annotated[S3Storage, Depends(get_storage)]) -> LogoOut:
    """Ajoute un logo (PNG, de préférence avec transparence, ou JPEG ; 10 Mo au plus)."""
    principal, form = upload
    wanted = form.text("name", 100) or (form.file.filename or "").rsplit("/", 1)[-1].rsplit(".", 1)[0]
    _name(wanted, logos.get_logos(db))                       # refus avant d'écrire le fichier
    item = {"id": uuid.uuid4().hex[:12], **_store(db, storage, form)}

    def change(items):
        if len(items) >= logos.MAX_LOGOS:
            raise HTTPException(status.HTTP_409_CONFLICT, f"{logos.MAX_LOGOS} logos au plus")
        return [*items, {**item, "name": _name(wanted, items)}], {}
    return _save(db, storage, principal, "added", item["id"], change, item["key"])


@router.patch("/{logo_id}", response_model=LogoOut)
def rename_logo(logo_id: str, body: LogoIn, db: Annotated[Session, Depends(get_db)], storage: Annotated[S3Storage, Depends(get_storage)],
                principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> LogoOut:
    """Renomme un logo ; les workflows qui l'emploient ne changent pas."""
    def change(items):
        _find(items, logo_id)["name"] = _name(body.name, items, logo_id)
        return items, {}
    return _save(db, storage, principal, "renamed", logo_id, change)


@router.put("/{logo_id}/image", response_model=LogoOut, max_body_size=logos.MAX_BYTES + MULTIPART_OVERHEAD,
            openapi_extra=multipart_schema(["file"], {}))
def replace_logo(logo_id: str, upload: Annotated[tuple, Depends(_upload)], db: Annotated[Session, Depends(get_db)],
                 storage: Annotated[S3Storage, Depends(get_storage)]) -> LogoOut:
    """Remplace l'image d'un logo : tous les workflows qui l'emploient prennent la nouvelle aux incrustations suivantes."""
    principal, form = upload
    _find(logos.get_logos(db), logo_id)
    new = _store(db, storage, form)

    def change(items):
        item = _find(items, logo_id)
        old = item["key"]
        item.update(new)
        return items, {old: logo_id}
    return _save(db, storage, principal, "replaced", logo_id, change, new["key"])


@router.delete("/{logo_id}", status_code=status.HTTP_204_NO_CONTENT, responses={409: {"description": "logo employé par un workflow"}})
def delete_logo(logo_id: str, db: Annotated[Session, Depends(get_db)], storage: Annotated[S3Storage, Depends(get_storage)],
                principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> Response:
    """Supprime un logo ; refusé (409, workflows nommés) tant qu'un workflow l'emploie ou qu'un job en a besoin."""
    def change(items):
        item = _find(items, logo_id)
        if used := logos.usage(db).get(logo_id):
            raise HTTPException(status.HTTP_409_CONFLICT, "logo employé par : " + ", ".join(used[:5]))
        if logo_id in logos.running(db):
            raise HTTPException(status.HTTP_409_CONFLICT, "un job en cours emploie ce logo : réessayez quand il sera terminé")
        return [x for x in items if x["id"] != logo_id], {item["key"]: logo_id}
    _save(db, storage, principal, "deleted", logo_id, change)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{logo_id}/image", response_class=Response, responses={200: {"content": {"image/png": {}, "image/jpeg": {}}}})
def logo_image(logo_id: str, db: Annotated[Session, Depends(get_db)], storage: Annotated[S3Storage, Depends(get_storage)],
               principal: Annotated[Principal, Depends(media_principal)]) -> Response:
    """Image d'un logo (balise `<img>` : jeton média dans `access`)."""
    if not (has_capability(db, principal, "settings.manage") or has_capability(db, principal, "workflows.manage")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "droit « Gérer les paramètres » ou « Gérer les workflows » requis")
    item = _find(logos.get_logos(db), logo_id)
    db.close()
    try:
        data = b"".join(storage.open(item["key"]).chunks)
    except ObjectNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "image introuvable") from exc
    except StorageError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "stockage objet indisponible") from exc
    return Response(data, media_type=logos.MIME[item["ext"]], headers={"Cache-Control": "private, max-age=3600"})
