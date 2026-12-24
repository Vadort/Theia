"""API TAMS (v8.2, github.com/bbc/tams) en lecture seule : `/tams`, à activer dans Paramètres → TAMS.

Un logiciel compatible TAMS (montage, contrôle, cloud) retrouve les médias de Theia et lit leurs fichiers, avec les mêmes droits
que l'interface : session ou token d'API (permission `read`), dossiers lisibles seulement ; adresses de l'original réservées au
droit « Télécharger l'original ». Rien n'est copié (mam.tams). Les écritures (PUT, POST, DELETE) répondent 405.

Chaque fichier a deux adresses équivalentes : `theia` (l'appelant envoie son en-tête Authorization) et `theia-presigned` (jeton dans
l'adresse, valable une heure pour les seuls fichiers de ce média ; droits revérifiés à chaque lecture)."""
import base64
import json
import re
import secrets
import uuid
from datetime import datetime
from typing import Annotated
from urllib.parse import quote, urlencode

import redis
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, Security, status
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, selectinload

from mam import live, tams
from mam.api.deps import audit_event, get_db, get_principal, has_capability, require_capability, require_scope
from mam.api.media_routes import _UNAUTHORIZED, FORMAT_TYPES, _stream
from mam.api.openapi import bearer_scheme, media_scheme
from mam.auth import Principal, as_utc, hash_token, utcnow
from mam.config import get_settings
from mam.models import ApiToken, AppSetting, Asset, AssetStatus, IngestRecording, UserSession
from mam.permissions import in_folders, readable_folder_ids
from mam.queue import TaskQueue, get_queue
from mam.storage import S3Storage, StorageError, get_storage
from mam.storage_refs import archived_reason

settings_router = APIRouter(prefix="/settings", tags=["settings"])
URL_PREFIX = "mam_tams_"
REDIS_PREFIX = "mam:tams:"
URL_SECONDS = 3600
LABEL, SIGNED = "theia", "theia-presigned"
LIMIT_DEFAULT, LIMIT_MAX = 100, 1000
SCAN_BATCH, SCAN_MAX = 200, 2000                 # assets lus par requête ; au-delà, la page suivante continue
INIT_READ_MAX = 64 * 1024


# --- Réglages -------------------------------------------------------------------------------------------------------

class TamsIn(BaseModel):
    enabled: bool = Field(False, description="API TAMS en lecture seule, sur /tams")
    live_days: int = Field(0, ge=0, le=365, description="jours pendant lesquels les segments d'un direct terminé sont gardés (0 : supprimés "
                                                        "dès que le proxy définitif est prêt)")


@settings_router.get("/tams", response_model=TamsIn)
def get_tams_settings(db: Annotated[Session, Depends(get_db)],
                      principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> TamsIn:
    """Réglages TAMS : API activée, durée de conservation des segments des directs."""
    return TamsIn(**tams.get_config(db))


@settings_router.put("/tams", response_model=TamsIn)
def put_tams_settings(body: TamsIn, db: Annotated[Session, Depends(get_db)],
                      principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> TamsIn:
    """Enregistre les réglages TAMS ; pris en compte tout de suite."""
    row = db.get(AppSetting, tams.SETTING_KEY)
    if row is None:
        db.add(AppSetting(key=tams.SETTING_KEY, value=body.model_dump(), updated_by=principal.user.id))
    else:
        row.value, row.updated_by = body.model_dump(), principal.user.id
    db.commit()
    audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=tams.SETTING_KEY, **body.model_dump())
    return body


# --- Accès ----------------------------------------------------------------------------------------------------------

def enabled(request: Request, db: Annotated[Session, Depends(get_db)]) -> None:
    if not tams.get_config(db)["enabled"]:
        get_principal(request, db)                                       # sans authentification : 401, comme toute autre route
        raise HTTPException(status.HTTP_404_NOT_FOUND, "API TAMS désactivée (Paramètres → TAMS)")


router = APIRouter(prefix="/tams", tags=["TAMS"], dependencies=[Depends(enabled)])
Db = Annotated[Session, Depends(get_db)]
Reader = Annotated[Principal, Depends(require_scope("read"))]


def _get(path: str, **kw):
    """GET, et HEAD (exigé par TAMS : mêmes en-têtes, sans corps)."""
    def decorate(fn):
        router.head(path, include_in_schema=False)(fn)
        return router.get(path, response_model=None, **kw)(fn)
    return decorate


def _signed_token(principal: Principal, asset_id: uuid.UUID, queue: TaskQueue) -> str:
    token = URL_PREFIX + secrets.token_urlsafe(32)
    who = {"token_id": str(principal.token.id)} if principal.token else {"session_id": str(principal.session.id)}
    try:
        queue.r.set(REDIS_PREFIX + hash_token(token), json.dumps({**who, "asset": str(asset_id)}), ex=URL_SECONDS)
    except redis.RedisError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "adresses des fichiers temporairement indisponibles") from exc
    return token


