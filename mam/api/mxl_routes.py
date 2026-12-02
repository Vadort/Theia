"""MXL (bêta) : domaines sous la racine montée, domaine actif, flux et mesures en direct (administrateurs).

Le changement de domaine n'est jamais présenté comme fait tant que le service d'ingest ne l'a pas appliqué : l'API
enregistre la demande (app_settings « mxl »), l'ingest l'applique à sa boucle suivante (sans redémarrage) et publie
le domaine réellement utilisé (Redis, mam.ingest.mxl.STATE_KEY). Aucun écrit dans les domaines : la racine est
montée en lecture seule ; Theia ne crée ni ne modifie de domaine ou de flux."""
import json
import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

import redis
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from mam.api.deps import audit_event, get_db, require_admin
from mam.api.ingest_routes import field_error, ingest_capabilities, service_online
from mam.auth import Principal
from mam.ingest import mxl
from mam.models import AppSetting, IngestRecording, IngestSource
from mam.queue import TaskQueue, get_queue

router = APIRouter(prefix="/mxl", tags=["MXL (bêta)"])


class DomainOut(BaseModel):
    domain: str = Field(description="chemin relatif à la racine (« » : la racine elle-même)")
    label: str
    id: str | None = Field(description="identifiant du domain_def.json")
    description: str | None
    flows: int
    active_flows: int
    has_definition: bool


class ServiceOut(BaseModel):
    name: str
    role: str
    state: Literal["ok", "warning", "error", "unknown"]
    message: str


class MxlStatusOut(BaseModel):
    configured: bool
    root_state: str = Field(description="ok | absent | deleted | unreadable | not_configured")
    root_message: str | None
    requested: str = Field(description="domaine demandé (enregistré)")
    previous: str | None = Field(description="domaine précédent (retour arrière)")
    applied: str | None = Field(description="domaine réellement utilisé par le service d'ingest (null : inconnu)")
    status: Literal["applied", "pending", "failed", "unknown", "not_configured"] = Field(
        description="applied : le service d'ingest utilise le domaine demandé ; pending : pas encore ; failed : refusé "
                    "par le service d'ingest (raison dans apply_error) ; unknown : service d'ingest injoignable")
    apply_error: str | None
    requested_at: str | None
    applied_at: str | None
    services: list[ServiceOut]
    domains: list[DomainOut]


class FlowOut(BaseModel):
    id: str
    label: str
    kind: str
    media_type: str | None
    active: bool
    rate: str | None
    width: int | None = None
    height: int | None = None
    channels: int | None = None
    error: str | None = None
    live: dict | None = Field(None, description="mesures en direct (mxl-info du SDK, publiées par le service d'ingest) : "
                                                "index de tête, latence, dernière écriture…")
    measured: dict | None = Field(None, description="débit mesuré par le service d'ingest : grain_rate (grains ou "
                                                    "échantillons par seconde), bytes_per_second (null si le format "
                                                    "est inconnu), history [[horodatage, octets/s]…], last_write, stale")
    state: Literal["active", "interrupted", "stopped"] = Field(
        "stopped", description="active : un écrivain écrit ; interrupted : écrivain présent mais plus d'écriture "
                               "depuis 3 s ; stopped : aucun écrivain")


class FlowsOut(BaseModel):
    domain: str
    readable: bool
    error: str | None
    flows: list[FlowOut]
    live_at: str | None = Field(description="date des mesures en direct (null : indisponibles)")


class DomainIn(BaseModel):
    domain: str = Field("", max_length=130, description="chemin relatif à la racine MXL (« » : la racine)")


def _state(q: TaskQueue) -> dict | None:
    try:
        raw = q.r.get(mxl.STATE_KEY)
        return json.loads(raw) if raw else None
    except (redis.RedisError, ValueError):
        return None


