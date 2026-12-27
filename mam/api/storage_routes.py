"""Stockages réseau SMB/NFS : déclaration, état du montage, parcours, indexation en place.

- Droits (mam.capabilities, session requise) : « Stockage : voir » (page, parcours, scans), « lancer un scan »,
  « gérer » (création, modification, test, suppression) ; administrateurs : tout. Le montage lui-même est fait par le service `storage-mounter`.
- Mot de passe SMB : transmis une seule fois au service de montage, jamais enregistré en base, jamais
  renvoyé (`credentials_set: true`), jamais journalisé.
- Consultation de l'état : stockages dont le dossier de destination est lisible.
- Suppression : stockage déconnecté seulement, mot « Supprimer » saisi (vérifié ici), aucune source d'ingest liée.
  Ses médias indexés sont retirés de Theia (jamais un média sans fichier) ; aucun fichier n'est supprimé sur le partage.
"""
import logging
import os
import stat as stat_mod
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam.api.deps import audit_event, get_db, has_capability, require_capability, require_scope
from mam.api.ingest_routes import field_error, _clean_name
from mam.asset_files import release_files
from mam.auth import Principal
from mam.config import get_settings
from mam.storage import S3Storage, StorageError, get_storage
from mam.models import PLAYOUT_TAG, Asset, Folder, IngestSource, SendJob, Storage, StoragePendingFile, StorageScan
from mam.permissions import Right, folder_rights_map
from mam.queue import TaskQueue, get_queue
from mam.storages import MOUNTER_HEARTBEAT_KEY
from mam.storages.nodes import is_fresh as node_is_fresh
from mam.storages.nodes import media_problem, states_by_storage
from mam.storages.client import MounterClient, MounterUnavailable, get_mounter_client
from mam.storages.files import is_mounted, mount_dir
from mam.storages.spec import SpecError, validate

router = APIRouter(prefix="/storages", tags=["storages"])
log = logging.getLogger(__name__)
HEARTBEAT_STALE_SECONDS = 60
BROWSE_LIMIT = 500


def require_mount() -> bool:
    """Dépendance (remplacée dans les tests) : exiger un vrai point de montage."""
    return True


# --- Schémas ---------------------------------------------------------------------------------------

class StorageIn(BaseModel):
    name: str = Field(max_length=200)
    protocol: str = Field(max_length=8)
    host: str = Field(max_length=253)
    share: str = Field(max_length=255)
    options: dict = Field(default_factory=dict, description="SMB : version, username, domain ; NFS : version")
    password: str | None = Field(None, max_length=256, description="mot de passe SMB (jamais renvoyé)")
    read_only: bool = True
    enabled: bool = True
    folder_id: uuid.UUID
    scan_interval_minutes: int = Field(60, ge=0, le=10080)
    watch_enabled: bool = Field(False, description="surveillance (watch folder) : nouveaux et modifiés indexés automatiquement")
    watch_interval_seconds: int = Field(120, ge=60, le=86400, description="intervalle entre deux scans de surveillance")
    archived: bool = Field(False, description="archive existante : les médias trouvés arrivent archivés, l'original reste en place (migration)")
    tags: list[str] = Field(default_factory=list, description="étiquettes ; « ply » : stockage de playout (destination "
                            "« Send to », jamais indexé ni surveillé, doit être en écriture)")


class StoragePatch(BaseModel):
    name: str | None = Field(None, max_length=200)
    host: str | None = Field(None, max_length=253)
    share: str | None = Field(None, max_length=255)
    options: dict | None = None
    password: str | None = Field(None, max_length=256)
    read_only: bool | None = None
    enabled: bool | None = None
    folder_id: uuid.UUID | None = None
    scan_interval_minutes: int | None = Field(None, ge=0, le=10080)
    scan_paused: bool | None = Field(None, description="true : indexation en pause (scan en cours arrêté, plus de scan automatique)")
    watch_enabled: bool | None = Field(None, description="true : surveillance (scan initial, puis scans rapprochés)")
    watch_interval_seconds: int | None = Field(None, ge=60, le=86400)
    archived: bool | None = Field(None, description="true : les prochains médias trouvés arrivent archivés ; ceux déjà indexés ne changent pas")
    tags: list[str] | None = Field(None, description="remplace les étiquettes ; « ply » : stockage de playout")


class StorageTestIn(BaseModel):
    """Paramètres à tester avant d'enregistrer (rien n'est conservé). `storage_id` : stockage existant dont les
    identifiants déjà enregistrés servent si aucun mot de passe n'est saisi."""
    protocol: str = Field(max_length=8)
    host: str = Field(max_length=253)
    share: str = Field(max_length=255)
    options: dict = Field(default_factory=dict)
    password: str | None = Field(None, max_length=256)
    read_only: bool = True
    storage_id: uuid.UUID | None = None


