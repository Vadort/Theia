"""Routes des assets. Chaque accès est contrôlé par les droits du dossier de l'asset.

- Asset non lisible (dossier sans droit `read`, ou asset inexistant) : 404, sans révéler son existence.
- Lisible mais droit insuffisant (`edit`, `delete`) : 403, audité.
- Asset sans dossier : réservé aux administrateurs (session).
"""
import logging
import uuid
from datetime import date, datetime
from typing import Annotated

from starlette.concurrency import run_in_threadpool
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from mam import object_quota
from mam.api.bulk import BulkIdsIn, BulkResultOut, run_bulk
from mam.api.deps import audit_event, check_capability, get_db, has_capability, not_archived, require_scope
from mam.api.uploads import UploadForm, multipart_schema, read_upload_form, upload_body_max
from mam.asset_files import files_of, release_files
from mam.auth import Principal
from mam.config import get_settings
from mam import live
from mam.mediatypes import extension, resolve
from mam.projects import LUT_KINDS
from mam.models import Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, Folder, IngestRecording
from mam.permissions import ALL_RIGHTS, Right, default_folder, effective_rights, readable_folder_ids
from mam.pivot import get_pivot_settings, request_pivot
from mam.pivot import profile as pivot_profile
from mam.queue import TaskQueue, get_queue
from mam.schemas import AssetDetailOut, AssetOut, RetryOut, SearchItemOut, SearchOut
from mam.metadata_fields import FieldDef, clean_value, field_text
from mam.search.criteria import MAX_LENGTH, parse_where
from mam.search.index import SearchIndex, field_definitions, get_search_index
from mam.search.query import MAX_WINDOW, SearchParams, Sort, search
from mam.storage import S3Storage, StorageError, get_storage

log = logging.getLogger("mam.api.assets")
router = APIRouter(tags=["assets"])
INDEX_QUEUE, DERIVE_QUEUE = "index", "derive"


def _deny(db: Session, principal: Principal, target_type: str, target_id, right: Right) -> HTTPException:
    audit_event(db, "access_denied", user_id=str(principal.user.id),
                token_id=str(principal.token.id) if principal.token else None,
                target_type=target_type, target_id=str(target_id), reason="right_missing", right=right.value)
    return HTTPException(status.HTTP_403_FORBIDDEN, f"droit « {right.value} » requis")


def _folder_rights(db: Session, principal: Principal, folder_id: uuid.UUID | None) -> frozenset[Right]:
    if folder_id is None:
        return ALL_RIGHTS if principal.user.is_admin and not principal.is_token else frozenset()
    folder = db.get(Folder, folder_id)
    return effective_rights(db, principal, folder) if folder else frozenset()


def _asset_for(db: Session, principal: Principal, asset_id: uuid.UUID, right: Right) -> Asset:
    asset = db.get(Asset, asset_id)
    rights = _folder_rights(db, principal, asset.folder_id) if asset else frozenset()
    if Right.READ not in rights:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "asset introuvable")
    if right not in rights:
        raise _deny(db, principal, "asset", asset_id, right)
    return asset


async def _asset_upload(request: Request, principal: Annotated[Principal, Depends(require_scope("upload"))],
                        db: Annotated[Session, Depends(get_db)]):
    """Formulaire du dépôt, lu seulement une fois la requête authentifiée (mam.api.uploads). La connexion prise par
    l'authentification est rendue avant la lecture du fichier (envoi parfois long ; dépôts hors contrôle d'admission)."""
    await run_in_threadpool(db.commit)
    async with read_upload_form(request, ("title", "folder_id")) as form:
        yield principal, form


@router.post("/assets", response_model=AssetOut, status_code=status.HTTP_201_CREATED, max_body_size=upload_body_max(),
             openapi_extra=multipart_schema(["title", "file"], {
                 "title": {"type": "string", "minLength": 1, "maxLength": 255},
                 "folder_id": {"type": "string", "format": "uuid", "description": "dossier cible ; défaut : « Médias »"}}))