def _signed_principal(db: Session, queue: TaskQueue, access: str | None) -> tuple[Principal, uuid.UUID]:
    """Personne (ou token d'API) pour qui l'adresse a été créée, si son accès est toujours valable, et média concerné."""
    if not access or len(access) > 128 or not access.startswith(URL_PREFIX):
        raise _UNAUTHORIZED
    try:
        raw = queue.r.get(REDIS_PREFIX + hash_token(access))
    except redis.RedisError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "accès aux médias temporairement indisponible") from exc
    data = json.loads(raw) if raw else {}
    model, key = (ApiToken, "token_id") if "token_id" in data else (UserSession, "session_id")
    record = db.get(model, uuid.UUID(data[key])) if key in data else None
    if (record is None or record.revoked_at is not None or as_utc(record.expires_at) <= utcnow() or not record.user.is_active
            or record.user.must_change_password):
        raise _UNAUTHORIZED
    principal = Principal(record.user, token=record) if model is ApiToken else Principal(record.user, session=record)
    if not principal.has_scope("read"):
        raise _UNAUTHORIZED
    return principal, uuid.UUID(data["asset"])


# --- Lecture des médias ---------------------------------------------------------------------------------------------

def _has_audio(storage: S3Storage, r: IngestRecording) -> bool:
    """Le direct a-t-il du son ? Lu dans son segment d'initialisation (quelques Ko)."""
    try:
        obj = storage.open(live.init_key(r.id), f"bytes=0-{INIT_READ_MAX - 1}")
        try:
            return b"mp4a" in b"".join(obj.chunks)
        finally:
            obj.close()
    except StorageError:
        return True


def _items(db: Session, storage: S3Storage, assets: list[Asset], recordings: list[IngestRecording]) -> list[tams.Item]:
    """`recordings` : directs sans asset prêt. Ceux des assets donnés sont retrouvés ici."""
    ids = [a.id for a in assets]
    by_asset = {r.asset_id: r for r in db.scalars(select(IngestRecording).where(
        IngestRecording.asset_id.in_(ids), IngestRecording.live_status.in_(tams.LIVE_STATES)))} if ids else {}
    out = [tams.Item(r.asset_id, r.folder_id, None, r) for r in recordings if r.live_segments]
    out += [tams.Item(a.id, a.folder_id, a, by_asset.get(a.id)) for a in assets]
    for item in out:
        if item.recording is not None and item.recording.live_segments:
            known = tams.essences(item.asset.media_metadata) if item.asset is not None else []
            item.live_audio = any(e.format == tams.AUDIO for e in known) if known else _has_audio(storage, item.recording)
    return out


def _find(db: Session, storage: S3Storage, principal: Principal, asset_ids: list[uuid.UUID]) -> tams.Item | None:
    """Média lisible parmi ces identifiants (asset indexé, ou direct en cours)."""
    readable = readable_folder_ids(db, principal)
    a = db.scalar(select(Asset).where(Asset.id.in_(asset_ids), Asset.subclip_id.is_(None)).options(selectinload(Asset.derivatives)).limit(1))
    if a is not None and a.status is AssetStatus.INDEXED:
        return _items(db, storage, [a], [])[0] if a.folder_id in readable else None
    r = db.scalar(select(IngestRecording).where(IngestRecording.asset_id.in_(asset_ids), IngestRecording.live_status.in_(tams.LIVE_STATES)).limit(1))
    folder = a.folder_id if a is not None else r.folder_id if r is not None else None
    if r is None or folder not in readable:
        return None
    return next(iter(_items(db, storage, [], [r])), None)