class StorageTestOut(BaseModel):
    ok: bool
    message: str
    field: str | None = Field(None, description="champ en cause (host, share, options.version, password…)")
    total_bytes: int | None = None
    free_bytes: int | None = None
    entries: int | None = Field(None, description="éléments visibles à la racine du partage")
    writable: bool | None = Field(None, description="écriture vérifiée (stockage en écriture seulement)")


class ScanOut(BaseModel):
    id: uuid.UUID
    status: str
    trigger: str
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    files_seen: int
    added: int
    updated: int
    missing: int
    restored: int
    skipped: int
    pending: int = Field(0, description="fichiers en attente de stabilité (copie ou écriture en cours)")
    errors: list[str] | None
    error: str | None


class WatchStatus(BaseModel):
    state: str = Field(description="off | active | scanning | paused | interrupted")
    label: str
    message: str | None = None
    since: datetime | None = None
    interval_seconds: int
    next_scan_at: datetime | None = None
    pending_files: int = Field(0, description="fichiers vus, en attente de stabilité avant indexation")
    unreadable: list[str] = Field(default_factory=list, description="fichiers en attente que le partage refuse de lire (5 au plus)")


class NodeStateOut(BaseModel):
    """État du stockage vu par le service de montage d'un nœud (Swarm à plusieurs nœuds)."""
    node: str
    role: str = Field(description="services du nœud : app (API, indexer), media (FFmpeg, ingest), ou les deux")
    primary: bool = Field(description="service de montage principal (nœud de l'API)")
    state: str = Field(description="unmounted | mounted | error | offline (service de montage du nœud sans nouvelles)")
    state_message: str | None = None
    state_at: datetime | None = None
    access: str | None = None
    free_bytes: int | None = None
    updated_at: datetime | None = None


class StorageOut(BaseModel):
    id: uuid.UUID
    name: str
    protocol: str
    enabled: bool
    read_only: bool
    folder_id: uuid.UUID
    state: str = Field(description="unmounted | mounted | error | offline (service de montage injoignable)")
    state_message: str | None
    state_at: datetime | None
    total_bytes: int | None
    free_bytes: int | None
    last_scan_at: datetime | None
    scan_interval_minutes: int
    scan_paused: bool = False
    watch_enabled: bool = False
    watch_interval_seconds: int = 120
    watch: WatchStatus | None = None
    tags: list[str] = Field(default_factory=list)
    archived: bool = Field(False, description="les médias trouvés arrivent archivés")
    playout: bool = Field(False, description="étiquette ply : destination « Send to », ni indexé ni surveillé")
    access: str | None = Field(None, description="droits constatés par le service de montage : rw | ro | wo | none ; "
                                                 "null : non confirmés")
    access_checked_at: datetime | None = None
    ingest_target: bool = Field(False, description="utilisable comme destination d'un ingest (pas ply, lecture et "
                                                   "écriture confirmées, sur chaque nœud de l'ingest)")
    ingest_problem: str | None = Field(None, description="Swarm à plusieurs nœuds : pourquoi un nœud media empêche l'ingest")
    nodes: list[NodeStateOut] = Field(default_factory=list, description="état par nœud (Swarm à plusieurs nœuds) ; "
                                                                        "vide à un seul nœud")
    assets: int = Field(description="médias indexés depuis ce stockage")
    missing: int = Field(description="médias dont le fichier est absent au dernier scan")
    archives: int = Field(0, description="parmi ces médias, ceux dont l'original archivé est ici : supprimer le stockage les retire de Theia")
    last_scan: ScanOut | None = None
    # Administrateurs seulement
    host: str | None = None
    share: str | None = None
    options: dict | None = None
    credentials_set: bool | None = None
    can_manage: bool = False
    can_scan: bool = Field(False, description="droit « Stockage : lancer un scan » (ou gérer)")


class StorageListOut(BaseModel):
    items: list[StorageOut]
    service_online: bool


class BrowseEntry(BaseModel):
    name: str
    path: str
    type: str = Field(description="dir | file")
    size: int | None = None
    modified: float | None = None
    media: bool = False
    asset_id: uuid.UUID | None = None
    missing: bool = False


class BrowseOut(BaseModel):
    path: str
    parent: str | None
    entries: list[BrowseEntry]
    truncated: bool


# --- Outils ----------------------------------------------------------------------------------------

