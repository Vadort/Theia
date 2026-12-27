"""Ingest : sources de flux (SRT, RTMP, MXL) et enregistrements reçus.

- Configuration des sources (création, modification, suppression) : administrateurs connectés par session.
  Les paramètres propres au protocole sont validés par son connecteur (mam.ingest.connectors) ; la phrase
  secrète n'est jamais renvoyée (`secret_set: true`) ni journalisée.
- Suivi : chaque personne voit les sources et enregistrements des dossiers cibles qu'elle peut lire ;
  l'adresse de connexion est donnée à qui peut déposer dans le dossier cible (droit `upload`).
- L'enregistrement lui-même est fait par le service `ingest` (mam.ingest.recorder), jamais par l'API.
"""
import json
import logging
import time
import uuid
from datetime import datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam import object_quota
from mam.api.deps import audit_event, check_capability, get_db, has_capability, require_capability, require_scope
from mam.auth import Principal
from mam.config import get_settings
from mam.ingest import CAPABILITIES_KEY, HEARTBEAT_KEY, mxl
from mam.ingest.announce import announce_host, announce_note
from mam.ingest.connectors import ConfigError, get_connector, protocols
from mam.models import Asset, Folder, IngestRecording, IngestSource, Storage
from mam.storages.spec import SpecError, validate_subdir
from mam.permissions import ALL_RIGHTS, Right, folder_rights_map, in_folders
from mam.queue import TaskQueue, get_queue

log = logging.getLogger("mam.api.ingest")
router = APIRouter(prefix="/ingest", tags=["ingest"])
HEARTBEAT_STALE_SECONDS = 20
PROTOCOLS = "^[a-z0-9]{1,32}(,[a-z0-9]{1,32}){0,7}$"
_STATUS = "(receiving|finalizing|completed|failed)"
RECORDING_STATUSES = f"^{_STATUS}(,{_STATUS}){{0,3}}$"


def field_error(loc: list[str], message: str, code: int = 422) -> HTTPException:
    """Même forme que les erreurs de validation FastAPI : l'interface rattache le message au champ."""
    return HTTPException(code, [{"loc": ["body", *loc], "msg": message, "type": "value_error"}])


def _clean_name(name: str) -> str:
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise field_error(["name"], "le nom contient des caractères de contrôle")
    name = " ".join(name.split())
    if not name:
        raise field_error(["name"], "nom obligatoire")
    if len(name) > 100:
        raise field_error(["name"], "100 caractères au plus")
    return name


# --- Schémas ---------------------------------------------------------------------------------------

class SourceIn(BaseModel):
    name: str = Field(max_length=200)
    protocol: str = Field(max_length=32)
    folder_id: uuid.UUID
    enabled: bool = True
    max_duration_seconds: int | None = Field(None, description="défaut et maximum : INGEST_MAX_DURATION_SECONDS")
    max_bytes: int | None = Field(None, description="taille maximale d'un enregistrement ; absent ou 0 : aucune limite "
                                  "(sauf plafond INGEST_MAX_BYTES s'il est défini)")
    config: dict[str, Any] = Field(default_factory=dict, description="paramètres du protocole (SRT : port, latency_ms, key_length, passphrase ; RTMP : port, passphrase = clé de flux, tls = RTMPS)")
    storage_id: uuid.UUID | None = Field(None, description="écrire les fichiers reçus sur ce stockage SMB/NFS (en écriture)")
    storage_subdir: str | None = Field(None, max_length=200)


class SourcePatch(BaseModel):
    name: str | None = Field(None, max_length=200)
    folder_id: uuid.UUID | None = None
    enabled: bool | None = None
    max_duration_seconds: int | None = None
    max_bytes: int | None = Field(None, description="0 : retirer la limite de taille")
    config: dict[str, Any] | None = None
    storage_id: uuid.UUID | None = None
    storage_subdir: str | None = Field(None, max_length=200)
    clear_storage: bool = Field(False, description="revenir au stockage objet de Theia")


class SourceTestIn(BaseModel):
    """Configuration à vérifier AVANT d'enregistrer (rien n'est modifié). `source_id` : source existante (son
    port n'est pas compté comme pris, sa phrase secrète actuelle est conservée si aucune n'est saisie)."""
    protocol: str = Field("srt", max_length=32)
    folder_id: uuid.UUID | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    storage_id: uuid.UUID | None = None
    storage_subdir: str | None = Field(None, max_length=200)
    source_id: uuid.UUID | None = None


class TestCheck(BaseModel):
    key: str
    label: str
    status: str = Field(description="ok | warning | error")
    message: str


class SourceTestOut(BaseModel):
    ok: bool = Field(description="aucune vérification en erreur")
    checks: list[TestCheck]
    address: str | None = Field(None, description="adresse à saisir dans l'émetteur (sans la phrase secrète)")
    address_note: str | None = Field(None, description="avertissement si l'adresse risque de ne pas être joignable")