def _entity(db: Session, storage: S3Storage, principal: Principal, entity_id: str, flows: bool) -> tuple[tams.Item, dict, list[dict]]:
    try:
        wanted = uuid.UUID(entity_id)
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "identifiant invalide") from None
    item = _find(db, storage, principal, tams.asset_candidates(wanted, flows))
    if item is not None:
        docs = tams.flows_of(item)
        found = next((d for d in (docs if flows else tams.sources_of(item, docs)) if d["id"] == str(wanted)), None)
        if found is not None:
            return item, found, docs
    raise HTTPException(status.HTTP_404_NOT_FOUND, "Flow introuvable" if flows else "Source introuvable")


# --- Listes ---------------------------------------------------------------------------------------------------------

SORTS = {"created": Asset.created_at, "updated": Asset.updated_at, "metadata_updated": Asset.updated_at, "label": Asset.title}


def _bad(message: str) -> HTTPException:
    return HTTPException(status.HTTP_400_BAD_REQUEST, message)


def _flag(value: str, name: str) -> bool:
    if value.lower() not in ("true", "false"):
        raise _bad(f"{name} : true ou false attendu")
    return value.lower() == "true"


def _query(request: Request, allowed: set[str], tags: tuple[str, ...] = ()) -> dict[str, str]:
    """Paramètres de la requête ; un paramètre inconnu est refusé plutôt qu'ignoré (liste non filtrée à l'insu du client)."""
    params = dict(request.query_params)
    for key in params:
        if key not in allowed and not key.startswith(tags or ("\x00",)):
            raise _bad(f"paramètre inconnu : {key[:80]}")
    return params


def _limit(params: dict) -> int:
    try:
        n = int(params.get("limit") or LIMIT_DEFAULT)
    except ValueError:
        raise _bad("limit : nombre attendu") from None
    if n < 1:
        raise _bad("limit : 1 au moins")
    return min(n, LIMIT_MAX)


def _encode(key: list) -> str:
    return base64.urlsafe_b64encode(json.dumps(key, separators=(",", ":")).encode()).decode().rstrip("=")


def _decode(page: str, size: int) -> list:
    try:
        key = json.loads(base64.urlsafe_b64decode(page + "=" * (-len(page) % 4)))
        if isinstance(key, list) and len(key) == size:
            return key
    except (ValueError, TypeError):
        pass
    raise _bad("page : clé illisible")


def _tag_filter(params: dict, prefix: str = ""):
    checks = []
    for key, value in params.items():
        if key.startswith(f"{prefix}tag."):
            name, values = key[len(prefix) + 4:], set(value.split(","))
            checks.append(lambda t, n=name, v=values: bool(v & set(t.get(n) if isinstance(t.get(n), list) else [t[n]] if n in t else [])))
        elif key.startswith(f"{prefix}tag_exists."):
            checks.append(lambda t, n=key[len(prefix) + 11:], w=_flag(value, key): (n in t) is w)
    return lambda doc: all(c(doc.get("tags") or {}) for c in checks)


def _paged(request: Request, body: list, limit: int, next_key: str | None, reverse: bool = False, **extra) -> JSONResponse:
    headers = {"X-Paging-Limit": str(limit), "X-Paging-Count": str(len(body)), "X-Paging-Reverse-Order": str(reverse).lower(), "Cache-Control": "no-store", **extra}
    if next_key:
        query = urlencode([(k, v) for k, v in request.query_params.multi_items() if k != "page"] + [("page", next_key)])
        headers.update({"X-Paging-NextKey": next_key, "Link": f'<{_base(request)}{request.url.path}?{query}>; rel="next"'})
    return JSONResponse(body, headers=headers)