def service_online(queue: TaskQueue) -> bool:
    try:
        beat = queue.r.get(MOUNTER_HEARTBEAT_KEY)
    except Exception:
        return False
    return bool(beat) and time.time() - float(beat) < HEARTBEAT_STALE_SECONDS


def _scan_out(scan: StorageScan | None) -> ScanOut | None:
    return ScanOut.model_validate(scan, from_attributes=True) if scan else None


def _aware(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def _watch(db: Session, s: Storage, state: str, last: StorageScan | None) -> WatchStatus:
    """État de la surveillance tel qu'affiché dans le menu Stockage."""
    interval = max(60, s.watch_interval_seconds or 120)
    pending = db.scalar(select(func.count()).where(StoragePendingFile.storage_id == s.id)) or 0
    unreadable = list(db.scalars(select(StoragePendingFile.path).where(StoragePendingFile.storage_id == s.id,
                                                                       StoragePendingFile.note.is_not(None)).limit(5)))
    base = dict(since=s.watch_since, interval_seconds=interval, pending_files=pending, unreadable=unreadable)
    if not s.watch_enabled:
        return WatchStatus(state="off", label="Surveillance désactivée", **base)
    if s.scan_paused:
        return WatchStatus(state="paused", label="Surveillance en pause",
                           message="Indexation en pause : aucun scan tant qu'elle n'est pas reprise.", **base)
    if state != "mounted":
        return WatchStatus(state="interrupted", label="Surveillance interrompue",
                           message="Stockage non monté : la surveillance reprendra et réconciliera les changements manqués "
                                   "dès la reconnexion. Aucun média n'est marqué absent entre-temps.", **base)
    if last is not None and last.status in ("pending", "running"):
        initial = last.trigger == "watch_start"
        return WatchStatus(state="scanning", label="Scan initial en cours" if initial else
                           ("Réconciliation après reconnexion" if last.trigger == "reconnect" else "Scan en cours"), **base)
    last_at = _aware(s.last_scan_at)
    return WatchStatus(state="active", label="Surveillance active",
                       next_scan_at=last_at + timedelta(seconds=interval) if last_at else None, **base)


def _nodes(rows) -> list[NodeStateOut]:
    """États par nœud, affichés seulement s'il y a plus d'un nœud (sinon l'état global suffit)."""
    if not any(not r.primary for r in rows):
        return []
    out = []
    for r in rows:
        fresh = node_is_fresh(r)
        out.append(NodeStateOut(node=r.node, role=r.role, primary=r.primary, state=r.state if fresh else "offline",
                                state_message=r.state_message if fresh else "service de montage de ce nœud sans nouvelles : "
                                "état inconnu (service arrêté, nœud éteint ou injoignable)",
                                state_at=r.state_at, access=r.access if fresh else None, free_bytes=r.free_bytes,
                                updated_at=r.updated_at))
    return out


def _out(db: Session, s: Storage, admin: bool, online: bool, can_scan: bool = False, rows=None) -> StorageOut:
    counts = db.execute(select(func.count(), func.count(Asset.missing_since), func.count(Asset.archive["kind"].as_string())).where(Asset.storage_id == s.id)).one()
    last = db.scalar(select(StorageScan).where(StorageScan.storage_id == s.id).order_by(StorageScan.created_at.desc()).limit(1))
    if rows is None:
        rows = states_by_storage(db, [s.id]).get(s.id, [])
    problem = media_problem(rows) if s.enabled else None
    state, message = s.state, s.state_message
    if s.enabled and not online:
        state, message = "offline", "Le service de montage ne répond pas : état du stockage inconnu."
    elif not s.enabled:
        state, message = "unmounted", None
    out = StorageOut(id=s.id, name=s.name, protocol=s.protocol, enabled=s.enabled, read_only=s.read_only,
                     folder_id=s.folder_id, state=state, state_message=message, state_at=s.state_at,
                     total_bytes=s.total_bytes, free_bytes=s.free_bytes, last_scan_at=s.last_scan_at,
                     scan_interval_minutes=s.scan_interval_minutes, scan_paused=bool(s.scan_paused),
                     watch_enabled=bool(s.watch_enabled), watch_interval_seconds=s.watch_interval_seconds or 120,
                     watch=_watch(db, s, state, last), tags=list(s.tags or []), archived=bool(s.archived), playout=s.is_playout,
                     access=s.access, access_checked_at=s.access_checked_at, ingest_target=s.ingest_target and s.enabled and problem is None,
                     ingest_problem=problem, nodes=_nodes(rows) if s.enabled else [],
                     assets=counts[0], missing=counts[1], archives=counts[2],
                     last_scan=_scan_out(last), can_manage=admin, can_scan=admin or can_scan)
    if admin:
        out.host, out.share, out.options, out.credentials_set = s.host, s.share, dict(s.options or {}), s.credentials_set
    return out


def _spec(protocol, host, share, options, read_only):
    try:
        return validate(protocol, host, share, options, read_only)
    except SpecError as exc:
        loc = ["options", exc.field] if exc.field in ("version", "username", "domain") else [exc.field]
        raise field_error(loc, str(exc)) from None


def _folder(db: Session, folder_id: uuid.UUID) -> Folder:
    folder = db.get(Folder, folder_id)
    if folder is None:
        raise field_error(["folder_id"], "dossier introuvable")
    return folder


TAG_RE = __import__("re").compile(r"[a-z0-9][a-z0-9_-]{0,19}")


def _tags(value: list[str]) -> list[str]:
    tags: list[str] = []
    for raw in value:
        tag = (raw or "").strip().lower()
        if not TAG_RE.fullmatch(tag):
            raise field_error(["tags"], f"étiquette invalide : « {raw} » (lettres minuscules, chiffres, - et _ ; 20 caractères au plus)")
        if tag not in tags:
            tags.append(tag)
    if len(tags) > 10:
        raise field_error(["tags"], "10 étiquettes au plus")
    return tags


def _playout_rules(read_only: bool, watch_enabled: bool) -> None:
    """Un stockage de playout reçoit les envois « Send to » : en écriture, jamais surveillé (ni indexé)."""
    if read_only:
        raise field_error(["read_only"], "un stockage de playout (ply) doit être en écriture pour recevoir les envois")
    if watch_enabled:
        raise field_error(["watch_enabled"], "un stockage de playout (ply) n'est jamais surveillé ni indexé")


def _stop_indexing(db: Session, s: Storage) -> None:
    """Passage en playout : surveillance coupée, scans en attente annulés, fichiers en attente oubliés."""
    s.watch_enabled, s.watch_since, s.scan_interval_minutes = False, None, 0
    for scan in db.scalars(select(StorageScan).where(StorageScan.storage_id == s.id, StorageScan.status == "pending")):
        scan.status, scan.error = "cancelled", "stockage de playout (ply) : jamais indexé"
    for p in db.scalars(select(StoragePendingFile).where(StoragePendingFile.storage_id == s.id)):
        db.delete(p)


def _get(db: Session, storage_id: uuid.UUID) -> Storage:
    s = db.get(Storage, storage_id)
    if s is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "stockage introuvable")
    return s


