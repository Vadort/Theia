"""MXL (bêta) : domaines sous la racine montée, domaine actif, flux et mesures en direct (administrateurs).

Le changement de domaine n'est jamais présenté comme fait tant que le service d'ingest ne l'a pas appliqué : l'API
enregistre la demande (app_settings « mxl »), l'ingest l'applique à sa boucle suivante (sans redémarrage) et publie
le domaine réellement utilisé (Redis, mam.ingest.mxl.STATE_KEY). Aucun écrit dans les domaines : la racine est
montée en lecture seule ; Theia ne crée ni ne modifie de domaine ou de flux."""
import json
import re
import uuid
from urllib.parse import quote
from datetime import UTC, datetime
from typing import Annotated, Literal

import redis
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from mam.api.deps import audit_event, get_db, has_capability, require_capability
from mam import live
from mam.api.ingest_routes import field_error, ingest_capabilities, service_online
from mam.api.media_routes import _stream, media_principal
from mam.auth import Principal
from mam.ingest import mxl
from mam.models import AppSetting, IngestRecording, IngestSource, Storage
from mam.queue import TaskQueue, get_queue
from mam.storage import S3Storage, get_storage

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
    description: str | None = None
    group: str | None = Field(None, description="fonction média qui produit le flux (group hint NMOS)")
    group_role: str | None = None
    interlace: str | None = None
    colorspace: str | None = None
    transfer: str | None = None
    component_range: str | None = None
    bit_depth: int | None = None
    sampling: str | None = Field(None, description="sous-échantillonnage chroma déduit des composantes (4:2:2…)")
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
        ServiceOut(name="api", role=("découverte des domaines et des flux (catalogue publié par le service d'ingest)"
                                     if mxl.catalog_mode() else "découverte des domaines et des flux (lecture seule)"),
                   state="ok" if rstate == "ok" else "error", message="racine lisible" if rstate == "ok" else (rmsg or rstate)),
        ServiceOut(name="ingest", role="enregistrement des flux (domaine de chaque flux), mesures et lectures en direct",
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
            _: Annotated[Principal, Depends(require_capability("mxl.view"))]) -> MxlStatusOut:
    """Racine, domaines, domaine demandé et domaine réellement appliqué par le service d'ingest, état des services."""
    return _status(db, q)


@router.get("/flows", response_model=FlowsOut)
def get_flows(db: Annotated[Session, Depends(get_db)], q: Annotated[TaskQueue, Depends(get_queue)],
              _: Annotated[Principal, Depends(require_capability("mxl.view"))],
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


class LiveOut(BaseModel):
    session_id: str
    flow_id: str
    state: Literal["starting", "live", "ended", "error"] = Field(
        description="starting : démarrage (premiers segments dans quelques secondes) ; live ; ended : arrêtée (plus de "
                    "spectateur, durée maximale) ; error : raison dans error")
    error: str | None = None
    segments: int = 0


def _live_state(q: TaskQueue, sid: str) -> dict:
    if not re.fullmatch(r"[0-9a-f]{32}", sid):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "lecture inconnue")
    try:
        raw = q.r.get(mxl.LIVE_STATE + sid)
    except redis.RedisError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "file de tâches (Redis) injoignable") from exc
    if not raw:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "lecture inconnue ou expirée")
    return json.loads(raw)


def _live_out(sid: str, st: dict) -> LiveOut:
    return LiveOut(session_id=sid, flow_id=st.get("flow_id", ""), state=st.get("state", "starting"), error=st.get("error"),
                   segments=len(st.get("durations") or []))


def _keepalive(q: TaskQueue, sid: str, st: dict) -> None:
    """Un lecteur regarde encore : la session reste demandée (sinon arrêtée LIVE_KEEPALIVE s après)."""
    if st.get("state") in ("starting", "live"):
        try:
            raw = q.r.get(mxl.LIVE_WANT + st.get("flow_id", ""))
            if raw and json.loads(raw).get("session") == sid:
                q.r.expire(mxl.LIVE_WANT + st["flow_id"], mxl.LIVE_KEEPALIVE)
        except redis.RedisError:
            pass