def _base(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def _listing(request: Request, db: Session, storage: S3Storage, principal: Principal, params: dict, documents, keep) -> JSONResponse:
    """Page de Sources ou de Flows : médias lisibles, du plus récent au plus ancien (ou `sort_by`), chacun donnant ses documents."""
    sort = params.get("sort_by") or "created"
    if sort not in SORTS:
        raise _bad("sort_by : valeur inconnue")
    reverse, limit = _flag(params.get("reverse_order", "false"), "reverse_order"), _limit(params)
    column = SORTS[sort]
    down = (sort != "label") is not reverse                              # dates : plus récent d'abord ; titre : ordre alphabétique
    readable = readable_folder_ids(db, principal)
    q = select(Asset).where(Asset.status == AssetStatus.INDEXED, Asset.subclip_id.is_(None), in_folders(db, Asset.folder_id, readable)).options(selectinload(Asset.derivatives))
    if params.get("label") is not None:
        q = q.where(Asset.title == params["label"])
    q = q.order_by(column.desc() if down else column.asc(), Asset.id.desc() if down else Asset.id.asc())
    after, skip, out = None, 0, []
    if params.get("page"):
        value, last, skip = _decode(params["page"], 3)
        try:
            after = (value if sort == "label" else datetime.fromisoformat(value), uuid.UUID(last)) if last else None
            skip = int(skip)
        except (ValueError, TypeError):
            raise _bad("page : clé illisible") from None

    def key(position, n: int) -> str:
        return _encode([None, None, n] if position is None else [position[0] if sort == "label" else position[0].isoformat(), str(position[1]), n])

    if after is None:                                                    # directs en cours, sans asset prêt : toujours en tête
        running = [r for r in db.scalars(select(IngestRecording).outerjoin(Asset, Asset.id == IngestRecording.asset_id).where(
            IngestRecording.live_status.in_(live.PLAYABLE), or_(Asset.id.is_(None), Asset.status != AssetStatus.INDEXED),
            func.coalesce(Asset.folder_id, IngestRecording.folder_id).is_not(None)).order_by(IngestRecording.started_at.desc()).limit(100))]
        folders = {a.id: a.folder_id for a in db.scalars(select(Asset).where(Asset.id.in_([r.asset_id for r in running])))} if running else {}
        docs = [d for item in _items(db, storage, [], [r for r in running if folders.get(r.asset_id, r.folder_id) in readable])
                for d in documents(item) if keep(d) and params.get("label") in (None, d["label"])]
        if len(docs) - skip > limit:
            return _paged(request, docs[skip:skip + limit], limit, key(None, skip + limit), reverse)
        if docs[skip:]:
            out, skip = docs[skip:], 0
        elif skip >= len(docs):
            skip -= len(docs)
    scanned = 0
    while True:
        page = q
        if after is not None:
            v, i = after
            page = q.where(or_(column < v, and_(column == v, Asset.id < i)) if down else or_(column > v, and_(column == v, Asset.id > i)))
        assets = list(db.scalars(page.limit(SCAN_BATCH)))
        for item in _items(db, storage, assets, []):
            docs = [d for d in documents(item) if keep(d)]
            free = limit - len(out)
            if len(docs) - skip > free:
                out += docs[skip:skip + free]
                return _paged(request, out, limit, key(after, skip + free), reverse)
            out += docs[skip:]
            skip, after = 0, (getattr(item.asset, column.key), item.asset.id)
        scanned += len(assets)
        if len(assets) < SCAN_BATCH:
            return _paged(request, out, limit, None, reverse)
        if len(out) >= limit or scanned >= SCAN_MAX:
            return _paged(request, out, limit, key(after, 0), reverse)


def _collected(params: dict):
    if "collected_by_ids" not in params:
        return lambda d: True
    wanted = {x for x in params["collected_by_ids"].split(",") if x}
    return lambda d: bool(wanted & set(d.get("collected_by") or [])) if wanted else not d.get("collected_by")


# --- Service --------------------------------------------------------------------------------------------------------

@_get("")
def tams_root(principal: Reader) -> list[str]:
    """Points d'entrée de l'API TAMS."""
    return ["service", "flows", "sources", "objects", "flow-delete-requests"]


@_get("/service")
def tams_service(principal: Reader) -> dict:
    """Description du service TAMS : version de la norme, durée de validité des adresses."""
    return {"name": "Theia", "description": "Médias de Theia, en lecture seule", "type": "urn:x-tams:service.theia", "api_version": tams.API_VERSION,
            "min_object_timeout": "600:0", "min_presigned_url_timeout": f"{URL_SECONDS}:0", "event_stream_mechanisms": []}


@_get("/service/storage-backends")
def tams_storage_backends(request: Request, principal: Reader) -> Response:
    """Stockage vu par TAMS : un seul, servi par Theia (stockage objet et stockages SMB/NFS confondus)."""
    params = _query(request, {"limit", "page", "reverse_order"}, ("tag.", "tag_exists."))
    items = [{"id": tams.STORAGE_ID, "label": LABEL, "store_type": "http_object_store", "provider": "theia", "store_product": "Theia", "default_storage": True}]
    return _paged(request, [x for x in items if _tag_filter(params)(x)], _limit(params), None)


@_get("/service/profiles")
def tams_profiles(request: Request, principal: Reader) -> Response:
    """Profils de Flows : aucun (Theia ne reçoit pas de Flows)."""
    return _paged(request, [], LIMIT_DEFAULT, None)


@_get("/flow-delete-requests")
def tams_delete_requests(request: Request, principal: Reader) -> Response:
    """Demandes de suppression : aucune (lecture seule)."""
    return _paged(request, [], LIMIT_DEFAULT, None)


# --- Sources --------------------------------------------------------------------------------------------------------

Store = Annotated[S3Storage, Depends(get_storage)]


@_get("/sources")
def tams_sources(request: Request, db: Db, storage: Store, principal: Reader) -> Response:
    """Sources : une par média lisible (identifiant de l'asset), plus une par piste. Filtres de la norme : label, format, tag.*, tag_exists.*,
    collected_by_ids ; tri `sort_by`, pages `limit` et `page`."""
    params = _query(request, {"label", "format", "sort_by", "reverse_order", "collected_by_ids", "limit", "page"}, ("tag.", "tag_exists."))
    tags, collected = _tag_filter(params), _collected(params)
    return _listing(request, db, storage, principal, params, lambda item: tams.sources_of(item, tams.flows_of(item)),
                    lambda d: params.get("format") in (None, d["format"]) and tags(d) and collected(d))


@_get("/sources/{source_id}")
def tams_source(source_id: str, db: Db, storage: Store, principal: Reader) -> Response:
    """Une Source."""
    return JSONResponse(_entity(db, storage, principal, source_id, False)[1])


def _property(doc: dict, name: str) -> Response:
    if name not in doc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "propriété non renseignée")
    return JSONResponse(doc[name])


