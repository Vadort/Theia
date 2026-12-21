"""Accès contrôlé aux fichiers des médias : vignette, proxy vidéo et original.

Aucun fichier n'est public : chaque requête vérifie le droit `read` sur le dossier de l'asset
(404 sans droit, comme pour la fiche). Deux façons de s'authentifier :
- en-tête `Authorization: Bearer` (session, ou token d'API avec la permission `read`) ;
- paramètre `access` : jeton média court, pour les balises <video> et <img> du navigateur, qui ne
  peuvent pas envoyer d'en-tête. Il est créé par `POST /auth/media-token` (session uniquement), stocké
  haché dans Redis, et ne vaut que tant que la session reste valide (révocation, expiration,
  désactivation du compte). Les droits sont revérifiés à chaque requête. Les logs ne contiennent jamais
  la chaîne de requête, donc jamais ce jeton.

Les plages d'octets (`Range`) sont transmises au stockage : lecture et déplacement dans la vidéo
sans tout télécharger.
"""
import json
import re
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Annotated
from urllib.parse import quote

import redis
from fastapi.security import HTTPAuthorizationCredentials
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Security, status
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from mam import live
from mam.api.openapi import bearer_scheme, media_scheme
from mam.api.asset_routes import _asset_for, _folder_rights
from mam.api.deps import audit_event, check_capability, get_db, get_principal, get_session_principal, require_scope
from mam.auth import Principal, as_utc, hash_token, utcnow
from mam.config import get_settings
from mam.models import Asset, DerivativeKind, DerivativeStatus, IngestRecording, UserSession
from mam.permissions import Right
from mam.queue import TaskQueue, get_queue
from mam.storage import ObjectNotFound, RangeNotSatisfiable, S3Storage, StorageError, get_storage

router = APIRouter(tags=["media"])

MEDIA_TOKEN_PREFIX = "mam_media_"
REDIS_PREFIX = "mam:media:"
RANGE_RE = re.compile(r"bytes=(\d+-\d*|-\d+)")  # une seule plage ; sinon l'en-tête est ignoré (réponse entière)
FORMAT_TYPES = {"json": "application/json", "jpeg": "image/jpeg", "jpg": "image/jpeg", "png": "image/png", "mp4": "video/mp4", "webm": "video/webm"}
INLINE_FAMILIES = ("video/", "image/", "audio/")
_UNAUTHORIZED = HTTPException(status.HTTP_401_UNAUTHORIZED, "authentification requise",
                              headers={"WWW-Authenticate": "Bearer"})


class MediaTokenOut(BaseModel):
    token: str
    expires_at: datetime


@router.post("/auth/media-token", response_model=MediaTokenOut)
def create_media_token(principal: Annotated[Principal, Depends(get_session_principal)],
                       queue: Annotated[TaskQueue, Depends(get_queue)]) -> MediaTokenOut:
    """Jeton court pour afficher les médias dans le navigateur (paramètre `access`)."""
    ttl = get_settings().media_token_ttl_seconds
    token = MEDIA_TOKEN_PREFIX + secrets.token_urlsafe(32)
    try:
        queue.r.set(REDIS_PREFIX + hash_token(token), json.dumps({"session_id": str(principal.session.id)}), ex=ttl)
    except redis.RedisError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "accès aux médias temporairement indisponible") from exc
    expires = min(utcnow() + timedelta(seconds=ttl), as_utc(principal.session.expires_at))
    return MediaTokenOut(token=token, expires_at=expires)