def create_asset(
    upload: Annotated[tuple[Principal, UploadForm], Depends(_asset_upload)],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[S3Storage, Depends(get_storage)],
    queue: Annotated[TaskQueue, Depends(get_queue)],
) -> Asset:
    """Importe un média (multipart : `title`, `file`, `folder_id` facultatif) : fichier stocké tel quel, indexation
    puis vignette et proxy lancées. Droit de dépôt sur le dossier ; fichier vide 400, trop volumineux 413.
    Sans authentification : 401 sans que le corps soit lu (mam.api.uploads)."""
    principal, form = upload
    title = form.text("title", 255, required=True)
    raw_folder = form.text("folder_id", 64)
    try:
        folder_id = uuid.UUID(raw_folder) if raw_folder else None
    except ValueError:
        raise HTTPException(422, [{"loc": ["body", "folder_id"], "type": "uuid_parsing", "msg": "identifiant de dossier invalide"}]) from None
    file = form.file
    # Droits sur le dossier vérifiés avant tout envoi vers le stockage objet.
    folder = db.get(Folder, folder_id) if folder_id else default_folder(db)
    rights = effective_rights(db, principal, folder) if folder else frozenset()
    if not rights:
        db.rollback()
        raise HTTPException(status.HTTP_404_NOT_FOUND, "dossier introuvable")
    if Right.UPLOAD not in rights:
        db.rollback()
        raise _deny(db, principal, "folder", folder.id, Right.UPLOAD)

    size = file.size or 0
    if size == 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "fichier vide")
    if size > get_settings().max_upload_bytes:
        raise HTTPException(413, "fichier trop volumineux")
    full = object_quota.refusal(db, size)               # espace des médias (MINIO_MAX_SIZE) : refus clair
    if full:
        db.rollback()
        raise HTTPException(507, full)
    filename = (file.filename or "").strip()[:255]
    if not filename:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "nom de fichier manquant")
    if extension(filename) in LUT_KINDS:
        db.rollback()
        raise HTTPException(422, [{"loc": ["body", "file"], "type": "value_error", "msg": "une LUT n'a pas de fiche : ajoutez-la dans un projet DaVinci Resolve (.drp)"}])
    mime_type = resolve(file.content_type, filename)   # type générique du navigateur : déduit de l'extension

    asset_id = uuid.uuid4()
    # La clé ne contient aucune donnée utilisateur : seul l'identifiant généré.
    key = f"originals/{asset_id}"
    try:
        storage.put(key, file.file, mime_type)
    except StorageError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "stockage objet indisponible") from exc

    asset = Asset(id=asset_id, title=title, filename=filename, mime_type=mime_type, size_bytes=size,
                  storage_key=key, folder_id=folder.id)
    try:
        db.add(asset)
        db.commit()
        object_quota.note(size)
    except Exception:
        db.rollback()
        try:
            storage.delete(key)  # pas d'objet orphelin si l'écriture en base échoue
        except StorageError:
            pass
        raise
    db.refresh(asset)
    try:
        queue.enqueue(INDEX_QUEUE, "index", str(asset.id))
    except Exception:
        # L'asset reste « pending » ; le rattrapage depuis PostgreSQL le remettra en file.
        log.exception("média importé mais tâche d'indexation non créée (file Redis indisponible) : le rattrapage la créera", extra={"event": "index_task_not_queued", "action": "si le message se répète : vérifier le service Redis", "asset_id": str(asset.id)})
    audit_event(db, "asset_uploaded", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                folder_id=str(asset.folder_id), size_bytes=size,
                token_id=str(principal.token.id) if principal.token else None)
    return asset


def get_search_backend() -> SearchIndex | None:
    """Index Elasticsearch, ou None si SEARCH_BACKEND=postgres (recherche SQL uniquement)."""
    return None if get_settings().search_backend == "postgres" else get_search_index()