@_get("/sources/{source_id}/tags/{name}")
def tams_source_tag(source_id: str, name: str, db: Db, storage: Store, principal: Reader) -> Response:
    """Un tag d'une Source."""
    return _property(_entity(db, storage, principal, source_id, False)[1]["tags"], name)


@_get("/sources/{source_id}/{name}")
def tams_source_property(source_id: str, name: str, db: Db, storage: Store, principal: Reader) -> Response:
    """Tags, titre (`label`) ou description d'une Source."""
    if name not in ("tags", "label", "description"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "propriété inconnue")
    return _property(_entity(db, storage, principal, source_id, False)[1], name)


# --- Flows ----------------------------------------------------------------------------------------------------------

FLOW_FILTERS = {"source_id", "timerange", "format", "codec", "profile_id", "label", "reverse_order", "sort_by", "status", "frame_width", "frame_height",
                "init_segments", "collected_by_ids", "limit", "page"}


def _range(params: dict) -> tuple | None | bool:
    """Intervalle demandé ; False : pas de filtre ; None : intervalle vide."""
    if not params.get("timerange") or params["timerange"] == "_":
        return False
    try:
        return tams.parse_range(params["timerange"])
    except ValueError as exc:
        raise _bad(str(exc)) from None


def _flow_filter(params: dict):
    wanted, tags, collected = _range(params), _tag_filter(params), _collected(params)
    equal = {k: params[k] for k in ("source_id", "format", "codec", "profile_id", "status") if k in params}
    essence = {}
    for k in ("frame_width", "frame_height"):
        if k in params:
            if not params[k].isdigit():
                raise _bad(f"{k} : nombre attendu")
            essence[k] = int(params[k])
    init = _flag(params["init_segments"], "init_segments") if "init_segments" in params else None

    def keep(d: dict) -> bool:
        p = d.get("essence_parameters") or {}
        if any(d.get(k) != v for k, v in equal.items()) or any(p.get(k) != v for k, v in essence.items()):
            return False
        if init is not None and bool(p.get("init_segments")) is not init:
            return False
        if wanted is not False:
            here = tams.parse_range(d["timerange"])
            if (wanted is None) is not (here is None) or (here is not None and not tams.overlaps(wanted, here[0], here[2])):
                return False
        return tags(d) and collected(d)
    return keep