def _status(db: Session, q: TaskQueue) -> MxlStatusOut:
    base = mxl.root()
    rstate, rmsg = mxl.root_state(base)
    req = mxl.requested(db)
    if not base:
        return MxlStatusOut(configured=False, root_state=rstate, root_message=rmsg, requested=req["domain"],
                            previous=req["previous"], applied=None, status="not_configured", apply_error=None,
                            requested_at=req["requested_at"], applied_at=None, services=[], domains=[])
    online = service_online(q)
    st = _state(q) if online else None
    if st is None:
        status_, applied = "unknown", None
    elif st.get("domain") == req["domain"] and st.get("requested_at") == req["requested_at"]:
        status_ = "applied" if st.get("status") == "applied" else "failed"
        applied = st.get("domain") if status_ == "applied" else None
    else:
        status_, applied = "pending", (st.get("domain") if st.get("status") == "applied" else None)
    cap = ingest_capabilities(q).get("mxl") or {}
    services = [
        ServiceOut(name="api", role="découverte des domaines et des flux (lecture seule)",
                   state="ok" if rstate == "ok" else "error", message="racine lisible" if rstate == "ok" else (rmsg or rstate)),
        ServiceOut(name="ingest", role="enregistrement des flux du domaine actif",
                   state="unknown" if not online else ("error" if status_ == "failed" else
                                                       ("ok" if status_ == "applied" and cap.get("available") else "warning")),
                   message=("service d'ingest injoignable : changement de domaine non confirmé" if not online else
                            st.get("error") if status_ == "failed" else
                            "changement en cours d'application" if status_ == "pending" else
                            "domaine appliqué ; enregistrement possible" if cap.get("available") else
                            f"domaine appliqué ; enregistrement indisponible : {cap.get('reason') or 'SDK absent'}")),
    ]
    return MxlStatusOut(configured=True, root_state=rstate, root_message=rmsg, requested=req["domain"],
                        previous=req["previous"], applied=applied, status=status_,
                        apply_error=st.get("error") if st and status_ == "failed" else None,
                        requested_at=req["requested_at"], applied_at=st.get("at") if st else None, services=services,
                        domains=[DomainOut(**{k: v for k, v in d.items() if k != "path"}) for d in mxl.list_domains()])


@router.get("", response_model=MxlStatusOut)
def get_mxl(db: Annotated[Session, Depends(get_db)], q: Annotated[TaskQueue, Depends(get_queue)],
            _: Annotated[Principal, Depends(require_admin)]) -> MxlStatusOut:
    """Racine, domaines, domaine demandé et domaine réellement appliqué par le service d'ingest, état des services."""
    return _status(db, q)


@router.get("/flows", response_model=FlowsOut)
def get_flows(db: Annotated[Session, Depends(get_db)], q: Annotated[TaskQueue, Depends(get_queue)],
              _: Annotated[Principal, Depends(require_admin)],
              domain: Annotated[str | None, Query(max_length=130, description="domaine (relatif) ; défaut : domaine demandé")] = None) -> FlowsOut:
    """Flux d'un domaine (définition NMOS, actif ou non) et mesures en direct publiées par le service d'ingest (tous
    les domaines de la racine, 8 au plus). Enregistrement : domaine utilisé par Theia seulement."""
    rel = mxl.requested(db)["domain"] if domain is None else domain.strip().strip("/")   # « / » : la racine
    try:
        path = mxl.domain_path(rel)
    except ValueError as exc:
        return FlowsOut(domain=rel, readable=False, error=str(exc), flows=[], live_at=None)
    found = mxl.discover(path)
    live, live_at = {}, None
    try:
        raw = q.r.get(mxl.FLOWINFO_KEY)
        info = json.loads(raw) if raw else None
    except (redis.RedisError, ValueError):
        info = None
    dom = (info or {}).get("domains", {}).get(path) or (info if info and info.get("path") == path else None)
    if dom:                                    # mesures publiées par le service d'ingest pour ce domaine
        live, live_at = dom.get("flows") or {}, dom.get("at") or info.get("at")
    flows = []
    for f in found["flows"]:
        info = dict(live.get(f["id"]) or {})
        measured = info.pop("measured", None)
        state = "stopped" if not f["active"] else ("interrupted" if (measured or {}).get("stale") else "active")
        flows.append(FlowOut(**f, live=info or None, measured=measured, state=state))
    return FlowsOut(domain=rel, readable=found["readable"], error=found["error"], live_at=live_at, flows=flows)