@router.get("/assets", response_model=SearchOut)
def search_assets(
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    principal: Annotated[Principal, Depends(require_scope("read"))],
    index: Annotated[SearchIndex | None, Depends(get_search_backend)],
    q: Annotated[str | None, Query(max_length=255, description="texte libre (titre, nom de fichier, métadonnées descriptives ; ID court de 6 caractères en égalité exacte)")] = None,
    title: Annotated[str | None, Query(max_length=255, description="mots du titre")] = None,
    filename: Annotated[str | None, Query(max_length=255, description="mots du nom de fichier")] = None,
    type: Annotated[str | None, Query(max_length=127, description="type MIME exact (video/mp4), famille (video) ou subclip")] = None,
    status: Annotated[AssetStatus | None, Query()] = None,
    folder_id: Annotated[uuid.UUID | None, Query(description="limiter à ce dossier (sans sous-dossiers)")] = None,
    sort: Annotated[Sort | None, Query(description="relevance (défaut avec texte), newest (défaut), oldest, title")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    tag: Annotated[str | None, Query(max_length=50, description="mot-clé (exact, casse et accents indifférents)")] = None,
    programme: Annotated[str | None, Query(max_length=500, description="émission (exacte)")] = None,
    author: Annotated[str | None, Query(max_length=500, description="journaliste / auteur (exact)")] = None,
    location: Annotated[str | None, Query(max_length=500, description="lieu de tournage (exact)")] = None,
    shot_from: Annotated[date | None, Query(description="date de tournage à partir de (AAAA-MM-JJ)")] = None,
    shot_to: Annotated[date | None, Query(description="date de tournage jusqu'au (AAAA-MM-JJ, inclus)")] = None,
    field: Annotated[list[str] | None, Query(max_length=10, description="« clé=valeur » d'un champ du schéma, répétable")] = None,
    where: Annotated[str | None, Query(max_length=MAX_LENGTH, description="recherche avancée : « champ:opérateur:valeur » séparés par « ; » (ex. type:not:subclip;resolution:gte:1080)")] = None,
) -> SearchOut:
    """Recherche limitée aux dossiers lisibles par le principal. Elasticsearch si disponible,
    sinon repli SQL signalé par `degraded: true` et l'en-tête `X-Search-Degraded`."""
    if offset + limit > MAX_WINDOW:
        raise HTTPException(422, f"offset + limit ne peut pas dépasser {MAX_WINDOW} ; affiner la recherche")
    readable = None if (principal.user.is_admin and not principal.is_token) else readable_folder_ids(db, principal)
    s = get_settings()
    defs = {f.key: f for f in field_definitions(db) if f.active}
    filters = []
    for raw in field or []:
        key, sep, value = raw.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or key not in defs or not value:
            raise HTTPException(422, [{"loc": ["query", "field"], "type": "value_error",
                                       "msg": f"« {raw[:60]} » : attendu « clé=valeur » avec une clé du schéma ({', '.join(sorted(defs))})"}])
        f = defs[key]
        try:
            normalized = clean_value(FieldDef(f.key, f.label, "text" if f.type == "textarea" else f.type, f.choices), value)
        except ValueError as exc:
            raise HTTPException(422, [{"loc": ["query", "field"], "type": "value_error", "msg": f"{key} : {exc}"}]) from None
        filters.append((key, f.type, normalized[0] if isinstance(normalized, list) else field_text(normalized)))
    try:
        criteria = parse_where(where, defs)
    except ValueError as exc:
        raise HTTPException(422, [{"loc": ["query", "where"], "type": "value_error", "msg": str(exc)}]) from None
    params = SearchParams(q=q, title=title, filename=filename, type=type, status=status, folder_id=folder_id,
                          tag=tag, programme=programme, author=author, location=location, shot_from=shot_from,
                          shot_to=shot_to, fields=tuple(filters), where=criteria,
                          text_keys=tuple(k for k, f in defs.items() if f.type in ("text", "textarea", "choice", "tags")),
                          sort=sort, limit=limit, offset=offset)
    result = search(db, index, params, readable, s.es_search_timeout_ms, s.search_es_retry_after_seconds)
    response.headers["X-Search-Backend"] = result.backend
    if result.degraded:
        response.headers["X-Search-Degraded"] = "true"
    ids = [a.id for a in result.items]
    with_thumbnail = set(db.scalars(select(Derivative.asset_id).where(
        Derivative.asset_id.in_(ids), Derivative.kind == DerivativeKind.THUMBNAIL,
        Derivative.status == DerivativeStatus.READY))) if ids else set()  # une requête pour toute la page
    items = [SearchItemOut.model_validate(a).model_copy(update={"thumbnail_ready": a.id in with_thumbnail})
             for a in result.items]
    return SearchOut(items=items, total=result.total,
                     limit=limit, offset=offset, backend=result.backend, degraded=result.degraded)


@router.get("/assets/{asset_id}", response_model=AssetDetailOut)
def get_asset(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
              principal: Annotated[Principal, Depends(require_scope("read"))]) -> Asset:
    """Détail d'un asset et de ses dérivés. `live_proxy` : proxy provisoire de l'ingest en direct (HLS),
    proposé tant que le proxy définitif n'est pas prêt."""
    asset = _asset_for(db, principal, asset_id, Right.READ)
    proxy = next((d for d in asset.derivatives if d.kind is DerivativeKind.PROXY), None)
    if proxy is None or proxy.status is not DerivativeStatus.READY:
        r = db.scalar(select(IngestRecording).where(IngestRecording.asset_id == asset.id,
                                                    IngestRecording.live_status.in_(live.PLAYABLE)))
        if r is not None and r.live_segments:
            asset.live_proxy = {"recording_id": r.id, "status": r.live_status, "segments": len(r.live_segments),
                                "duration_seconds": round(sum(r.live_segments), 3),
                                "playlist": f"/ingest/recordings/{r.id}/live/index.m3u8"}
    return asset


@router.post("/assets/{asset_id}/retry", response_model=RetryOut, status_code=status.HTTP_202_ACCEPTED)
def retry_asset(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                queue: Annotated[TaskQueue, Depends(get_queue)],
                principal: Annotated[Principal, Depends(require_scope("edit"))]) -> RetryOut:
    """Relance ce qui a échoué : l'indexation si l'asset est `failed`, sinon les dérivés `failed`.
    Les traitements en cours ne sont pas relancés (le rattrapage s'en charge s'ils sont bloqués)."""
    check_capability(db, principal, "jobs.retry")
    asset = _asset_for(db, principal, asset_id, Right.EDIT)
    tasks: list[tuple[str, str]] = []
    if asset.status is AssetStatus.FAILED or any(d.status is DerivativeStatus.FAILED and d.kind is not DerivativeKind.WAVEFORM
                                                 for d in asset.derivatives):
        not_archived(asset)
    if asset.status is AssetStatus.FAILED:
        asset.status, asset.error = AssetStatus.PENDING, None
        tasks.append((INDEX_QUEUE, "index"))
    elif asset.status is AssetStatus.INDEXED:
        for d in asset.derivatives:
            if d.status is DerivativeStatus.FAILED:
                d.status, d.error, d.removed_at = DerivativeStatus.PENDING, None, None
                tasks.append((DERIVE_QUEUE, d.kind.value))
    if not tasks:
        raise HTTPException(status.HTTP_409_CONFLICT, "rien à relancer (aucun échec, ou traitement en cours)")
    db.commit()  # état `pending` d'abord : si la file est indisponible, le rattrapage relancera
    try:
        for name, task_type in tasks:
            queue.enqueue(name, task_type, str(asset.id))
    except Exception as exc:
        log.exception("relance du traitement refusée : file Redis indisponible (réponse 503 à l'utilisateur)", extra={"event": "retry_queue_unavailable", "action": "si le message se répète : vérifier le service Redis", "asset_id": str(asset.id)})
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "file de tâches indisponible ; la relance sera reprise automatiquement") from exc
    queued = [t for _, t in tasks]
    audit_event(db, "asset_retried", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                queued=queued, token_id=str(principal.token.id) if principal.token else None)
    return RetryOut(queued=queued)