HOST_CHANGED = "serveur modifié : ressaisissez le mot de passe (jamais envoyé à un autre serveur sans vous)"


def _check_password(password: str | None) -> None:
    if password is not None and any(c in password for c in "\r\n\x00"):
        raise field_error(["password"], "le mot de passe contient un caractère non autorisé (retour à la ligne)")


# --- Routes -----------------------------------------------------------------------------------------

@router.get("", response_model=StorageListOut)
def list_storages(db: Annotated[Session, Depends(get_db)], queue: Annotated[TaskQueue, Depends(get_queue)],
                  principal: Annotated[Principal, Depends(require_scope("read"))]) -> StorageListOut:
    """Stockages SMB/NFS : état de connexion, espace, indexation et surveillance. Tous les stockages avec le droit
    « Stockage : voir » (sinon ceux des dossiers lisibles, pour les listes de choix) ; paramètres de connexion avec
    « Stockage : gérer »."""
    manage = has_capability(db, principal, "storages.manage")
    view = manage or has_capability(db, principal, "storages.view")
    scan = has_capability(db, principal, "storages.scan")
    rights = None if view else folder_rights_map(db, principal)
    online = service_online(queue)
    by_node = states_by_storage(db)
    items = [_out(db, s, manage, online, scan, by_node.get(s.id, [])) for s in db.scalars(select(Storage).order_by(Storage.name))
             if view or Right.READ in rights.get(s.folder_id, frozenset())]
    return StorageListOut(items=items, service_online=online)