class SourceOut(BaseModel):
    id: uuid.UUID
    name: str
    protocol: str
    protocol_label: str
    enabled: bool
    folder_id: uuid.UUID
    state: str = Field(description="stopped | listening (en attente d'un émetteur) | connected (signal présent, pas "
                                   "d'enregistrement) | receiving (enregistrement en cours) | error | offline (service "
                                   "d'ingest injoignable)")
    state_message: str | None
    state_at: datetime | None
    # Visibles des administrateurs et des personnes pouvant déposer dans le dossier cible
    listen_port: int | None = None
    transport: str | None = None
    config: dict | None = None
    secret_set: bool | None = None
    address: str | None = Field(None, description="adresse à saisir dans l'émetteur (sans la phrase secrète)")
    address_note: str | None = Field(None, description="avertissement si l'adresse risque de ne pas être joignable")
    max_duration_seconds: int | None = None
    max_bytes: int | None = None
    storage_id: uuid.UUID | None = None
    storage_subdir: str | None = None
    current_recording_id: uuid.UUID | None = None
    can_manage: bool = False
    rec_supported: bool = Field(False, description="REC / STOP disponible pour ce protocole (SRT)")
    rec_armed: bool = Field(False, description="REC armé : le flux reçu est enregistré (dès la connexion de l'émetteur)")
    rec_armed_at: datetime | None = None
    can_record: bool = Field(False, description="REC / STOP permis : droit « Ingest : enregistrer » et dépôt sur le dossier")
    scheduled_title: str | None = Field(None, description="créneau planifié en cours (marges comprises) : son titre")
    scheduled_until: datetime | None = Field(None, description="fin du créneau planifié en cours, marge après comprise")


class SourceListOut(BaseModel):
    items: list[SourceOut]
    service_online: bool = Field(description="le service d'enregistrement a donné signe de vie récemment")


class ProtocolOut(BaseModel):
    protocol: str
    label: str
    transport: str
    port_min: int
    port_max: int
    max_duration_seconds: int
    max_bytes: int | None = Field(description="plafond de taille ; null : aucune limite")
    network: bool = Field(True, description="flux reçu sur un port réseau (SRT) ; false : source locale (MXL)")
    available: bool | None = Field(None, description="réception possible dans le service d'ingest ; null : inconnu "
                                                     "(service injoignable)")
    unavailable_reason: str | None = None
    tls: bool | None = Field(None, description="chiffrement RTMPS possible (certificat HTTPS présent) ; null : inconnu ou sans objet")


class MxlFlowOut(BaseModel):
    id: str
    label: str
    kind: str = Field(description="video | audio | data | other")
    media_type: str | None
    active: bool = Field(description="un écrivain tient le flux (même test que mxlIsFlowActive)")
    rate: str | None
    width: int | None = None
    height: int | None = None
    channels: int | None = None
    error: str | None = None


class MxlDomainOut(BaseModel):
    path: str
    readable: bool
    error: str | None
    flows: list[MxlFlowOut]


class MxlFlowsOut(BaseModel):
    configured: bool = Field(description="MXL_DOMAINS renseigné sur ce serveur")
    capture: dict | None = Field(None, description="enregistrement possible dans le service d'ingest : {available, reason}")
    domains: list[MxlDomainOut]


class RecordingOut(BaseModel):
    id: uuid.UUID
    source_id: uuid.UUID | None
    source_name: str
    protocol: str
    folder_id: uuid.UUID | None
    status: str = Field(description="receiving | finalizing | completed | failed")
    started_at: datetime
    ended_at: datetime | None
    bytes_received: int
    duration_seconds: float | None
    end_reason: str | None
    error: str | None
    attempts: int
    asset_id: uuid.UUID | None = Field(description="média créé (null tant qu'il ne l'est pas, ou s'il a été supprimé)")
    can_retry: bool
    live_status: str | None = Field(None, description="proxy en cours de création : pending | live | complete | failed | "
                                                       "skipped | replaced (null : désactivé)")
    live_error: str | None = None
    live_segments: int = Field(0, description="segments HLS publiés (lisibles)")
    live_duration_seconds: float = 0
    title: str | None = Field(None, description="titre de la planification (enregistrement planifié)")
    schedule_id: uuid.UUID | None = None


class RecordingListOut(BaseModel):
    items: list[RecordingOut]
    total: int
    limit: int
    offset: int
    counts: dict[str, int]


# --- Outils ----------------------------------------------------------------------------------------

def service_online(queue: TaskQueue) -> bool:
    try:
        beat = queue.r.get(HEARTBEAT_KEY)
    except Exception:
        return False
    return bool(beat) and time.time() - float(beat) < HEARTBEAT_STALE_SECONDS


def ingest_capabilities(queue: TaskQueue) -> dict:
    """Capacités publiées par le service d'ingest ({protocole: {available, reason}}) ; {} si inconnues."""
    try:
        raw = queue.r.get(CAPABILITIES_KEY)
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


def _rights(db: Session, principal: Principal):
    if principal.user.is_admin and not principal.is_token:
        return lambda folder_id: ALL_RIGHTS
    rights = folder_rights_map(db, principal)
    return lambda folder_id: rights.get(folder_id, frozenset())


def _host(request: Request) -> tuple[str, str | None]:
    """(hôte annoncé aux émetteurs, avertissement éventuel) — recalculé à chaque requête."""
    settings = get_settings()
    host, origin = announce_host(settings.ingest_public_host, settings.ingest_bind, request.url.hostname)
    return host, announce_note(settings.ingest_bind, origin)