class MoveIn(BaseModel):
    folder_id: uuid.UUID


@router.post("/assets/{asset_id}/move", response_model=AssetOut)
def move_asset(asset_id: uuid.UUID, body: MoveIn, db: Annotated[Session, Depends(get_db)],
               principal: Annotated[Principal, Depends(require_scope("edit"))]) -> Asset:
    """Classe l'asset dans un autre dossier (glisser-déposer de l'interface). Droit `edit` exigé sur le
    dossier d'origine et, sur le dossier cible, `edit` ou le droit « Classer en lecture seule » (`assets.classify`,
    lecture de la cible suffisante) ; cible invisible : 404, droit absent : 403 audité.
    L'index de recherche suit (nouvelle version de l'asset, synchronisation asynchrone)."""
    asset = _asset_for(db, principal, asset_id, Right.EDIT)
    target = db.get(Folder, body.folder_id)
    rights = effective_rights(db, principal, target) if target else frozenset()
    if Right.READ not in rights:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "dossier cible introuvable")
    if Right.EDIT not in rights and not has_capability(db, principal, "assets.classify"):
        raise _deny(db, principal, "folder", target.id, Right.EDIT)
    if asset.folder_id == target.id:
        return asset  # déjà dans ce dossier : rien à faire
    source = asset.folder_id
    asset.folder_id = target.id
    db.commit()
    audit_event(db, "asset_moved", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                from_folder=str(source) if source else None, to_folder=str(target.id),
                token_id=str(principal.token.id) if principal.token else None)
    return asset