@router.post("/flows/{flow_id}/live", response_model=LiveOut, status_code=status.HTTP_201_CREATED)
def start_live(flow_id: str, db: Annotated[Session, Depends(get_db)], q: Annotated[TaskQueue, Depends(get_queue)],
               admin: Annotated[Principal, Depends(require_capability("mxl.view"))],
               domain: Annotated[str | None, Query(max_length=130, description="domaine (relatif, « / » : racine) ; défaut : domaine demandé")] = None) -> LiveOut:
    """« Regarder en direct » : vraie vidéo du flux, sans enregistrement (aperçu H.264 léger : 288 lignes, 12,5 i/s, sans son, quelques secondes de retard),
    produite par le service d'ingest tant qu'un lecteur la regarde (10 min au plus, 2 lectures simultanées au plus).
    Plusieurs écrans sur le même flux partagent la même lecture. 409 si le flux n'a pas d'écrivain."""
    if mxl._uuid(flow_id) != flow_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "flux inconnu")
    rel = mxl.requested(db)["domain"] if domain is None else domain.strip().strip("/")
    try:
        path = mxl.domain_path(rel)
    except ValueError as exc:
        raise field_error(["domain"], str(exc)) from exc
    flow = next((f for f in mxl.discover(path)["flows"] if f["id"] == flow_id), None)
    if flow is None or flow["kind"] != "video":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "flux vidéo introuvable dans ce domaine")
    if not flow["active"]:
        raise HTTPException(status.HTTP_409_CONFLICT, "flux arrêté : aucun écrivain, rien à regarder")
    try:
        raw = q.r.get(mxl.LIVE_WANT + flow_id)
        current = json.loads(raw) if raw else None
        if current and current.get("path") == path:          # déjà regardé : même lecture (pas de second encodage)
            st = json.loads(q.r.get(mxl.LIVE_STATE + current["session"]) or "{}")
            if st.get("state") in ("starting", "live", None):
                q.r.expire(mxl.LIVE_WANT + flow_id, mxl.LIVE_KEEPALIVE)
                return _live_out(current["session"], st or {"flow_id": flow_id, "state": "starting"})
        others = sum(1 for _ in q.r.scan_iter(f"{mxl.LIVE_WANT}*", count=50))
        if others >= mxl.LIVE_MAX_SESSIONS and not current:
            raise HTTPException(status.HTTP_409_CONFLICT, f"{mxl.LIVE_MAX_SESSIONS} lectures en direct au plus en même temps : "
                                                          "en fermer une (elles s'arrêtent seules 30 s après la fermeture du lecteur)")
        sid = uuid.uuid4().hex
        st = {"flow_id": flow_id, "state": "starting", "error": None, "durations": []}
        q.r.set(mxl.LIVE_STATE + sid, json.dumps(st), ex=3600)
        q.r.set(mxl.LIVE_WANT + flow_id, json.dumps({"session": sid, "path": path, "by": str(admin.user.id)}), ex=mxl.LIVE_KEEPALIVE)
    except redis.RedisError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "file de tâches (Redis) injoignable") from exc
    return _live_out(sid, st)


@router.get("/live/{session_id}", response_model=LiveOut)
def live_status(session_id: str, q: Annotated[TaskQueue, Depends(get_queue)],
                _: Annotated[Principal, Depends(require_capability("mxl.view"))]) -> LiveOut:
    """État d'une lecture en direct (et maintien tant qu'un écran la consulte)."""
    st = _live_state(q, session_id)
    _keepalive(q, session_id, st)
    return _live_out(session_id, st)