def _source_out(db: Session, s: IngestSource, rights: frozenset, admin: bool, online: bool, host: tuple[str, str | None],
                record: bool = False) -> SourceOut:
    connector = get_connector(s.protocol)
    out = SourceOut(id=s.id, name=s.name, protocol=s.protocol, protocol_label=connector.label, enabled=s.enabled,
                    folder_id=s.folder_id, state=s.state if (online or not s.enabled) else "offline",
                    state_message=s.state_message if online or not s.enabled else
                    "Le service d'enregistrement ne répond pas : aucune réception possible pour l'instant.",
                    state_at=s.state_at, can_manage=admin, rec_supported=connector.gated,
                    rec_armed=bool(s.rec_requested) and s.enabled, rec_armed_at=s.rec_requested_at if s.rec_requested else None,
                    can_record=connector.gated and record and Right.UPLOAD in rights)
    if not s.enabled:
        out.state = "stopped"
    if admin or Right.UPLOAD in rights:
        out.listen_port, out.transport, out.config = s.listen_port, connector.transport, dict(s.config or {})
        out.secret_set = bool(s.secret)
        out.address = connector.address_hint(host[0], s.listen_port, s.config or {})
        out.address_note = host[1]
        out.max_duration_seconds, out.max_bytes = s.max_duration_seconds, s.max_bytes
        out.storage_id, out.storage_subdir = s.storage_id, s.storage_subdir
    if connector.gated and s.enabled:
        from mam.api.ingest_schedule_routes import active_schedule
        hit = active_schedule(db, s.id)
        if hit:
            out.scheduled_title = hit[0].title
            out.scheduled_until = hit[2] + timedelta(seconds=hit[0].post_roll_seconds or 0)
    out.current_recording_id = db.scalar(select(IngestRecording.id).where(
        IngestRecording.source_id == s.id, IngestRecording.status == "receiving").limit(1))
    return out


def _limits(duration: int | None, size: int | None) -> tuple[int, int | None]:
    """Durée : défaut et maximum INGEST_MAX_DURATION_SECONDS. Taille : None ou 0 = aucune limite, sauf plafond
    INGEST_MAX_BYTES (> 0) qui s'applique alors."""
    s = get_settings()
    duration = s.ingest_max_duration_seconds if duration is None else duration
    cap = s.ingest_max_bytes or None
    size = size or cap
    if not 10 <= duration <= s.ingest_max_duration_seconds:
        raise field_error(["max_duration_seconds"], f"durée maximale entre 10 s et {s.ingest_max_duration_seconds} s")
    if size is not None and not 1024 ** 2 <= size <= (cap or 2 ** 62):
        raise field_error(["max_bytes"], f"taille maximale entre 1 Mio et {cap} octets" if cap else "taille maximale d'au moins 1 Mio")
    return duration, size


def _validate_config(db: Session, protocol: str, data: dict, source: IngestSource | None):
    try:
        connector = get_connector(protocol)
    except ConfigError as exc:
        raise field_error(["protocol"], str(exc)) from None
    others = select(IngestSource.listen_port).where(IngestSource.listen_port.is_not(None))
    if source is not None:
        others = others.where(IngestSource.id != source.id)
    try:
        return connector.validate(data, current=source.config if source else None,
                                  has_secret=bool(source and source.secret), ports_in_use=set(db.scalars(others)))
    except ConfigError as exc:
        raise field_error(["config", exc.field], str(exc)) from None


def _mxl_checks(config: dict, queue: TaskQueue, db: Session) -> list["TestCheck"]:
    """Flux présents et actifs dans le domaine (vu depuis l'API), enregistrement possible dans le service d'ingest."""
    out = []
    try:                                  # domaine actif (page MXL), comme l'enregistrement
        path = mxl.domain_path(mxl.requested(db)["domain"])
    except ValueError as exc:
        return [TestCheck(key="mxl_domain", label="Domaine MXL", status="error", message=str(exc))]
    found = mxl.discover(path)
    if not found["readable"]:
        out.append(TestCheck(key="mxl_domain", label="Domaine MXL", status="error", message=found["error"]))
        return out
    flows = {f["id"]: f for f in found["flows"]}
    for key, label, flow_id, kind in (("mxl_video", "Flux vidéo", config["video_flow_id"], "video"),
                                      ("mxl_audio", "Flux audio", config.get("audio_flow_id"), "audio")):
        if not flow_id:
            continue
        f = flows.get(flow_id)
        if f is None:
            out.append(TestCheck(key=key, label=label, status="warning",
                                 message="absent du domaine pour l'instant : l'enregistrement démarrera quand son écrivain le créera"))
        elif f["kind"] != kind:
            out.append(TestCheck(key=key, label=label, status="error", message=f"ce flux est de type « {f['kind']} », pas {kind}"))
        else:
            detail = ", ".join(x for x in (f.get("media_type"), f"{f['width']}×{f['height']}" if f.get("width") else None,
                                           f.get("rate"), f"{f['channels']} canaux" if f.get("channels") else None) if x)
            out.append(TestCheck(key=key, label=label, status="ok" if f["active"] else "warning",
                                 message=f"« {f['label']} » ({detail}) — " + ("actif" if f["active"] else "aucun écrivain actif pour l'instant")))
    cap = ingest_capabilities(queue).get("mxl")
    if cap and not cap.get("available"):
        out.append(TestCheck(key="mxl_capture", label="Enregistrement MXL", status="error", message=cap.get("reason") or "indisponible"))
    elif cap:
        out.append(TestCheck(key="mxl_capture", label="Enregistrement MXL", status="ok", message="SDK MXL et GStreamer présents dans le service d'ingest"))
    return out