@router.post("", response_model=StorageOut, status_code=status.HTTP_201_CREATED)
def create_storage(body: StorageIn, db: Annotated[Session, Depends(get_db)], queue: Annotated[TaskQueue, Depends(get_queue)],
                   mounter: Annotated[MounterClient, Depends(get_mounter_client)],
                   principal: Annotated[Principal, Depends(require_capability("storages.manage"))]) -> StorageOut:
    """Ajoute un stockage SMB/NFS. Le mot de passe SMB est transmis au service de montage, jamais enregistré en base
    ni renvoyé."""
    name = _clean_name(body.name)
    spec = _spec(body.protocol, body.host, body.share, body.options, body.read_only)
    folder = _folder(db, body.folder_id)
    _check_password(body.password)
    username = spec.options.get("username")
    if spec.protocol == "smb" and username and not body.password:
        raise field_error(["password"], "mot de passe obligatoire avec un identifiant SMB")
    if spec.protocol == "nfs" and body.password:
        raise field_error(["password"], "NFS n'utilise pas de mot de passe (accès selon l'adresse du serveur Theia)")
    tags = _tags(body.tags)
    playout = PLAYOUT_TAG in tags
    if playout:
        _playout_rules(spec.read_only, body.watch_enabled)
    if db.scalar(select(func.count()).select_from(Storage)) >= get_settings().storage_max_storages:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{get_settings().storage_max_storages} stockages au plus")
    s = Storage(id=uuid.uuid4(), name=name, protocol=spec.protocol, host=spec.host, share=spec.share, options=spec.options,
                read_only=spec.read_only, enabled=body.enabled, folder_id=folder.id,
                scan_interval_minutes=0 if playout else body.scan_interval_minutes, created_by=principal.user.id, tags=tags, archived=body.archived and not playout,
                watch_enabled=body.watch_enabled, watch_interval_seconds=body.watch_interval_seconds,
                watch_since=datetime.now(timezone.utc) if body.watch_enabled else None,
                credentials_set=bool(username))
    if username:                                   # identifiants d'abord : rien en base si le service est absent
        try:
            mounter.put_credentials(s.id, username, body.password, spec.options.get("domain"))
        except MounterUnavailable as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                                f"{exc} : identifiants non transmis, stockage non créé") from None
    db.add(s)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if username:
            _forget(mounter, s.id)
        raise field_error(["name"], "un stockage porte déjà ce nom", 409) from None
    audit_event(db, "storage_created", user_id=str(principal.user.id), target_type="storage", target_id=str(s.id),
                protocol=s.protocol, read_only=s.read_only, folder_id=str(folder.id), tags=tags)
    return _out(db, s, True, service_online(queue))


def _forget(mounter: MounterClient, storage_id) -> None:
    try:
        mounter.delete_credentials(storage_id)
    except MounterUnavailable:
        pass                                        # le service efface aussi les identifiants orphelins