@router.get("/flows/{flow_id}/preview", responses={200: {"content": {"image/jpeg": {}}}, 404: {}})
def flow_preview(flow_id: str, db: Annotated[Session, Depends(get_db)], q: Annotated[TaskQueue, Depends(get_queue)],
                 _: Annotated[Principal, Depends(require_admin)]):
    """Aperçu image (JPEG 480 px) d'un flux vidéo (tout domaine de la racine), capturé par le service d'ingest toutes les 5 s
    tant qu'un écran le demande. 404 avec la raison tant qu'aucune image n'est disponible (en préparation, flux
    inactif, SDK absent). Ce n'est pas une vidéo : aperçu vidéo pendant un enregistrement (proxy en direct)."""
    if mxl._uuid(flow_id) != flow_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "flux inconnu")
    try:
        q.r.set(mxl.PREVIEW_WANT + flow_id, "1", ex=20)
        raw = q.r.get(mxl.PREVIEW_IMG + flow_id)
    except redis.RedisError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "file de tâches (Redis) injoignable") from exc
    value = json.loads(raw) if raw else {}
    if not value.get("jpeg"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, value.get("error") or "aperçu en préparation (quelques secondes)")
    import base64
    return Response(base64.b64decode(value["jpeg"]), media_type="image/jpeg",
                    headers={"Cache-Control": "no-store", "X-Preview-At": value.get("at", "")})


def _change(db: Session, q: TaskQueue, admin: Principal, rel: str, action: str) -> MxlStatusOut:
    if not mxl.root():
        raise HTTPException(status.HTTP_409_CONFLICT, "MXL non configuré sur ce serveur")
    rel = (rel or "").strip().strip("/")
    try:
        mxl.domain_path(rel)
    except ValueError as exc:
        raise field_error(["domain"], str(exc)) from exc
    current = mxl.requested(db)
    if rel == current["domain"]:
        return _status(db, q)                    # déjà demandé : rien à faire
    value = {"domain": rel, "previous": current["domain"], "requested_by": str(admin.user.id),
             "requested_at": datetime.now(UTC).isoformat()}
    row = db.get(AppSetting, mxl.SETTINGS_KEY)
    if row is None:
        db.add(AppSetting(key=mxl.SETTINGS_KEY, value=value, updated_by=admin.user.id))
    else:
        row.value, row.updated_by = value, admin.user.id
    db.commit()
    audit_event(db, action, user_id=str(admin.user.id), target_type="mxl_domain", target_id=(rel or "racine")[:64],
                before=current["domain"] or "racine", after=rel or "racine")
    return _status(db, q)


@router.put("/domain", response_model=MxlStatusOut)
def change_domain(body: DomainIn, db: Annotated[Session, Depends(get_db)], q: Annotated[TaskQueue, Depends(get_queue)],
                  admin: Annotated[Principal, Depends(require_admin)]) -> MxlStatusOut:
    """Change le domaine actif (validé : sous la racine, existant, lisible). Statut « pending » jusqu'à ce que le
    service d'ingest l'applique (quelques secondes, sans redémarrage). Les enregistrements en cours gardent leur domaine."""
    return _change(db, q, admin, body.domain, "mxl_domain_change_requested")


@router.post("/domain/revert", response_model=MxlStatusOut)
def revert_domain(db: Annotated[Session, Depends(get_db)], q: Annotated[TaskQueue, Depends(get_queue)],
                  admin: Annotated[Principal, Depends(require_admin)]) -> MxlStatusOut:
    """Revient au domaine précédent (409 s'il n'y en a pas)."""
    prev = mxl.requested(db)["previous"]
    if prev is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "aucun domaine précédent")
    return _change(db, q, admin, prev, "mxl_domain_reverted")