@_get("/flows")
def tams_flows(request: Request, db: Db, storage: Store, principal: Reader) -> Response:
    """Flows : original, proxy et direct de chaque média lisible, avec un Flow par piste s'il y en a plusieurs. Filtres de la norme."""
    params = _query(request, FLOW_FILTERS, ("tag.", "tag_exists."))
    keep = _flow_filter(params)
    if "source_id" in params:                                            # un seul média : pas besoin de parcourir la liste
        limit, reverse = _limit(params), _flag(params.get("reverse_order", "false"), "reverse_order")
        try:
            item = _find(db, storage, principal, tams.asset_candidates(uuid.UUID(params["source_id"]), False))
        except ValueError:
            raise _bad("source_id : UUID attendu") from None
        docs = [d for d in tams.flows_of(item) if keep(d) and params.get("label") in (None, d["label"])] if item else []
        at = _decode(params["page"], 1)[0] if params.get("page") else 0
        if not isinstance(at, int) or at < 0:
            raise _bad("page : clé illisible")
        return _paged(request, docs[at:at + limit], limit, _encode([at + limit]) if len(docs) > at + limit else None, reverse)
    return _listing(request, db, storage, principal, params, tams.flows_of, keep)


@_get("/flows/{flow_id}")
def tams_flow(flow_id: str, request: Request, db: Db, storage: Store, principal: Reader) -> Response:
    """Un Flow : caractéristiques techniques, conteneur, intervalle disponible."""
    params = _query(request, {"include_timerange", "timerange"})
    doc = dict(_entity(db, storage, principal, flow_id, True)[1])
    wanted = _range(params)
    if wanted is not False and (here := tams.parse_range(doc["timerange"])) is not None:
        doc["timerange"] = doc["timerange"] if tams.overlaps(wanted, here[0], here[2]) else "()"
    return JSONResponse(doc)


@_get("/flows/{flow_id}/segments")
def tams_segments(flow_id: str, request: Request, db: Db, storage: Store, principal: Reader, queue: Annotated[TaskQueue, Depends(get_queue)]) -> Response:
    """Segments d'un Flow dans l'ordre du temps, avec l'adresse de leurs fichiers. Original : adresses absentes sans le droit
    « Télécharger l'original », ou si le fichier est archivé ou introuvable. Flow inconnu : liste vide."""
    params = _query(request, {"object_id", "timerange", "reverse_order", "limit", "page", "include_object_timerange", *URL_FILTERS}, ("storage_backend_tag",))
    limit, reverse, wanted = _limit(params), _flag(params.get("reverse_order", "false"), "reverse_order"), _range(params)
    try:
        uuid.UUID(flow_id)
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "identifiant invalide") from None
    try:
        item, doc, _ = _entity(db, storage, principal, flow_id, True)
    except HTTPException:
        return _paged(request, [], limit, None, reverse)
    rows = [s for s in item.segments.get(doc["id"], []) if (wanted is False or tams.overlaps(wanted, s.start, s.end))
            and params.get("object_id") in (None, s.object_id)]
    rows = rows[::-1] if reverse else rows
    if params.get("page"):                                               # clé : début du dernier segment reçu (un direct s'allonge)
        last = _decode(params["page"], 1)[0]
        if not isinstance(last, int):
            raise _bad("page : clé illisible")
        rows = [s for s in rows if (s.start < last if reverse else s.start > last)]
    page = rows[:limit]
    urls = _urls(request, db, principal, queue, item, params) if page else None
    whole = _flag(params.get("include_object_timerange", "false"), "include_object_timerange")
    body = []
    for s in page:
        where = "[0:0]" if s.end == s.start else tams.timerange(s.start, s.end)
        seg = {"object_id": s.object_id, "timerange": where, "get_urls": urls(s.object_id)}
        if s.offset:
            seg["ts_offset"] = tams.ts(s.offset)
        if whole:
            seg["object_timerange"] = tams.timerange(s.start - (s.offset or 0), s.end - (s.offset or 0)) if s.end > s.start else where
        if s.init_id:
            seg["init_object"] = {"object_id": s.init_id, "get_urls": urls(s.init_id)}
        body.append(seg)
    extra = {"X-Paging-Timerange": tams.timerange(min(s.start for s in page), max(s.end for s in page)) if page else "()"}
    return _paged(request, body, limit, _encode([page[-1].start]) if len(rows) > limit else None, reverse, **extra)