def _target_storage(db: Session, storage_id: uuid.UUID | None, subdir: str | None,
                    current: uuid.UUID | None = None) -> tuple[uuid.UUID | None, str | None]:
    """Stockage SMB/NFS de destination : jamais un stockage de playout (ply), monté en écriture, lecture ET écriture
    confirmées par le service de montage. `current` : stockage déjà affecté à la source, qu'on peut conserver même si
    ses droits ne sont plus confirmés (coupure passagère) ; le choisir à nouveau, lui ou un autre, exige la règle."""
    if storage_id is None:
        if subdir:
            raise field_error(["storage_subdir"], "sous-dossier sans stockage de destination")
        return None, None
    storage = db.get(Storage, storage_id)
    if storage is None:
        raise field_error(["storage_id"], "stockage introuvable")
    if storage.is_playout:
        raise field_error(["storage_id"], "stockage de playout (ply) : jamais indexé, il ne peut pas recevoir un ingest "
                                          "(les fichiers reçus doivent être indexés dans la médiathèque)")
    if storage.read_only:
        raise field_error(["storage_id"], "stockage en lecture seule : l'ingest ne peut pas y écrire")
    if storage.access != "rw" and storage.id != current:
        why = {"ro": "lecture seule constatée sur le partage", "wo": "écriture sans lecture constatée sur le partage",
               "none": "ni lecture ni écriture constatées sur le partage"}.get(storage.access or "", "droits non confirmés "
               "(stockage non monté ou pas encore vérifié)")
        raise field_error(["storage_id"], f"« {storage.name} » : {why} ; un ingest exige la lecture et l'écriture confirmées "
                                          "(voir le menu Stockage)")
    if storage.id != current:
        # Swarm à plusieurs nœuds : l'ingest écrit depuis le nœud « media », qui doit lui aussi avoir les droits rw.
        from mam.storages.nodes import storage_media_problem
        problem = storage_media_problem(db, storage)
        if problem:
            raise field_error(["storage_id"], f"« {storage.name} » : {problem} ; un ingest exige la lecture et l'écriture "
                                              "confirmées sur le nœud de l'ingest (voir le menu Stockage)")
    try:
        return storage.id, validate_subdir(subdir, "storage_subdir")
    except SpecError as exc:
        raise field_error(["storage_subdir"], str(exc)) from None


def _target_folder(db: Session, folder_id: uuid.UUID, principal: Principal) -> Folder:
    """Dossier cible d'une source. Un gestionnaire de l'Ingest non administrateur doit pouvoir y déposer : une source
    ne sert pas à écrire dans un dossier qui lui est fermé."""
    folder = db.get(Folder, folder_id)
    if folder is None:
        raise field_error(["folder_id"], "dossier introuvable")
    if Right.UPLOAD not in _rights(db, principal)(folder.id):
        raise field_error(["folder_id"], "droit de dépôt requis sur ce dossier", 403)
    return folder