# --- Enregistrement d'un flux depuis la page MXL ---------------------------------------------------------------------
# Réutilise l'ingest existant : démarrer = activer une source MXL pour ce flux (créée au besoin), arrêter = la
# désactiver ; le service d'ingest enregistre, finalise et crée le média (vérifié) comme pour toute source.

class RecordingIn(BaseModel):
    video_flow_id: str = Field(max_length=40)
    audio_flow_id: str | None = Field(None, max_length=40)
    folder_id: uuid.UUID
    max_duration_seconds: int | None = Field(None, description="défaut et maximum : INGEST_MAX_DURATION_SECONDS")


class MxlRecordingOut(BaseModel):
    source_id: uuid.UUID
    name: str
    video_flow_id: str
    audio_flow_id: str | None
    folder_id: uuid.UUID
    state: Literal["starting", "recording", "finalizing", "done", "error", "stopped"] = Field(
        description="starting : en attente du flux ou démarrage ; recording : en cours ; finalizing : média en cours "
                    "de vérification et de dépôt ; done : média créé ; error ; stopped : arrêté sans média")
    message: str | None
    recording_id: uuid.UUID | None
    started_at: datetime | None
    bytes_received: int
    duration_seconds: float | None
    asset_id: uuid.UUID | None
    live_status: str | None = Field(description="aperçu vidéo (proxy en direct) pendant l'enregistrement")


def _rec_out(db: Session, src: IngestSource) -> MxlRecordingOut:
    rec = db.scalars(select(IngestRecording).where(IngestRecording.source_id == src.id)
                     .order_by(IngestRecording.started_at.desc()).limit(1)).first()
    message = None
    if rec is not None and rec.status == "receiving":
        state = "recording"
    elif rec is not None and rec.status == "finalizing":
        state = "finalizing"
    elif src.enabled:
        state = "error" if src.state == "error" else "starting"   # en attente du flux (ou erreur de la source)
        message = src.state_message
        rec = None                                         # l'enregistrement précédent n'est pas celui-ci
    elif rec is not None and rec.status == "completed" and rec.asset_id:
        state = "done"
    elif rec is not None and rec.status == "failed":
        state, message = "error", rec.error
    else:
        state = "stopped"
    cfg = src.config or {}
    return MxlRecordingOut(source_id=src.id, name=src.name, video_flow_id=cfg.get("video_flow_id", ""),
                           audio_flow_id=cfg.get("audio_flow_id"), folder_id=src.folder_id, state=state, message=message,
                           recording_id=rec.id if rec else None, started_at=rec.started_at if rec else None,
                           bytes_received=rec.bytes_received if rec else 0,
                           duration_seconds=rec.duration_seconds if rec else None,
                           asset_id=rec.asset_id if rec else None, live_status=rec.live_status if rec else None)


@router.get("/recordings", response_model=list[MxlRecordingOut])
def list_recordings(db: Annotated[Session, Depends(get_db)], _: Annotated[Principal, Depends(require_admin)]) -> list[MxlRecordingOut]:
    """Enregistrements MXL (une entrée par flux enregistré) : état, octets, durée, média créé, aperçu en direct."""
    sources = db.scalars(select(IngestSource).where(IngestSource.protocol == "mxl").order_by(IngestSource.updated_at.desc()))
    return [_rec_out(db, s) for s in sources]