@router.patch("/{storage_id}", response_model=StorageOut)
def update_storage(storage_id: uuid.UUID, body: StoragePatch, db: Annotated[Session, Depends(get_db)],
                   queue: Annotated[TaskQueue, Depends(get_queue)],
                   mounter: Annotated[MounterClient, Depends(get_mounter_client)],
                   principal: Annotated[Principal, Depends(require_capability("storages.manage"))]) -> StorageOut:
    """Modifie un stockage : connexion, dossier cible, indexation (pause), surveillance (watch folder)."""
    s = _get(db, storage_id)
    changed: list[str] = []
    tags = _tags(body.tags) if body.tags is not None else list(s.tags or [])
    playout = PLAYOUT_TAG in tags
    if playout:
        _playout_rules(body.read_only if body.read_only is not None else s.read_only, bool(body.watch_enabled))
        if not s.is_playout and db.scalar(select(IngestSource.id).where(IngestSource.storage_id == s.id).limit(1)):
            raise field_error(["tags"], "une source d'ingest écrit sur ce stockage (fichiers indexés automatiquement) : "
                                        "il ne peut pas devenir un stockage de playout", 409)
    if tags != list(s.tags or []):
        s.tags = tags
        changed.append("tags")
        if playout:
            _stop_indexing(db, s)
    if body.name is not None and _clean_name(body.name) != s.name:
        s.name = _clean_name(body.name)
        changed.append("name")
    options = dict(s.options or {}) if body.options is None else body.options
    spec = _spec(s.protocol, body.host if body.host is not None else s.host, body.share if body.share is not None else s.share,
                 options, body.read_only if body.read_only is not None else s.read_only)
    if spec.host != s.host and spec.options.get("username") and s.credentials_set and not body.password:
        raise field_error(["password"], HOST_CHANGED)
    if (spec.host, spec.share, spec.options, spec.read_only) != (s.host, s.share, s.options, s.read_only):
        if spec.read_only and not s.read_only and db.scalar(select(IngestSource.id).where(IngestSource.storage_id == s.id).limit(1)):
            raise field_error(["read_only"], "une source d'ingest écrit sur ce stockage : il doit rester en écriture", 409)
        s.host, s.share, s.options, s.read_only = spec.host, spec.share, spec.options, spec.read_only
        changed.append("connection")
    _check_password(body.password)
    username = spec.options.get("username")
    if s.protocol == "smb":
        if username and body.password:
            try:
                mounter.put_credentials(s.id, username, body.password, spec.options.get("domain"))
            except MounterUnavailable as exc:
                db.rollback()
                raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"{exc} : identifiants non transmis") from None
            s.credentials_set = True
            changed.append("credentials")
        elif username and not s.credentials_set:
            raise field_error(["password"], "mot de passe obligatoire avec un identifiant SMB")
        elif not username and s.credentials_set:
            _forget(mounter, s.id)
            s.credentials_set = False
            changed.append("credentials")
    if body.enabled is not None and body.enabled != s.enabled:
        s.enabled = body.enabled
        changed.append("enabled")
    if body.folder_id is not None and body.folder_id != s.folder_id:
        s.folder_id = _folder(db, body.folder_id).id   # nouveaux médias seulement ; les existants restent classés
        changed.append("folder_id")
    if body.scan_interval_minutes is not None and playout and body.scan_interval_minutes > 0:
        raise field_error(["scan_interval_minutes"], "un stockage de playout (ply) n'est jamais indexé")
    if body.scan_interval_minutes is not None and body.scan_interval_minutes != s.scan_interval_minutes:
        s.scan_interval_minutes = body.scan_interval_minutes
        changed.append("scan_interval")
    archived = (body.archived if body.archived is not None else bool(s.archived)) and not playout
    if archived != bool(s.archived):
        s.archived = archived
        changed.append("archived" if archived else "not_archived")
    if body.scan_paused is not None and body.scan_paused != bool(s.scan_paused):
        s.scan_paused = body.scan_paused
        changed.append("scan_paused" if body.scan_paused else "scan_resumed")
        if body.scan_paused:                       # scan en attente annulé ; un scan en cours s'arrête de lui-même
            for scan in db.scalars(select(StorageScan).where(StorageScan.storage_id == s.id, StorageScan.status == "pending")):
                scan.status, scan.error = "cancelled", "indexation mise en pause avant le démarrage du scan"
    if body.watch_interval_seconds is not None and body.watch_interval_seconds != s.watch_interval_seconds:
        s.watch_interval_seconds = body.watch_interval_seconds
        changed.append("watch_interval")
    if body.watch_enabled is not None and body.watch_enabled != bool(s.watch_enabled):
        s.watch_enabled = body.watch_enabled
        s.watch_since = datetime.now(timezone.utc) if body.watch_enabled else None
        changed.append("watch_enabled" if body.watch_enabled else "watch_disabled")
        if body.watch_enabled and not s.scan_paused and s.enabled and s.state == "mounted" and db.scalar(
                select(StorageScan.id).where(StorageScan.storage_id == s.id,
                                             StorageScan.status.in_(("pending", "running"))).limit(1)) is None:
            # Scan initial : indexe les médias déjà présents (non monté : fait à la reconnexion par le planificateur).
            db.add(StorageScan(storage_id=s.id, status="pending", trigger="watch_start", requested_by=principal.user.id))
    if set(changed) & {"connection", "credentials", "enabled"}:
        s.revision = Storage.revision + 1            # le service de montage remonte le stockage
    if changed:
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise field_error(["name"], "un stockage porte déjà ce nom", 409) from None
        db.refresh(s)
        audit_event(db, "storage_updated", user_id=str(principal.user.id), target_type="storage", target_id=str(s.id),
                    changed=changed)
    return _out(db, s, True, service_online(queue))


CONFIRM_WORD = "Supprimer"


@router.delete("/{storage_id}", status_code=status.HTTP_204_NO_CONTENT,
               responses={409: {"description": "stockage encore connecté, source d'ingest liée ou envoi en cours"},
                          422: {"description": "confirmation absente : `confirm` doit valoir « Supprimer »"}})