def _commit_unique(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise field_error(["name"], "nom ou port déjà utilisé par une autre source", 409) from None


# --- Routes -----------------------------------------------------------------------------------------

@router.get("/protocols", response_model=list[ProtocolOut])
def list_protocols(queue: Annotated[TaskQueue, Depends(get_queue)],
                   principal: Annotated[Principal, Depends(require_scope("read"))]) -> list[ProtocolOut]:
    """Connecteurs d'ingest (SRT, MXL…), leurs paramètres et leur disponibilité réelle dans le service d'ingest
    (outils présents, configuration) : un protocole indisponible est signalé, jamais simulé."""
    s = get_settings()
    caps = ingest_capabilities(queue) if service_online(queue) else {}
    out = []
    for c in protocols():
        cap = caps.get(c.protocol)
        available, reason = (cap.get("available"), cap.get("reason")) if cap else (None, None)
        if c.protocol == "mxl" and not s.mxl_domains:
            available, reason = False, "MXL non configuré sur ce serveur (MXL_DOMAINS vide)"
        lo, hi = c.ports()
        out.append(ProtocolOut(protocol=c.protocol, label=c.label, transport=c.transport, port_min=lo, port_max=hi,
                               max_duration_seconds=s.ingest_max_duration_seconds, max_bytes=s.ingest_max_bytes or None,
                               network=bool(c.transport), available=available, unavailable_reason=reason,
                               tls=(cap or {}).get("tls")))
    return out


@router.get("/mxl/flows", response_model=MxlFlowsOut)
def list_mxl_flows(queue: Annotated[TaskQueue, Depends(get_queue)], db: Annotated[Session, Depends(get_db)],
                   principal: Annotated[Principal, Depends(require_capability("ingest.manage"))]) -> MxlFlowsOut:
    """Découverte des flux MXL des domaines configurés (MXL_DOMAINS, montés en lecture dans l'API) : identifiant,
    libellé, type, format, cadence, dimensions, flux actif (écrivain présent). Lecture des descriptions NMOS
    `flow_def.json` seulement : aucun accès aux images, aucun SDK requis côté API."""
    domains = get_settings().mxl_domains
    caps = ingest_capabilities(queue).get("mxl") if service_online(queue) else None
    if not domains:
        return MxlFlowsOut(configured=False, capture=caps, domains=[])
    try:                                  # domaine actif (page MXL)
        path = mxl.domain_path(mxl.requested(db)["domain"])
    except ValueError as exc:
        return MxlFlowsOut(configured=True, capture=caps,
                           domains=[MxlDomainOut(path=mxl.requested(db)["domain"] or "/", readable=False, error=str(exc), flows=[])])
    return MxlFlowsOut(configured=True, capture=caps, domains=[MxlDomainOut(**mxl.discover(path))])


@router.get("/sources", response_model=SourceListOut)
def list_sources(request: Request, db: Annotated[Session, Depends(get_db)],
                 queue: Annotated[TaskQueue, Depends(get_queue)],
                 principal: Annotated[Principal, Depends(require_scope("read"))],
                 protocol: Annotated[str | None, Query(pattern=PROTOCOLS, description="ex. srt ; plusieurs : srt,rtmp")] = None) -> SourceListOut:
    """Sources d'ingest et leur état (réception, erreurs) ; toutes les sources et leurs paramètres complets avec le
    droit « Ingest : gérer ». Droit « Ingest : voir » requis."""
    check_capability(db, principal, "ingest.view")
    rights = _rights(db, principal)
    admin = has_capability(db, principal, "ingest.manage")
    record = has_capability(db, principal, "ingest.record")
    online = service_online(queue)
    host = _host(request)
    items = [_source_out(db, s, rights(s.folder_id), admin, online, host, record)
             for s in db.scalars(select(IngestSource).order_by(IngestSource.name))
             if (admin or Right.READ in rights(s.folder_id)) and (not protocol or s.protocol in protocol.split(","))]
    return SourceListOut(items=items, service_online=online)


@router.post("/sources", response_model=SourceOut, status_code=status.HTTP_201_CREATED)
def create_source(body: SourceIn, request: Request, db: Annotated[Session, Depends(get_db)],
                  queue: Annotated[TaskQueue, Depends(get_queue)],
                  principal: Annotated[Principal, Depends(require_capability("ingest.manage"))]) -> SourceOut:
    """Crée une source d'ingest (connecteur, port, paramètres, dossier ou stockage cible). Entrées validées ;
    erreurs rattachées aux champs (422)."""
    name = _clean_name(body.name)
    folder = _target_folder(db, body.folder_id, principal)
    duration, size = _limits(body.max_duration_seconds, body.max_bytes)
    cfg = _validate_config(db, body.protocol, body.config, None)
    storage_id, subdir = _target_storage(db, body.storage_id, body.storage_subdir)
    source = IngestSource(name=name, protocol=body.protocol, folder_id=folder.id, enabled=body.enabled,
                          storage_id=storage_id, storage_subdir=subdir,
                          listen_port=cfg.listen_port, config=cfg.config, secret=cfg.secret,
                          max_duration_seconds=duration, max_bytes=size, created_by=principal.user.id)
    db.add(source)
    _commit_unique(db)
    audit_event(db, "ingest_source_created", user_id=str(principal.user.id), target_type="ingest_source",
                target_id=str(source.id), protocol=source.protocol, port=source.listen_port, folder_id=str(folder.id))
    return _source_out(db, source, ALL_RIGHTS, True, service_online(queue), _host(request))


@router.patch("/sources/{source_id}", response_model=SourceOut)
def update_source(source_id: uuid.UUID, body: SourcePatch, request: Request, db: Annotated[Session, Depends(get_db)],
                  queue: Annotated[TaskQueue, Depends(get_queue)],
                  principal: Annotated[Principal, Depends(require_capability("ingest.manage"))]) -> SourceOut:
    """Modifie une source d'ingest (configuration, activation). Source inconnue : 404."""
    source = db.get(IngestSource, source_id)
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "source introuvable")
    changed = []
    if body.name is not None and _clean_name(body.name) != source.name:
        source.name = _clean_name(body.name)
        changed.append("name")
    if body.folder_id is not None and body.folder_id != source.folder_id:
        source.folder_id = _target_folder(db, body.folder_id, principal).id
        changed.append("folder_id")
    if body.enabled is not None and body.enabled != source.enabled:
        source.enabled = body.enabled
        if not body.enabled:
            source.rec_requested = False         # écoute arrêtée : REC désarmé (pas de reprise surprise au redémarrage)
        changed.append("enabled")
    if body.max_duration_seconds is not None or body.max_bytes is not None:
        duration, size = _limits(body.max_duration_seconds if body.max_duration_seconds is not None else source.max_duration_seconds,
                                 body.max_bytes if body.max_bytes is not None else source.max_bytes)
        if (duration, size) != (source.max_duration_seconds, source.max_bytes):
            source.max_duration_seconds, source.max_bytes = duration, size
            changed.append("limits")
    if body.clear_storage and source.storage_id is not None:
        source.storage_id, source.storage_subdir = None, None
        changed.append("storage")
    elif body.storage_id is not None or (body.storage_subdir is not None and source.storage_id is not None):
        target = _target_storage(db, body.storage_id or source.storage_id,
                                 body.storage_subdir if body.storage_subdir is not None else source.storage_subdir,
                                 current=source.storage_id)
        if target != (source.storage_id, source.storage_subdir):
            source.storage_id, source.storage_subdir = target
            changed.append("storage")
    if body.config is not None:
        cfg = _validate_config(db, source.protocol, body.config, source)
        if cfg.listen_port != source.listen_port or cfg.config != source.config or not cfg.keep_secret:
            source.listen_port, source.config = cfg.listen_port, cfg.config
            if not cfg.keep_secret:
                source.secret = cfg.secret
            changed.append("config")
    if changed:
        if set(changed) - {"name"}:
            source.revision = IngestSource.revision + 1       # le service relance l'écoute
        _commit_unique(db)
        db.refresh(source)
        audit_event(db, "ingest_source_updated", user_id=str(principal.user.id), target_type="ingest_source",
                    target_id=str(source.id), changed=changed)
    return _source_out(db, source, ALL_RIGHTS, True, service_online(queue), _host(request))