@_get("/flows/{flow_id}/tags/{name}")
def tams_flow_tag(flow_id: str, name: str, db: Db, storage: Store, principal: Reader) -> Response:
    """Un tag d'un Flow."""
    return _property(_entity(db, storage, principal, flow_id, True)[1]["tags"], name)


@_get("/flows/{flow_id}/{name}")
def tams_flow_property(flow_id: str, name: str, db: Db, storage: Store, principal: Reader) -> Response:
    """Une propriété d'un Flow : tags, label, description, read_only, status, flow_collection, avg_bit_rate, max_bit_rate."""
    if name not in ("tags", "label", "description", "read_only", "status", "flow_collection", "avg_bit_rate", "max_bit_rate"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "propriété inconnue")
    return _property(_entity(db, storage, principal, flow_id, True)[1], name)


# --- Objets ---------------------------------------------------------------------------------------------------------

URL_FILTERS = {"verbose_storage", "accept_get_urls", "accept_storage_ids", "presigned"}


def _urls(request: Request, db: Session, principal: Principal, queue: TaskQueue, item: tams.Item, params: dict):
    """Fonction objet → adresses, selon les filtres demandés ; un seul jeton pour toute la réponse."""
    accept = params["accept_get_urls"].split(",") if "accept_get_urls" in params else None
    storages = [x for x in (params.get("accept_storage_ids") or "").split(",") if x]
    signed = _flag(params["presigned"], "presigned") if "presigned" in params else None
    verbose = _flag(params.get("verbose_storage", "false"), "verbose_storage")
    backend = {"tags": {}}
    renamed = {k.replace("storage_backend_", ""): v for k, v in params.items() if k.startswith("storage_backend_")}
    labels = [x for x in (LABEL, SIGNED) if accept is None or x in accept] if (not storages or tams.STORAGE_ID in storages) and _tag_filter(renamed)(backend) else []
    labels = [x for x in labels if signed is None or (x == SIGNED) is signed]
    a = item.asset
    original = a is not None and has_capability(db, principal, "assets.download") and archived_reason(a) is None and a.missing_since is None
    token = _signed_token(principal, item.asset_id, queue) if SIGNED in labels else None

    def build(obj: str) -> list[dict]:
        if obj.startswith("original-") and not original:
            return []
        url = f"{_base(request)}/tams/content/{obj}"
        more = {"storage_id": tams.STORAGE_ID, "store_type": "http_object_store", "provider": "theia", "store_product": "Theia", "controlled": True} if verbose else {}
        return [{"label": x, "presigned": x == SIGNED, "url": f"{url}?access={quote(token, safe='')}" if x == SIGNED else url, **more} for x in labels]
    return build