class PivotRequestOut(BaseModel):
    queued: bool
    profile: str


@router.post("/assets/{asset_id}/pivot", response_model=PivotRequestOut, status_code=status.HTTP_202_ACCEPTED)
def request_asset_pivot(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                        queue: Annotated[TaskQueue, Depends(get_queue)],
                        principal: Annotated[Principal, Depends(require_scope("edit"))]) -> PivotRequestOut:
    """Génère (ou régénère, par exemple après un changement de format) le pivot d'une vidéo. Droit `edit`.
    409 : aucun format pivot configuré, média non vidéo ou non indexé, pivot déjà en cours."""
    check_capability(db, principal, "jobs.retry")
    asset = _asset_for(db, principal, asset_id, Right.EDIT)
    prof = pivot_profile(get_pivot_settings(db)["profile"])
    if prof is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "aucun format pivot n'est configuré (Paramètres)")
    if asset.status is not AssetStatus.INDEXED or (asset.media_metadata or {}).get("detected_kind") != "video":
        raise HTTPException(status.HTTP_409_CONFLICT, "le format pivot concerne les vidéos indexées")
    try:
        queued = request_pivot(db, queue, asset.id, prof)
    except Exception as exc:
        log.exception("demande de format pivot refusée : file Redis indisponible (réponse 503 à l'utilisateur)", extra={"event": "pivot_queue_unavailable", "action": "si le message se répète : vérifier le service Redis", "asset_id": str(asset.id)})
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "file de tâches indisponible ; réessayer") from exc
    if not queued:
        raise HTTPException(status.HTTP_409_CONFLICT, "pivot déjà en cours de génération")
    audit_event(db, "asset_pivot_requested", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                profile=prof.id, token_id=str(principal.token.id) if principal.token else None)
    return PivotRequestOut(queued=True, profile=prof.id)


MAX_METADATA_ITEMS, MAX_KEY_LEN, MAX_VALUE_LEN = 50, 64, 2000


def _no_control_chars(text: str, allow_newlines: bool) -> bool:
    allowed = {"\n", "\t"} if allow_newlines else set()
    return not any((ord(c) < 32 or ord(c) == 127) and c not in allowed for c in text)