@router.post("/sources/test", response_model=SourceTestOut)
def test_source(body: SourceTestIn, request: Request, db: Annotated[Session, Depends(get_db)],
                queue: Annotated[TaskQueue, Depends(get_queue)],
                principal: Annotated[Principal, Depends(require_capability("ingest.manage"))]) -> SourceTestOut:
    """Vérifie une configuration de source sans l'enregistrer : paramètres du protocole (erreurs par champ, 422),
    port libre dans la plage ouverte, service d'enregistrement joignable, dossier et stockage de destination."""
    source = db.get(IngestSource, body.source_id) if body.source_id else None
    if body.source_id and source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "source introuvable")
    cfg = _validate_config(db, body.protocol, body.config, source)
    checks: list[TestCheck] = []
    connector = get_connector(body.protocol)
    lo, hi = connector.ports()
    if connector.transport:
        checks.append(TestCheck(key="config", label=f"Paramètres {connector.protocol.upper()}", status="ok",
                                message=f"port {cfg.listen_port} libre (plage {lo}–{hi}), {connector.describe(cfg.config)}"))
    else:
        checks.append(TestCheck(key="config", label=f"Paramètres {connector.protocol.upper()}", status="ok",
                                message=connector.describe(cfg.config)))
    if cfg.config.get("tls") and ingest_capabilities(queue).get(body.protocol, {}).get("tls") is False:
        checks.append(TestCheck(key="tls", label="Certificat", status="error",
                                message="aucun certificat HTTPS dans le service d'ingest : RTMPS demande l'installation en HTTPS (scripts/install.sh --https)"))
    if body.protocol == "mxl":
        checks += _mxl_checks(cfg.config, queue, db)
    online = service_online(queue)
    checks.append(TestCheck(key="service", label="Service d'enregistrement", status="ok" if online else "error",
                            message="joignable : l'écoute démarre quelques secondes après l'enregistrement" if online
                            else "injoignable : aucune réception possible tant qu'il n'est pas relancé"))
    if body.folder_id is None or db.get(Folder, body.folder_id) is None:
        checks.append(TestCheck(key="folder", label="Dossier de destination", status="error",
                                message="choisissez un dossier existant de la médiathèque"))
    else:
        checks.append(TestCheck(key="folder", label="Dossier de destination", status="ok", message="les médias reçus y seront classés"))
    if body.storage_id is None:
        if body.storage_subdir:
            raise field_error(["storage_subdir"], "sous-dossier sans stockage de destination")
        checks.append(TestCheck(key="storage", label="Écriture des fichiers", status="ok", message="stockage objet de Theia"))
    else:
        storage_id, _subdir = _target_storage(db, body.storage_id, body.storage_subdir)
        storage = db.get(Storage, storage_id)
        if storage.enabled and storage.state == "mounted":
            checks.append(TestCheck(key="storage", label="Écriture des fichiers", status="ok",
                                    message=f"stockage « {storage.name} » monté en écriture"))
        else:
            checks.append(TestCheck(key="storage", label="Écriture des fichiers", status="warning",
                                    message=f"stockage « {storage.name} » non monté : les enregistrements attendront son retour "
                                            "sur le serveur d'ingest avant d'être déposés"))
    if source is not None and source.enabled and online and source.state == "error":
        checks.append(TestCheck(key="listen", label="Écoute actuelle", status="warning",
                                message=source.state_message or "erreur d'écoute : enregistrer ou redémarrer l'écoute"))
    host, note = _host(request)
    return SourceTestOut(ok=all(c.status != "error" for c in checks), checks=checks,
                         address=connector.address_hint(host, cfg.listen_port, cfg.config), address_note=note)


@router.post("/sources/{source_id}/restart", response_model=SourceOut)
def restart_source(source_id: uuid.UUID, request: Request, db: Annotated[Session, Depends(get_db)],
                   queue: Annotated[TaskQueue, Depends(get_queue)],
                   principal: Annotated[Principal, Depends(require_capability("ingest.manage"))]) -> SourceOut:
    """Redémarre l'écoute (après une erreur, un émetteur bloqué…). Une réception en cours est arrêtée et ce qui a
    été reçu est enregistré ; l'émetteur peut ensuite se reconnecter."""
    source = db.get(IngestSource, source_id)
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "source introuvable")
    if not source.enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "source arrêtée : démarrez l'écoute plutôt que de la redémarrer")
    receiving = source.state == "receiving"
    source.revision = IngestSource.revision + 1         # le service relance l'écoute (comme après une modification)
    db.commit()
    db.refresh(source)
    audit_event(db, "ingest_source_restarted", user_id=str(principal.user.id), target_type="ingest_source",
                target_id=str(source.id), interrupted_reception=receiving)
    return _source_out(db, source, ALL_RIGHTS, True, service_online(queue), _host(request))