def delete_storage(storage_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                   mounter: Annotated[MounterClient, Depends(get_mounter_client)],
                   objects: Annotated[S3Storage, Depends(get_storage)],
                   principal: Annotated[Principal, Depends(require_capability("storages.manage"))],
                   confirm: Annotated[str, Query(description="mot de confirmation, saisi par l'utilisateur : « Supprimer »")] = "") -> Response:
    """Supprime un stockage **déconnecté** et sa configuration. Les médias indexés depuis ce stockage sont retirés de
    Theia (fiches, vignettes, proxys, pivots, métadonnées) ; aucun fichier n'est jamais supprimé sur le partage SMB/NFS.
    Confirmation obligatoire (`confirm=Supprimer`)."""
    s = _get(db, storage_id)
    if confirm.strip() != CONFIRM_WORD:
        raise field_error(["confirm"], f"saisissez « {CONFIRM_WORD} » pour confirmer la suppression")
    if s.enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "déconnectez d'abord le stockage : seul un stockage déconnecté peut être supprimé")
    if db.scalar(select(IngestSource.id).where(IngestSource.storage_id == s.id).limit(1)):
        raise HTTPException(status.HTTP_409_CONFLICT, "une source d'ingest écrit sur ce stockage : changez d'abord sa destination")
    if db.scalar(select(SendJob.id).where(SendJob.storage_id == s.id, SendJob.status == "processing").limit(1)):
        raise HTTPException(status.HTTP_409_CONFLICT, "un envoi « Send to » vers ce stockage est en cours de copie : réessayez à la fin")
    name = s.name
    # Médias indexés en place : retirés de Theia (suppression ORM : l'index de recherche suit). Les originaux restent sur
    # le partage (clés « storages/… » jamais supprimées) ; seuls les fichiers propres à Theia (dérivés) sont effacés.
    from mam.subclips import delete_children
    keys: list[str] = []
    removed = 0
    # Copies virtuelles de ces médias (workflows) : même fichier sur le partage, retirées avec eux.
    for asset in db.scalars(select(Asset).where(or_(Asset.storage_id == s.id,
                                                    Asset.storage_key.startswith(f"storages/{s.id}/", autoescape=True)),
                                                Asset.subclip_id.is_(None))).all():
        keys += delete_children(db, asset)
        keys += [d.storage_key for d in asset.derivatives if not d.uses_original and d.storage_key]
        keys += [v.storage_key for v in asset.versions if v.storage_key]
        keys += [a.storage_key for a in asset.attachments]
        release_files(db, asset, network=False)        # fichiers des workflows ; rien n'est supprimé sur le partage
        db.delete(asset)
        removed += 1
    db.flush()
    db.delete(s)
    db.commit()
    _forget(mounter, storage_id)
    orphans = 0
    for key in keys:
        try:
            objects.delete(key)
        except StorageError:
            orphans += 1
    if orphans:
        log.error("stockage supprimé : fichiers dérivés restés dans le stockage objet (orphelins)",
                  extra={"event": "storage_orphans", "storage_id": str(storage_id), "orphans_count": orphans,
                         "action": "nettoyer le stockage objet (MinIO) si l'espace est nécessaire"})
    audit_event(db, "storage_deleted", user_id=str(principal.user.id), target_type="storage", target_id=str(storage_id),
                storage_name=name, assets_removed=removed, storage_orphans=orphans or None)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{storage_id}/scan", response_model=ScanOut, status_code=status.HTTP_202_ACCEPTED)
def request_scan(storage_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                 principal: Annotated[Principal, Depends(require_capability("storages.scan"))]) -> ScanOut:
    """Indexe les médias déjà présents et réconcilie (ajouts, modifications, suppressions hors de Theia)."""
    s = _get(db, storage_id)
    if s.is_playout:
        raise HTTPException(status.HTTP_409_CONFLICT, "stockage de playout (ply) : jamais indexé par Theia")
    if not s.enabled or s.state != "mounted":
        raise HTTPException(status.HTTP_409_CONFLICT, "stockage non monté : scan impossible pour l'instant")
    busy = db.scalar(select(StorageScan).where(StorageScan.storage_id == s.id,
                                               StorageScan.status.in_(("pending", "running"))).limit(1))
    if busy is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "un scan est déjà en attente ou en cours")
    s.scan_paused = False                          # lancer l'indexation la sort de pause
    scan = StorageScan(storage_id=s.id, status="pending", trigger="manual", requested_by=principal.user.id)
    db.add(scan)
    db.commit()
    audit_event(db, "storage_scan_requested", user_id=str(principal.user.id), target_type="storage", target_id=str(s.id))
    return _scan_out(scan)


@router.post("/test", response_model=StorageTestOut)
def test_storage(body: StorageTestIn, db: Annotated[Session, Depends(get_db)],
                 mounter: Annotated[MounterClient, Depends(get_mounter_client)],
                 principal: Annotated[Principal, Depends(require_capability("storages.manage"))]) -> StorageTestOut:
    """Teste la connexion avec les paramètres saisis, AVANT d'enregistrer : montage temporaire par le service
    de montage, lecture (et écriture si demandée), démontage. Le mot de passe éventuel n'est conservé nulle part."""
    spec = _spec(body.protocol, body.host, body.share, body.options, body.read_only)   # erreurs par champ (422)
    _check_password(body.password)
    if spec.protocol == "nfs" and body.password:
        raise field_error(["password"], "NFS n'utilise pas de mot de passe (accès selon l'adresse du serveur Theia)")
    if body.storage_id is not None:
        saved = _get(db, body.storage_id)
        if spec.host != saved.host and spec.options.get("username") and not body.password:
            raise field_error(["password"], HOST_CHANGED)
    payload = {"protocol": spec.protocol, "host": spec.host, "share": spec.share, "options": spec.options,
               "read_only": spec.read_only, "password": body.password,
               "storage_id": str(body.storage_id) if body.storage_id else None}
    try:
        result = mounter.test(payload)
    except MounterUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"{exc} : test impossible pour l'instant") from None
    field = result.get("field")
    if field in ("version", "username", "domain"):
        field = f"options.{field}"
    return StorageTestOut(ok=bool(result.get("ok")), message=str(result.get("message") or ""), field=field,
                          total_bytes=result.get("total_bytes"), free_bytes=result.get("free_bytes"),
                          entries=result.get("entries"), writable=result.get("writable"))