class MetadataItemIn(BaseModel):
    key: str
    value: str

    @field_validator("key")
    @classmethod
    def _key(cls, v: str) -> str:
        if not _no_control_chars(v, allow_newlines=False):
            raise ValueError("la clé contient des caractères de contrôle (retour à la ligne, tabulation…)")
        v = " ".join(v.split())  # espaces de début/fin retirés, espaces multiples réduits
        if not v:
            raise ValueError("la clé est obligatoire")
        if len(v) > MAX_KEY_LEN:
            raise ValueError(f"la clé dépasse {MAX_KEY_LEN} caractères")
        return v

    @field_validator("value")
    @classmethod
    def _value(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("la valeur est obligatoire")
        if len(v) > MAX_VALUE_LEN:
            raise ValueError(f"la valeur dépasse {MAX_VALUE_LEN} caractères")
        if not _no_control_chars(v, allow_newlines=True):
            raise ValueError("la valeur contient des caractères de contrôle")
        return v


class MetadataIn(BaseModel):
    items: list[MetadataItemIn] = Field(max_length=MAX_METADATA_ITEMS)

    @field_validator("items")
    @classmethod
    def _unique_keys(cls, items: list[MetadataItemIn]) -> list[MetadataItemIn]:
        seen: set[str] = set()
        for item in items:
            folded = item.key.casefold()
            if folded in seen:
                raise ValueError(f"clé en double : « {item.key} » (la casse n'est pas distinguée)")
            seen.add(folded)
        return items


@router.put("/assets/{asset_id}/metadata", response_model=AssetDetailOut)
def set_asset_metadata(asset_id: uuid.UUID, body: MetadataIn, db: Annotated[Session, Depends(get_db)],
                       principal: Annotated[Principal, Depends(require_scope("edit"))]) -> Asset:
    """Remplace l'ensemble des métadonnées personnalisées de l'asset (liste ordonnée de paires clé/valeur).
    Lecture : droit `read` (GET /assets/{id}) ; écriture : droit `edit` sur le dossier de l'asset.
    Asset non lisible : 404 ; lecture seule : 403 audité. Liste vide : toutes les métadonnées sont retirées.
    Clés uniques sans distinction de casse ; au plus 50 paires ; dernier enregistrement gagnant."""
    asset = _asset_for(db, principal, asset_id, Right.EDIT)
    items = [item.model_dump() for item in body.items]
    if (asset.custom_metadata or []) == items:
        return asset  # inchangé : ni nouvelle version, ni audit
    asset.custom_metadata = items or None
    db.commit()
    db.refresh(asset)
    # Les valeurs ne sont pas journalisées (elles peuvent être sensibles) : seulement leur nombre.
    audit_event(db, "asset_metadata_updated", user_id=str(principal.user.id), target_type="asset",
                target_id=str(asset.id), items=len(items),
                token_id=str(principal.token.id) if principal.token else None)
    return asset


def _delete_asset(db: Session, storage: S3Storage, principal: Principal, asset_id: uuid.UUID) -> None:
    """Suppression d'un asset (contrôle des droits, base, fichiers, audit) : commune à DELETE /assets/{id} et à la
    suppression groupée. Lève HTTPException (404 introuvable ou sans droit de lecture, 403 sans droit de suppression)."""
    asset = _asset_for(db, principal, asset_id, Right.DELETE)
    from mam import subclips
    if asset.subclip_id:                                   # subclip : l'original appartient au parent
        folder_id, keys, beside = asset.folder_id, subclips.delete_child(db, asset), 0
        db.commit()
        return _drop_files(db, storage, principal, asset_id, folder_id, keys, beside)
    children = subclips.delete_children(db, asset)
    # Un pivot qui réutilise l'original n'a pas de fichier propre.
    keys = [asset.storage_key] + [d.storage_key for d in asset.derivatives if not d.uses_original] \
        + [v.storage_key for v in asset.versions] \
        + [a.storage_key for a in asset.attachments] + children  # versions précédentes, pièces jointes, subclips
    folder_id = asset.folder_id
    for r in db.scalars(select(IngestRecording).where(IngestRecording.asset_id == asset.id)):
        live.drop_live(storage, r, status="replaced")     # segments du proxy en direct (au mieux)
    beside = release_files(db, asset, network=True)       # fichiers des workflows, fichiers à côté de l'original
    db.delete(asset)
    db.flush()
    from mam.storage_refs import removable
    keys = removable(db, keys)                             # fichier partagé avec une copie virtuelle : conservé
    db.commit()
    _drop_files(db, storage, principal, asset_id, folder_id, keys, beside)


def _drop_files(db: Session, storage: S3Storage, principal: Principal, asset_id: uuid.UUID, folder_id, keys: list[str], beside: int) -> None:
    """Après validation en base : fichiers retirés du stockage objet (au mieux) et suppression journalisée."""
    orphans = []
    for key in keys:
        try:
            storage.delete(key)
        except StorageError:
            orphans.append(key)
    if orphans:
        log.error("média supprimé de Theia mais fichiers restés dans le stockage objet (orphelins)", extra={"event": "storage_orphans", "action": "supprimer les objets listés dans « orphans » du stockage objet (MinIO) si l'espace est nécessaire", "asset_id": str(asset_id), "orphans": orphans})
    audit_event(db, "asset_deleted", user_id=str(principal.user.id), target_type="asset", target_id=str(asset_id),
                folder_id=str(folder_id) if folder_id else None, storage_orphans=len(orphans) or None,
                companion_files=beside or None, token_id=str(principal.token.id) if principal.token else None)


class AssetFileOut(BaseModel):
    id: str
    parent: str | None = Field(description="élément dont ce fichier est tiré ; null : l'original")
    kind: str = Field(description="original | proxy | waveform | thumbnail | pivot | companion (à côté de l'original) | work "
                                  "(produit par un workflow) | attachment | version")
    name: str
    storage: str | None = Field(description="stockage SMB/NFS ou archive ; null : stockage de Theia (MinIO)")
    path: str | None = Field(description="chemin sur ce stockage ; null : fichier pas encore produit")
    size_bytes: int | None
    status: str = Field(description="ready | pending | processing | failed | missing | archived | original (l'original sert de pivot)")
    source: str | None = Field(description="brique et workflow qui ont produit le fichier")
    attachment_id: uuid.UUID | None
    created_at: datetime | None


@router.get("/assets/{asset_id}/files", response_model=list[AssetFileOut])
def asset_files(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                principal: Annotated[Principal, Depends(require_scope("read"))]) -> list[AssetFileOut]:
    """Tous les fichiers du média : l'original, puis ce que Theia en a tiré (proxy, forme d'onde, vignette, format pivot,
    sous-titres, rapports, versions…), avec l'emplacement de chacun. Droit `read`."""
    asset = _asset_for(db, principal, asset_id, Right.READ)
    return [AssetFileOut(**f) for f in files_of(db, asset, get_settings().s3_bucket)]


@router.delete("/assets/{asset_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_asset(asset_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                 storage: Annotated[S3Storage, Depends(get_storage)],
                 principal: Annotated[Principal, Depends(require_scope("delete"))]) -> Response:
    """Supprime l'asset, ses dérivés (base) puis ses fichiers (stockage, au mieux).
    Base d'abord : un échec de suppression S3 laisse au pire un fichier orphelin, jamais un asset sans fichier."""
    check_capability(db, principal, "assets.delete")
    _delete_asset(db, storage, principal, asset_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/assets/delete", response_model=BulkResultOut)
def delete_assets(body: BulkIdsIn, db: Annotated[Session, Depends(get_db)],
                  storage: Annotated[S3Storage, Depends(get_storage)],
                  principal: Annotated[Principal, Depends(require_scope("delete"))]) -> BulkResultOut:
    """Suppression groupée : chaque média est traité comme par `DELETE /assets/{id}` (mêmes droits, même audit),
    indépendamment des autres. Réponse 200 avec les réussites et, pour chaque échec, le code et la raison
    (404 introuvable ou non visible, 403 sans droit de suppression) : une réussite partielle n'est jamais présentée
    comme totale."""
    check_capability(db, principal, "assets.delete")
    return run_bulk(db, body.ids, lambda item: _delete_asset(db, storage, principal, item))