def _rec_toggle(db: Session, principal: Principal, source_id: uuid.UUID, on: bool) -> IngestSource:
    """REC / STOP : droit « Ingest : enregistrer » (dépendance), source visible (lecture), dépôt sur son dossier ;
    passage conditionnel (deux demandes simultanées ou un double clic : une seule acceptée, l'autre en 409)."""
    source = db.get(IngestSource, source_id)
    rights = _rights(db, principal)
    if source is None or not (has_capability(db, principal, "ingest.manage") or Right.READ in rights(source.folder_id)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "source introuvable")
    if Right.UPLOAD not in rights(source.folder_id):
        audit_event(db, "access_denied", user_id=str(principal.user.id), target_type="ingest_source",
                    target_id=str(source.id), reason="ingest_rec_without_upload")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "droit de dépôt requis sur le dossier de destination de la source")
    if not get_connector(source.protocol).gated:
        raise HTTPException(status.HTTP_409_CONFLICT, "REC / STOP non disponible pour ce protocole")
    if on and not source.enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "écoute arrêtée : démarrez l'écoute de la source avant REC")
    if on and source.storage_id is None:            # enregistrement versé au stockage objet (MinIO)
        full = object_quota.refusal(db)
        if full:
            raise HTTPException(507, full)
    values = {"rec_requested": on, "rec_requested_at": func.now() if on else None,
              "rec_requested_by": principal.user.id if on else None}
    won = db.execute(update(IngestSource).where(IngestSource.id == source.id, IngestSource.rec_requested.is_(not on))
                     .values(**values).execution_options(synchronize_session=False)).rowcount
    skipped = None
    if not on:                      # STOP pendant un créneau planifié : cette occurrence est annulée (les suivantes restent)
        from mam.api.ingest_schedule_routes import active_schedule, skip_occurrence
        hit = active_schedule(db, source.id)
        if hit and skip_occurrence(db, hit[0], hit[1]):
            skipped = hit
            won = 1
    if won != 1:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "enregistrement déjà en cours (REC déjà armé)" if on
                            else "aucun enregistrement à arrêter (REC non armé)")
    db.commit()
    db.refresh(source)
    audit_event(db, "ingest_rec_started" if on else "ingest_rec_stopped", user_id=str(principal.user.id),
                target_type="ingest_source", target_id=str(source.id), source_name=source.name,
                receiving=source.state == "receiving",
                **({"schedule_id": str(skipped[0].id), "occurrence_start": skipped[1].isoformat()} if skipped else {}))
    log.info("ingest : REC armé" if on else "ingest : STOP demandé", extra={"event": "ingest_rec" if on else "ingest_stop",
                                                                          "source_id": str(source.id)})
    return source


@router.post("/sources/{source_id}/rec", response_model=SourceOut, summary="Démarrer l'enregistrement d'une source (REC)")
def rec_source(source_id: uuid.UUID, request: Request, db: Annotated[Session, Depends(get_db)],
               queue: Annotated[TaskQueue, Depends(get_queue)],
               principal: Annotated[Principal, Depends(require_capability("ingest.record"))]) -> SourceOut:
    """REC : le flux reçu sur cette source est enregistré, tout de suite si un émetteur est connecté, sinon dès sa
    connexion (prise en compte en moins d'une seconde par le service d'enregistrement). 409 si REC est déjà armé ou
    si l'écoute est arrêtée ; 403 sans droit de dépôt sur le dossier de destination. Audit `ingest_rec_started`."""
    source = _rec_toggle(db, principal, source_id, True)
    return _source_out(db, source, _rights(db, principal)(source.folder_id), has_capability(db, principal, "ingest.manage"),
                       service_online(queue), _host(request), True)


@router.post("/sources/{source_id}/stop", response_model=SourceOut, summary="Arrêter l'enregistrement d'une source (STOP)")
def stop_source_recording(source_id: uuid.UUID, request: Request, db: Annotated[Session, Depends(get_db)],
                          queue: Annotated[TaskQueue, Depends(get_queue)],
                          principal: Annotated[Principal, Depends(require_capability("ingest.record"))]) -> SourceOut:
    """STOP : l'enregistrement en cours se termine (fichier fermé sur une frontière de paquet, puis envoyé dans la
    médiathèque) ; l'émetteur reste connecté et l'écoute continue. 409 si REC n'est pas armé. Audit
    `ingest_rec_stopped`."""
    source = _rec_toggle(db, principal, source_id, False)
    return _source_out(db, source, _rights(db, principal)(source.folder_id), has_capability(db, principal, "ingest.manage"),
                       service_online(queue), _host(request), True)


@router.delete("/sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_source(source_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                  principal: Annotated[Principal, Depends(require_capability("ingest.manage"))]) -> Response:
    """Supprime la source ; une réception en cours est arrêtée et ce qui a été reçu est enregistré.
    L'historique des enregistrements est conservé."""
    source = db.get(IngestSource, source_id)
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "source introuvable")
    name = source.name
    db.delete(source)
    db.commit()
    audit_event(db, "ingest_source_deleted", user_id=str(principal.user.id), target_type="ingest_source",
                target_id=str(source_id), source_name=name)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/recordings", response_model=RecordingListOut)