@router.delete("/live/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
def stop_live(session_id: str, q: Annotated[TaskQueue, Depends(get_queue)],
              _: Annotated[Principal, Depends(require_capability("mxl.view"))]) -> Response:
    """Ferme le lecteur : la lecture s'arrête (le service d'ingest libère l'encodage et supprime les segments)."""
    st = _live_state(q, session_id)
    try:
        raw = q.r.get(mxl.LIVE_WANT + st.get("flow_id", ""))
        if raw and json.loads(raw).get("session") == session_id:
            q.r.delete(mxl.LIVE_WANT + st["flow_id"])
    except redis.RedisError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "file de tâches (Redis) injoignable") from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _media_admin(db: Session, principal: Principal) -> None:
    """Aperçu MXL en direct (jeton média des balises <video>) : droit « MXL : voir »."""
    if not has_capability(db, principal, "mxl.view"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "droit « MXL : voir » requis")


@router.get("/live/{session_id}/index.m3u8")
def live_playlist(session_id: str, q: Annotated[TaskQueue, Depends(get_queue)],
                  db: Annotated[Session, Depends(get_db)],
                  principal: Annotated[Principal, Depends(media_principal)],
                  access: Annotated[str | None, Query(max_length=128)] = None) -> Response:
    """Liste HLS (fMP4) de la lecture en direct : segments publiés ; ENDLIST quand elle est arrêtée. Jamais en cache."""
    _media_admin(db, principal)
    st = _live_state(q, session_id)
    _keepalive(q, session_id, st)
    text = live.build_playlist(list(st.get("durations") or []), ended=st.get("state") in ("ended", "error"))
    if access:
        suffix = "?access=" + quote(access, safe="")
        text = re.sub(r"^(seg_\d{5}\.m4s)$", lambda m: m.group(1) + suffix, text, flags=re.M)
        text = text.replace(f'URI="{live.INIT}"', f'URI="{live.INIT}{suffix}"')
    return Response(text, media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/live/{session_id}/{name}", response_class=StreamingResponse)
def live_segment(session_id: str, name: str, request: Request, q: Annotated[TaskQueue, Depends(get_queue)],
                  db: Annotated[Session, Depends(get_db)],
                 storage: Annotated[S3Storage, Depends(get_storage)],
                 principal: Annotated[Principal, Depends(media_principal)]) -> StreamingResponse:
    """Segment d'initialisation ou segment publié de la lecture en direct."""
    _media_admin(db, principal)
    st = _live_state(q, session_id)
    if name == live.INIT and st.get("durations"):
        return _stream(request, storage, mxl.live_key(session_id, live.INIT), "video/mp4", db=db)
    m = live.SEGMENT_RE.match(name)
    if m is None or int(m.group(1)) >= len(st.get("durations") or []):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "segment inconnu")
    return _stream(request, storage, mxl.live_key(session_id, name), "video/iso.segment", db=db)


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
                  admin: Annotated[Principal, Depends(require_capability("mxl.manage"))]) -> MxlStatusOut:
    """Change le domaine actif (validé : sous la racine, existant, lisible). Statut « pending » jusqu'à ce que le
    service d'ingest l'applique (quelques secondes, sans redémarrage). Les enregistrements en cours gardent leur domaine."""
    return _change(db, q, admin, body.domain, "mxl_domain_change_requested")


@router.post("/domain/revert", response_model=MxlStatusOut)
def revert_domain(db: Annotated[Session, Depends(get_db)], q: Annotated[TaskQueue, Depends(get_queue)],
                  admin: Annotated[Principal, Depends(require_capability("mxl.manage"))]) -> MxlStatusOut:
    """Revient au domaine précédent (409 s'il n'y en a pas)."""
    prev = mxl.requested(db)["previous"]
    if prev is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "aucun domaine précédent")
    return _change(db, q, admin, prev, "mxl_domain_reverted")


# --- Enregistrement d'un flux depuis la page MXL ---------------------------------------------------------------------
# Réutilise l'ingest existant : démarrer = activer une source MXL pour ce flux (créée au besoin), arrêter = la
# désactiver ; le service d'ingest enregistre, finalise et crée le média (vérifié) comme pour toute source.