def media_principal(request: Request, db: Annotated[Session, Depends(get_db)],
                    queue: Annotated[TaskQueue, Depends(get_queue)],
                    access: Annotated[str | None, Security(media_scheme)] = None,
                    _bearer: Annotated[HTTPAuthorizationCredentials | None, Security(bearer_scheme, scopes=["read"])] = None,
                    ) -> Principal:
    """En-tête Authorization (permission read) OU paramètre `access` (jeton média) : les deux schémas sont déclarés
    dans OpenAPI ; la documentation les présente comme deux possibilités."""
    if request.headers.get("authorization"):
        return require_scope("read")(get_principal(request, db), db)
    if not access or len(access) > 128 or not access.startswith(MEDIA_TOKEN_PREFIX):
        raise _UNAUTHORIZED
    try:
        raw = queue.r.get(REDIS_PREFIX + hash_token(access))
    except redis.RedisError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "accès aux médias temporairement indisponible") from exc
    if raw is None:
        raise _UNAUTHORIZED
    session = db.get(UserSession, uuid.UUID(json.loads(raw)["session_id"]))
    # Mêmes règles qu'une session (dont l'expiration pour inactivité) : le jeton média ne survit pas à sa session.
    idle = timedelta(seconds=get_settings().session_idle_seconds)
    if (session is None or session.revoked_at is not None or as_utc(session.expires_at) <= utcnow()
            or as_utc(session.last_seen_at) + idle <= utcnow()
            or not session.user.is_active or session.user.must_change_password):
        raise _UNAUTHORIZED
    return Principal(session.user, session=session)


def _stream(request: Request, storage: S3Storage, key: str, media_type: str,
            disposition: str | None = None, *, db: Session) -> StreamingResponse:
    # Connexion PostgreSQL rendue au pool AVANT le transfert : la dépendance get_db ne se referme qu'après l'envoi
    # complet de la réponse, et un streaming lent la gardait (pool épuisé sous charge, scripts/loadtest/RESULTS-campagne.md).
    db.close()
    byte_range = (request.headers.get("range") or "").strip()
    if not RANGE_RE.fullmatch(byte_range):
        byte_range = None
    try:
        obj = storage.open(key, byte_range)
    except RangeNotSatisfiable as exc:
        raise HTTPException(416, "plage d'octets invalide") from exc
    except ObjectNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "fichier absent du stockage") from exc
    except StorageError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "stockage temporairement indisponible") from exc
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(obj.length),
               "Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"}
    if obj.content_range:
        headers["Content-Range"] = obj.content_range
    if disposition:
        headers["Content-Disposition"] = disposition
    return StreamingResponse(obj.chunks, status_code=206 if obj.content_range else 200, media_type=media_type,
                             headers=headers, background=BackgroundTask(obj.close))


def _derivative(request: Request, db: Session, storage: S3Storage, principal: Principal, asset_id: uuid.UUID,
                kind: DerivativeKind, label: str) -> StreamingResponse:
    asset = _asset_for(db, principal, asset_id, Right.READ)
    d = next((x for x in asset.derivatives if x.kind is kind), None)
    if d is None or d.status is not DerivativeStatus.READY:
        state = d.status.value if d else "absent"
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{label} non disponible (état : {state})")
    return _stream(request, storage, d.storage_key, FORMAT_TYPES.get((d.format or "").lower(), "application/octet-stream"), db=db)


@router.get("/assets/{asset_id}/thumbnail", response_class=StreamingResponse)
def get_thumbnail(asset_id: uuid.UUID, request: Request, db: Annotated[Session, Depends(get_db)],
                  storage: Annotated[S3Storage, Depends(get_storage)],
                  principal: Annotated[Principal, Depends(media_principal)]) -> StreamingResponse:
    """Vignette JPEG (404 si elle n'est pas prête ou si l'asset n'est pas lisible)."""
    return _derivative(request, db, storage, principal, asset_id, DerivativeKind.THUMBNAIL, "vignette")


@router.get("/assets/{asset_id}/proxy", response_class=StreamingResponse)
def get_proxy(asset_id: uuid.UUID, request: Request, db: Annotated[Session, Depends(get_db)],
              storage: Annotated[S3Storage, Depends(get_storage)],
              principal: Annotated[Principal, Depends(media_principal)]) -> StreamingResponse:
    """Proxy vidéo MP4, avec lecture partielle (`Range`)."""
    return _derivative(request, db, storage, principal, asset_id, DerivativeKind.PROXY, "proxy vidéo")