def list_recordings(db: Annotated[Session, Depends(get_db)],
                    principal: Annotated[Principal, Depends(require_scope("read"))],
                    source_id: Annotated[uuid.UUID | None, Query()] = None,
                    status_: Annotated[str | None, Query(alias="status", pattern=RECORDING_STATUSES, description="un état ou plusieurs, séparés par des virgules")] = None,
                    protocol: Annotated[str | None, Query(pattern=PROTOCOLS, description="ex. srt,rtmp (la page Ingest) ou mxl (la page MXL)")] = None,
                    since: Annotated[datetime | None, Query(description="timeline : enregistrements encore en cours ou terminés après cet instant")] = None,
                    until: Annotated[datetime | None, Query(description="timeline : enregistrements commencés avant cet instant")] = None,
                    limit: Annotated[int, Query(ge=1, le=500)] = 25,
                    offset: Annotated[int, Query(ge=0, le=10_000)] = 0) -> RecordingListOut:
    """Enregistrements des ingests (en réception, en finalisation, terminés, en échec), paginés, filtrables par
    source et statut ; `since`/`until` : ceux qui chevauchent une plage horaire (timeline de la page Ingest).
    Droit « Ingest : voir » (ou « MXL : voir » pour les enregistrements MXL) requis."""
    if since and until and until <= since:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "« until » doit être postérieur à « since ».")
    if not (has_capability(db, principal, "ingest.view") or (protocol == "mxl" and has_capability(db, principal, "mxl.view"))):
        check_capability(db, principal, "ingest.view")
    admin = principal.user.is_admin and not principal.is_token
    manager = has_capability(db, principal, "ingest.manage")
    visible = []
    if not admin:
        readable = [fid for fid, r in folder_rights_map(db, principal).items() if Right.READ in r]
        visible.append(in_folders(db, IngestRecording.folder_id, readable))
    if protocol:
        visible.append(IngestRecording.protocol.in_(protocol.split(",")))
    counts = dict(db.execute(select(IngestRecording.status, func.count()).where(*visible)
                             .group_by(IngestRecording.status)).all())
    filters = list(visible)
    if source_id:
        filters.append(IngestRecording.source_id == source_id)
    if status_:
        filters.append(IngestRecording.status.in_(status_.split(",")))
    if until:
        filters.append(IngestRecording.started_at < until)
    if since:   # encore en cours (sans fin) ou terminé après le début de la plage
        filters.append(or_(IngestRecording.ended_at.is_(None), IngestRecording.ended_at > since))
    q = select(IngestRecording).where(*filters)
    total = db.scalar(select(func.count()).select_from(IngestRecording).where(*filters))
    rows = list(db.scalars(q.order_by(IngestRecording.started_at.desc()).limit(limit).offset(offset)))
    existing = set(db.scalars(select(Asset.id).where(Asset.id.in_([r.asset_id for r in rows if r.asset_id]))))
    items = [RecordingOut(id=r.id, source_id=r.source_id, source_name=r.source_name, protocol=r.protocol,
                          folder_id=r.folder_id, status=r.status, started_at=r.started_at, ended_at=r.ended_at,
                          bytes_received=r.bytes_received, duration_seconds=r.duration_seconds,
                          end_reason=r.end_reason, error=r.error, attempts=r.attempts,
                          asset_id=r.asset_id if r.asset_id in existing else None,
                          can_retry=manager and r.status == "failed" and bool(r.local_path),
                          live_status=r.live_status, live_error=r.live_error, live_segments=len(r.live_segments or []),
                          live_duration_seconds=round(sum(r.live_segments or []), 3), title=r.title, schedule_id=r.schedule_id)
             for r in rows]
    return RecordingListOut(items=items, total=total, limit=limit, offset=offset,
                            counts={k: counts.get(k, 0) for k in ("receiving", "finalizing", "completed", "failed")})


@router.post("/recordings/{recording_id}/retry", status_code=status.HTTP_202_ACCEPTED)
def retry_recording(recording_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                    principal: Annotated[Principal, Depends(require_capability("ingest.manage"))]) -> dict:
    """Relance la finalisation d'un enregistrement en échec dont le fichier est encore sur le serveur
    d'ingest (stockage revenu, dossier cible recréé…). Même identifiant d'asset : aucun doublon."""
    r = db.get(IngestRecording, recording_id)
    if r is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "enregistrement introuvable")
    if r.status != "failed" or not r.local_path:
        raise HTTPException(status.HTTP_409_CONFLICT, "rien à relancer (enregistrement non en échec, ou fichier absent)")
    if r.folder_id is None or db.get(Folder, r.folder_id) is None:
        source = db.get(IngestSource, r.source_id) if r.source_id else None
        if source is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "dossier cible supprimé et source absente : relance impossible")
        r.folder_id = source.folder_id                         # dossier actuel de la source
    r.status, r.attempts, r.error = "finalizing", 0, None
    db.commit()
    audit_event(db, "ingest_recording_retried", user_id=str(principal.user.id), target_type="ingest_recording",
                target_id=str(r.id))
    return {"status": "finalizing"}