class RecordingIn(BaseModel):
    domain: str | None = Field(None, max_length=130, description="domaine du flux (relatif à la racine, « / » : racine) ; "
                                                                "défaut : domaine choisi sur la page MXL. Plusieurs domaines "
                                                                "peuvent être enregistrés en même temps")
    video_flow_id: str = Field(max_length=40)
    audio_flow_id: str | None = Field(None, max_length=40)
    folder_id: uuid.UUID
    max_duration_seconds: int | None = Field(None, description="défaut et maximum : INGEST_MAX_DURATION_SECONDS")
    storage_id: uuid.UUID | None = Field(None, description="écrire le fichier sur ce stockage SMB/NFS (lecture et écriture "
                                                           "confirmées, jamais un stockage de playout), comme un ingest SRT ; "
                                                           "absent : stockage objet de Theia (défaut)")
    storage_subdir: str | None = Field(None, max_length=200, description="sous-dossier du stockage (créé au besoin)")


class MxlRecordingOut(BaseModel):
    source_id: uuid.UUID
    name: str
    domain: str | None = Field(None, description="domaine enregistré (relatif, « » : racine) ; null : suit le domaine choisi "
                                                 "sur la page MXL (enregistrements créés avant les domaines par enregistrement)")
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
    storage_id: uuid.UUID | None = Field(None, description="destination : stockage SMB/NFS ; null : stockage objet de Theia")
    storage_name: str | None = None
    storage_subdir: str | None = None


def _rec_out(db: Session, src: IngestSource) -> MxlRecordingOut:
    rec = db.scalars(select(IngestRecording).where(IngestRecording.source_id == src.id)
                     .order_by(IngestRecording.started_at.desc()).limit(1)).first()
    message = None
    if rec is not None and rec.status == "receiving":
        state = "recording"
    elif rec is not None and rec.status == "finalizing":
        state = "finalizing"
        message = rec.error                                # écriture reportée (stockage non monté…) : nouvel essai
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
    sid = rec.storage_id if rec is not None else src.storage_id     # destination de cet enregistrement (ou prévue)
    sub = rec.storage_subdir if rec is not None else src.storage_subdir
    sto = db.get(Storage, sid) if sid else None
    base = mxl.root() or ""
    dom = cfg.get("domain") or ""
    rel = (dom[len(base):].strip("/") if dom == base or dom.startswith(base + "/") else dom) if cfg.get("pinned") else None
    return MxlRecordingOut(domain=rel, storage_id=sid, storage_name=sto.name if sto else None, storage_subdir=sub,source_id=src.id, name=src.name, video_flow_id=cfg.get("video_flow_id", ""),
                           audio_flow_id=cfg.get("audio_flow_id"), folder_id=src.folder_id, state=state, message=message,
                           recording_id=rec.id if rec else None, started_at=rec.started_at if rec else None,
                           bytes_received=rec.bytes_received if rec else 0,
                           duration_seconds=rec.duration_seconds if rec else None,
                           # identifiant réservé dès le début : exposé seulement une fois le média créé (fichier complet)
                           asset_id=rec.asset_id if rec is not None and rec.status == "completed" else None,
                           live_status=rec.live_status if rec else None)


@router.get("/recordings", response_model=list[MxlRecordingOut])
def list_recordings(db: Annotated[Session, Depends(get_db)], _: Annotated[Principal, Depends(require_capability("mxl.view"))]) -> list[MxlRecordingOut]:
    """Enregistrements MXL (une entrée par flux enregistré) : état, octets, durée, média créé, aperçu en direct."""
    sources = db.scalars(select(IngestSource).where(IngestSource.protocol == "mxl").order_by(IngestSource.updated_at.desc()))
    return [_rec_out(db, s) for s in sources]