@router.get("/assets/{asset_id}/waveform", response_class=StreamingResponse)
def get_waveform(asset_id: uuid.UUID, request: Request, db: Annotated[Session, Depends(get_db)],
                 storage: Annotated[S3Storage, Depends(get_storage)],
                 principal: Annotated[Principal, Depends(media_principal)]) -> StreamingResponse:
    """Forme d'onde du lecteur (JSON : crêtes audio en dBFS par canal et par tranche de `bucket` secondes, calculées
    sur le son du proxy). 404 si elle n'est pas prête ou si l'asset n'est pas lisible."""
    return _derivative(request, db, storage, principal, asset_id, DerivativeKind.WAVEFORM, "forme d'onde")


@router.get("/assets/{asset_id}/pivot", response_class=StreamingResponse)
def get_pivot(asset_id: uuid.UUID, request: Request, db: Annotated[Session, Depends(get_db)],
              storage: Annotated[S3Storage, Depends(get_storage)],
              principal: Annotated[Principal, Depends(media_principal)]) -> StreamingResponse:
    """Fichier au format pivot, en téléchargement. Si la source était déjà au format pivot : l'original. Droit
    « Télécharger l'original » requis (copie pleine qualité)."""
    check_capability(db, principal, "assets.download")
    asset: Asset = _asset_for(db, principal, asset_id, Right.READ)
    d = next((x for x in asset.derivatives if x.kind is DerivativeKind.PIVOT), None)
    if d is None or d.status is not DerivativeStatus.READY:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"format pivot non disponible (état : {d.status.value if d else 'absent'})")
    if d.uses_original:
        _not_archived(asset)
    key = asset.storage_key if d.uses_original else d.storage_key
    base = asset.filename.rsplit(".", 1)[0] if "." in asset.filename else asset.filename
    name = asset.filename if d.uses_original else f"{base}_pivot.{d.format}"
    return _stream(request, storage, key, "application/octet-stream", _attachment(name), db=db)


def _not_archived(asset: Asset) -> None:
    from mam.storage_refs import archived_reason
    if reason := archived_reason(asset):
        raise HTTPException(status.HTTP_409_CONFLICT, reason)


def _attachment(filename: str) -> str:
    ascii_name = re.sub(r'[^A-Za-z0-9._-]+', "_", filename).strip("._") or "media"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"


@router.get("/assets/{asset_id}/original", response_class=StreamingResponse,
            responses={409: {"description": "original archivé (à restaurer)"}})
def get_original(asset_id: uuid.UUID, request: Request, db: Annotated[Session, Depends(get_db)],
                 storage: Annotated[S3Storage, Depends(get_storage)],
                 principal: Annotated[Principal, Depends(media_principal)]) -> StreamingResponse:
    """Fichier original, tel que déposé, en téléchargement (jamais affiché comme une page)."""
    check_capability(db, principal, "assets.download")
    asset: Asset = _asset_for(db, principal, asset_id, Right.READ)
    _not_archived(asset)
    media_type = asset.mime_type if asset.mime_type.startswith(INLINE_FAMILIES) else "application/octet-stream"
    byte_range = request.headers.get("range") or ""
    if not byte_range or byte_range.strip().startswith("bytes=0-"):  # un téléchargement, pas chaque morceau
        audit_event(db, "asset_downloaded", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                    token_id=str(principal.token.id) if principal.token else None)
    return _stream(request, storage, asset.storage_key, media_type, _attachment(asset.filename), db=db)