def _object(db: Session, storage: S3Storage, principal: Principal, object_id: str) -> tuple[tams.Item, str, uuid.UUID, str]:
    parsed = tams.parse_object(object_id)
    if parsed is not None:
        rendition, owner, number = parsed
        asset_id = owner
        if rendition == "live":
            r = db.get(IngestRecording, owner)
            asset_id = r.asset_id if r is not None else None
        item = _find(db, storage, principal, [asset_id]) if asset_id else None
        if item is not None:
            tams.flows_of(item)
            if any(object_id in (s.object_id, s.init_id) for rows in item.segments.values() for s in (rows[:1] if number == "init" else rows)):
                return item, rendition, owner, number
    raise HTTPException(status.HTTP_404_NOT_FOUND, "objet introuvable")


@_get("/objects/{object_id}")
def tams_object(object_id: str, request: Request, db: Db, storage: Store, principal: Reader, queue: Annotated[TaskQueue, Depends(get_queue)]) -> Response:
    """Un objet (fichier) : Flows qui l'emploient et adresses de lecture."""
    params = _query(request, {"limit", "page", *URL_FILTERS}, ("flow_tag.", "flow_tag_exists.", "storage_backend_tag"))
    item, rendition, _, number = _object(db, storage, principal, object_id)
    flow = tams.flow_uuid(item.asset_id, rendition)
    doc = next(d for d in tams.flows_of(item) if d["id"] == flow)
    segment = next(s for s in item.segments[flow] if object_id in (s.object_id, s.init_id))
    urls = _urls(request, db, principal, queue, item, params)
    out = {"id": object_id, "referenced_by_flows": [flow] if _tag_filter(params, "flow_")(doc) else [], "first_referenced_by_flow": flow, "get_urls": urls(object_id)}
    if number != "init":
        shift = segment.offset or 0
        out["timerange"] = "[0:0]" if segment.end == segment.start else tams.timerange(segment.start - shift, segment.end - shift)
        if segment.init_id:
            out["init_object"] = {"id": segment.init_id, "get_urls": urls(segment.init_id)}
    return JSONResponse(out, headers={"X-Paging-Limit": str(_limit(params)), "Cache-Control": "no-store"})


@router.get("/content/{object_id}", response_class=StreamingResponse)
def tams_content(object_id: str, request: Request, db: Db, storage: Store, queue: Annotated[TaskQueue, Depends(get_queue)],
                 access: Annotated[str | None, Security(media_scheme)] = None,
                 _bearer: Annotated[HTTPAuthorizationCredentials | None, Security(bearer_scheme, scopes=["read"])] = None) -> StreamingResponse:
    """Fichier d'un objet TAMS (lecture partielle possible) : en-tête Authorization, ou jeton de l'adresse signée."""
    bound = None
    if request.headers.get("authorization"):
        principal = require_scope("read")(get_principal(request, db), db)
    else:
        principal, bound = _signed_principal(db, queue, access)
    item, rendition, owner, number = _object(db, storage, principal, object_id)
    if bound is not None and bound != item.asset_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "objet introuvable")
    if rendition == "live":
        key, mime = (live.init_key(owner), "video/mp4") if number == "init" else (live.segment_key(owner, int(number)), "video/iso.segment")
        return _stream(request, storage, key, mime, db=db)
    if rendition == "proxy":
        proxy = tams.proxy_of(item.asset)
        return _stream(request, storage, proxy.storage_key, FORMAT_TYPES.get((proxy.format or "").lower(), "application/octet-stream"), db=db)
    a = item.asset
    if not has_capability(db, principal, "assets.download"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "droit « Télécharger l'original » requis")
    if reason := archived_reason(a):
        raise HTTPException(status.HTTP_409_CONFLICT, reason)
    byte_range = (request.headers.get("range") or "").strip()
    if not byte_range or byte_range.startswith("bytes=0-"):
        audit_event(db, "asset_downloaded", user_id=str(principal.user.id), target_type="asset", target_id=str(a.id), via="tams",
                    token_id=str(principal.token.id) if principal.token else None)
    mime = tams.container(a.filename, a.mime_type)
    # Fichier déposé par un utilisateur : jamais affiché comme une page par le navigateur.
    mime = mime if re.match(r"(video|audio|image)/|application/mxf$", mime) and mime != "image/svg+xml" else "application/octet-stream"
    return _stream(request, storage, a.storage_key, mime, "attachment", db=db)