@router.post("/recordings", response_model=MxlRecordingOut, status_code=status.HTTP_201_CREATED)
def start_recording(body: RecordingIn, db: Annotated[Session, Depends(get_db)], q: Annotated[TaskQueue, Depends(get_queue)],
                    admin: Annotated[Principal, Depends(require_capability("mxl.manage"))]) -> MxlRecordingOut:
    """Démarre l'enregistrement d'un flux vidéo (et d'un flux audio facultatif, du même domaine) vers un dossier, depuis
    le domaine indiqué (défaut : celui choisi sur la page MXL) ; plusieurs domaines peuvent être enregistrés en même
    temps. Une seule demande à la fois par flux (409 si déjà en cours ou demandée : doubles clics, deux écrans)."""
    from mam.api.ingest_routes import _commit_unique, _limits, _target_folder, _target_storage, _validate_config
    base = mxl.root()
    if not base:
        raise HTTPException(status.HTTP_409_CONFLICT, "MXL non configuré sur ce serveur")
    video = mxl._uuid(body.video_flow_id)
    audio = mxl._uuid(body.audio_flow_id) if body.audio_flow_id else None
    if video is None:
        raise field_error(["video_flow_id"], "identifiant (UUID) du flux vidéo attendu")
    if body.audio_flow_id and audio is None:
        raise field_error(["audio_flow_id"], "identifiant (UUID) du flux audio attendu")
    rel = mxl.requested(db)["domain"] if body.domain is None else body.domain.strip().strip("/")   # « / » : la racine
    try:
        path = mxl.domain_path(rel)
    except ValueError as exc:
        raise field_error(["domain"], str(exc)) from exc
    where = f"le domaine « {rel or 'racine'} »"
    flows = {f["id"]: f for f in mxl.discover(path)["flows"]}
    if flows.get(video, {}).get("kind") != "video":
        raise field_error(["video_flow_id"], f"flux vidéo introuvable dans {where}")
    if audio and flows.get(audio, {}).get("kind") != "audio":
        raise field_error(["audio_flow_id"], f"flux audio introuvable dans {where} (vidéo et audio d'un même domaine)")
    folder = _target_folder(db, body.folder_id, admin)
    duration, _ = _limits(body.max_duration_seconds, None)
    storage_id, subdir = _target_storage(db, body.storage_id, body.storage_subdir)   # mêmes règles qu'un ingest SRT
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
        cfg = _validate_config(db, "mxl", {"domain": path, "pinned": True, "video_flow_id": video, "audio_flow_id": audio}, None)
        if existing:                                   # même flux déjà enregistré auparavant : source réutilisée
            src = existing[0]
            src.config, src.folder_id, src.max_duration_seconds = cfg.config, folder.id, duration
            src.storage_id, src.storage_subdir = storage_id, subdir    # destination choisie à chaque démarrage
            src.enabled, src.state, src.state_message = True, "starting", None
            src.revision = IngestSource.revision + 1
        else:
            label = "".join(c for c in flows[video]["label"] if c.isalnum() or c in " -_")[:60].strip() or "flux"
            src = IngestSource(name=f"MXL {label} {video[:8]}", protocol="mxl", folder_id=folder.id, enabled=True,
                               listen_port=None, config=cfg.config, max_duration_seconds=duration,
                               storage_id=storage_id, storage_subdir=subdir, created_by=admin.user.id)
            db.add(src)
        _commit_unique(db)
        db.refresh(src)
    finally:
        try:
            q.r.delete(lock)
        except redis.RedisError:
            pass
    audit_event(db, "mxl_recording_started", user_id=str(admin.user.id), target_type="ingest_source",
                target_id=str(src.id), domain=rel or "racine", video_flow_id=video, audio_flow_id=audio, folder_id=str(folder.id),
                storage_id=str(storage_id) if storage_id else None, storage_subdir=subdir)
    return _rec_out(db, src)


@router.post("/recordings/{source_id}/stop", response_model=MxlRecordingOut)
def stop_recording(source_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                   admin: Annotated[Principal, Depends(require_capability("mxl.manage"))]) -> MxlRecordingOut:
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