@router.get("/{storage_id}/scans", response_model=list[ScanOut])
def list_scans(storage_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
               principal: Annotated[Principal, Depends(require_scope("read"))],
               limit: Annotated[int, Query(ge=1, le=50)] = 10) -> list[ScanOut]:
    """Derniers scans d'indexation d'un stockage (fichiers vus, ajoutés, modifiés, absents, en attente, erreurs)."""
    s = _get(db, storage_id)
    if not has_capability(db, principal, "storages.view") and \
            Right.READ not in folder_rights_map(db, principal).get(s.folder_id, frozenset()):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "stockage introuvable")
    return [_scan_out(x) for x in db.scalars(select(StorageScan).where(StorageScan.storage_id == s.id)
                                              .order_by(StorageScan.created_at.desc()).limit(limit))]


@router.get("/{storage_id}/browse", response_model=BrowseOut)
def browse(storage_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
           principal: Annotated[Principal, Depends(require_capability("storages.view"))],
           must_mount: Annotated[bool, Depends(require_mount)],
           path: Annotated[str, Query(max_length=400)] = "") -> BrowseOut:
    """Contenu d'un dossier du stockage (administrateurs) : sous-dossiers, fichiers, médias déjà indexés."""
    s = _get(db, storage_id)
    root = get_settings().storage_mount_root
    if not s.enabled or not is_mounted(root, s.id, must_mount):
        raise HTTPException(status.HTTP_409_CONFLICT, "stockage non monté")
    rel = browse_path_or_404(path)
    base = os.path.realpath(mount_dir(root, s.id))
    target = os.path.realpath(os.path.join(base, rel)) if rel else base
    if os.path.commonpath([base, target]) != base or not os.path.isdir(target):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "dossier introuvable sur le stockage")
    from mam.storages.scanner import Scanner
    extensions = Scanner(None, None).extensions
    entries: list[BrowseEntry] = []
    truncated = False
    try:
        names = sorted(os.listdir(target), key=lambda n: n.lower())
    except OSError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"lecture impossible : {exc.strerror}") from None
    for name in names:
        if name.startswith("."):
            continue
        if len(entries) >= BROWSE_LIMIT:
            truncated = True
            break
        full = os.path.join(target, name)
        try:
            st = os.lstat(full)
        except OSError:
            continue
        child = f"{rel}/{name}" if rel else name
        if stat_mod.S_ISDIR(st.st_mode):
            entries.append(BrowseEntry(name=name, path=child, type="dir"))
        elif stat_mod.S_ISREG(st.st_mode):
            entries.append(BrowseEntry(name=name, path=child, type="file", size=st.st_size, modified=st.st_mtime,
                                       media="." in name and name.rsplit(".", 1)[-1].lower() in extensions))
    files = [e.path for e in entries if e.type == "file"]
    if files:
        found = {a.location_path: a for a in db.scalars(select(Asset).where(Asset.storage_id == s.id,
                                                                             Asset.location_path.in_(files)))}
        for e in entries:
            a = found.get(e.path)
            if a is not None:
                e.asset_id, e.missing = a.id, a.missing_since is not None
    entries.sort(key=lambda e: (e.type != "dir", e.name.lower()))
    parent = None if not rel else (rel.rsplit("/", 1)[0] if "/" in rel else "")
    return BrowseOut(path=rel, parent=parent, entries=entries, truncated=truncated)


def browse_path_or_404(path: str) -> str:
    """Chemin relatif d'un dossier existant (noms réels : accents, virgules… acceptés). Refuse « .. »,
    chemin absolu et octet nul ; la vérification d'inclusion dans le montage est faite ensuite."""
    rel = path.strip().strip("/")
    if "\x00" in rel or any(part in ("", ".", "..") for part in rel.split("/")) and rel:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "dossier introuvable sur le stockage")
    return rel