@router.post("/recordings", response_model=MxlRecordingOut, status_code=status.HTTP_201_CREATED)
def start_recording(body: RecordingIn, db: Annotated[Session, Depends(get_db)], q: Annotated[TaskQueue, Depends(get_queue)],
                    admin: Annotated[Principal, Depends(require_admin)]) -> MxlRecordingOut:
    """Démarre l'enregistrement d'un flux vidéo (et d'un flux audio facultatif) du domaine actif vers un dossier.
    Une seule demande à la fois par flux (409 si déjà en cours ou demandée : doubles clics, deux écrans)."""
    from mam.api.ingest_routes import _commit_unique, _limits, _target_folder, _validate_config
    base = mxl.root()
    if not base:
        raise HTTPException(status.HTTP_409_CONFLICT, "MXL non configuré sur ce serveur")
    video = mxl._uuid(body.video_flow_id)
    audio = mxl._uuid(body.audio_flow_id) if body.audio_flow_id else None
    if video is None:
        raise field_error(["video_flow_id"], "identifiant (UUID) du flux vidéo attendu")
    if body.audio_flow_id and audio is None:
        raise field_error(["audio_flow_id"], "identifiant (UUID) du flux audio attendu")
    try:
        path = mxl.domain_path(mxl.requested(db)["domain"])
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, f"domaine actif indisponible : {exc}") from exc
    flows = {f["id"]: f for f in mxl.discover(path)["flows"]}
    if flows.get(video, {}).get("kind") != "video":
        raise field_error(["video_flow_id"], "flux vidéo introuvable dans le domaine actif")
    if audio and flows.get(audio, {}).get("kind") != "audio":
        raise field_error(["audio_flow_id"], "flux audio introuvable dans le domaine actif")
    folder = _target_folder(db, body.folder_id)
    duration, _ = _limits(body.max_duration_seconds, None)
    lock = f"mam:mxl:rec:lock:{video}"
    try:
        if not q.r.set(lock, "1", nx=True, ex=15):
            raise HTTPException(status.HTTP_409_CONFLICT, "démarrage déjà demandé pour ce flux")
    except redis.RedisError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "file de tâches (Redis) injoignable") from exc
    try:
        existing = [s_ for s_ in db.scalars(select(IngestSource).where(IngestSource.protocol == "mxl"))
                    if (s_.config or {}).get("video_flow_id") == video]
        if any(s_.enabled for s_ in existing):
            raise HTTPException(status.HTTP_409_CONFLICT, "ce flux est déjà en cours d'enregistrement")
        cfg = _validate_config(db, "mxl", {"domain": base, "video_flow_id": video, "audio_flow_id": audio}, None)
        if existing:                                   # même flux déjà enregistré auparavant : source réutilisée
            src = existing[0]
            src.config, src.folder_id, src.max_duration_seconds = cfg.config, folder.id, duration
            src.enabled, src.state, src.state_message = True, "starting", None
            src.revision = IngestSource.revision + 1
        else:
            label = "".join(c for c in flows[video]["label"] if c.isalnum() or c in " -_")[:60].strip() or "flux"
            src = IngestSource(name=f"MXL {label} {video[:8]}", protocol="mxl", folder_id=folder.id, enabled=True,
                               listen_port=None, config=cfg.config, max_duration_seconds=duration,
                               created_by=admin.user.id)
            db.add(src)
        _commit_unique(db)
        db.refresh(src)
    finally:
        try:
            q.r.delete(lock)
        except redis.RedisError:
            pass
    audit_event(db, "mxl_recording_started", user_id=str(admin.user.id), target_type="ingest_source",
                target_id=str(src.id), video_flow_id=video, audio_flow_id=audio, folder_id=str(folder.id))
    return _rec_out(db, src)


@router.post("/recordings/{source_id}/stop", response_model=MxlRecordingOut)
def stop_recording(source_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                   admin: Annotated[Principal, Depends(require_admin)]) -> MxlRecordingOut:
    """Arrête l'enregistrement : le service d'ingest termine le fichier, le vérifie puis crée le média (quelques
    secondes). 409 s'il n'est pas en cours."""
    src = db.get(IngestSource, source_id)
    if src is None or src.protocol != "mxl":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "enregistrement MXL introuvable")
    if not src.enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "cet enregistrement n'est pas en cours")
    src.enabled = False
    src.revision = IngestSource.revision + 1
    db.commit()
    db.refresh(src)
    audit_event(db, "mxl_recording_stop_requested", user_id=str(admin.user.id), target_type="ingest_source",
                target_id=str(src.id))
    return _rec_out(db, src)