@router.get("/assets/{asset_id}/versions/{number}/original", response_class=StreamingResponse)
def get_version_original(asset_id: uuid.UUID, number: int, request: Request, db: Annotated[Session, Depends(get_db)],
                         storage: Annotated[S3Storage, Depends(get_storage)],
                         principal: Annotated[Principal, Depends(media_principal)]) -> StreamingResponse:
    """Fichier d'une version (courante ou précédente) de l'original, en téléchargement. Droit read."""
    check_capability(db, principal, "assets.download")
    asset: Asset = _asset_for(db, principal, asset_id, Right.READ)
    if number == asset.file_version:
        key, filename, mime = asset.storage_key, asset.filename, asset.mime_type
    else:
        v = next((v for v in asset.versions if v.number == number), None)
        if v is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "version introuvable")
        key, filename, mime = v.storage_key, v.filename, v.mime_type
    media_type = mime if mime.startswith(INLINE_FAMILIES) else "application/octet-stream"
    byte_range = request.headers.get("range") or ""
    if not byte_range or byte_range.strip().startswith("bytes=0-"):
        audit_event(db, "asset_downloaded", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                    version=number, token_id=str(principal.token.id) if principal.token else None)
    return _stream(request, storage, key, media_type, _attachment(filename), db=db)


# --- Proxy en cours de création (ingest en direct, voir mam.live) ------------------------------------

def _live_recording(db: Session, principal: Principal, recording_id: uuid.UUID) -> IngestRecording:
    """Droit `read` sur le dossier du média s'il existe déjà (il a pu être déplacé), sinon sur le dossier
    cible de l'enregistrement ; 404 sans droit, comme pour les médias."""
    r = db.get(IngestRecording, recording_id)
    asset = db.get(Asset, r.asset_id) if r is not None and r.asset_id else None
    folder_id = asset.folder_id if asset is not None else (r.folder_id if r is not None else None)
    if r is None or folder_id is None or Right.READ not in _folder_rights(db, principal, folder_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "enregistrement introuvable")
    if r.live_status not in live.PLAYABLE or not r.live_segments:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "proxy en direct non disponible")
    return r


@router.get("/ingest/recordings/{recording_id}/live/index.m3u8")
def get_live_playlist(recording_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                      principal: Annotated[Principal, Depends(media_principal)],
                      access: Annotated[str | None, Query(max_length=128)] = None) -> Response:
    """Liste de lecture HLS (fMP4) du proxy en cours de création : segments H.264 complets et publiés ;
    `#EXT-X-ENDLIST` quand la réception est terminée. Jamais en cache (elle grossit)."""
    r = _live_recording(db, principal, recording_id)
    text = live.build_playlist(list(r.live_segments), ended=r.live_status != "live")
    if access:                     # lecteur HLS natif (sans en-tête) : le jeton média suit dans chaque URI
        suffix = "?access=" + quote(access, safe="")
        text = re.sub(r'^(seg_\d{5}\.m4s)$', lambda m: m.group(1) + suffix, text, flags=re.M)
        text = text.replace(f'URI="{live.INIT}"', f'URI="{live.INIT}{suffix}"')
    return Response(text, media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/ingest/recordings/{recording_id}/live/{name}", response_class=StreamingResponse)
def get_live_segment(recording_id: uuid.UUID, name: str, request: Request, db: Annotated[Session, Depends(get_db)],
                     storage: Annotated[S3Storage, Depends(get_storage)],
                     principal: Annotated[Principal, Depends(media_principal)]) -> StreamingResponse:
    """Segment d'initialisation (`init.mp4`) ou segment `seg_NNNNN.m4s` déjà publié."""
    r = _live_recording(db, principal, recording_id)
    if name == live.INIT:
        return _stream(request, storage, live.init_key(r.id), "video/mp4", db=db)
    m = live.SEGMENT_RE.match(name)
    if m is None or int(m.group(1)) >= len(r.live_segments):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "segment inconnu")
    return _stream(request, storage, live.segment_key(r.id, int(m.group(1))), "video/iso.segment", db=db)
