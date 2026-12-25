"""État des traitements pour la page Activité : workers, files de tâches, places FFmpeg, services auxiliaires.

Lu dans Redis seulement (battements de cœur `mam:worker:*` écrits par mam.runner, files `mam:q:*`) : aucune requête
PostgreSQL, aucun nom d'hôte, aucune configuration ni erreur brute exposés.
"""
import json
import logging
import time
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from mam.api import ingest_routes, storage_routes
from mam.api.settings_routes import AccelStateOut, _accel_state
from mam.api.deps import require_capability
from mam.auth import Principal
from mam.config import get_settings
from mam.ffmpeg_slots import ABSOLUTE_MAX, KEY as SLOTS_KEY   # places occupées, score = échéance
from mam.metrics import SERVICE_QUEUES
from mam.queue import TaskQueue, get_queue
from mam.runner import WORKER_KEY_PREFIX

log = logging.getLogger("mam.api.system")
router = APIRouter(prefix="/system", tags=["santé"])

LATE_AFTER_SECONDS = 45          # 3 battements manqués (un toutes les 15 s)


class QueueOut(BaseModel):
    name: str = Field(description="file Redis : index, derive, derive-live, search")
    pending: int = Field(description="tâches en attente")
    processing: int = Field(description="tâches en cours")
    failed: int = Field(description="tâches abandonnées après les tentatives (liste des échecs)")
    failed_recent: int = Field(description="tâches abandonnées depuis moins de 24 h : seules signalées sur la page "
                                           "Activité (l'historique plus ancien reste dans Redis et Grafana)")
    stale: int = Field(description="tâches en cours dont l'échéance est dépassée : worker arrêté ou bloqué")
    oldest_processing_seconds: float = Field(description="ancienneté de la plus vieille tâche en cours")


class WorkerOut(BaseModel):
    service: Literal["indexer", "transcoder", "search-sync"]
    state: Literal["ok", "late", "down"] = Field(description="ok : signal récent ; late : aucun signal depuis plus "
                                                             f"de {LATE_AFTER_SECONDS} s ; down : aucune instance")
    instances: int = Field(description="instances (conteneurs ou réplicas) qui ont donné signe de vie")
    threads: int = Field(description="fils de traitement au total (traitements simultanés possibles)")
    busy: int = Field(description="fils occupés par une tâche")
    last_seen_seconds: float | None = Field(description="secondes depuis le dernier signal (None : jamais vu)")
    queues: list[QueueOut]


class AuxServiceOut(BaseModel):
    service: Literal["ingest", "storage-mounter", "workflow", "mos-gateway"]
    online: bool


class NewsroomOut(BaseModel):
    """Rédaction reliée par MOS (sans adresse)."""
    id: str
    connected: bool
    pending: int = Field(description="messages en attente d'envoi")
    last_seen_seconds: float | None
    error: bool = Field(description="dernier échange refusé ou impossible (détail dans Paramètres)")


class FfmpegOut(BaseModel):
    active: int = Field(description="conteneurs FFmpeg en cours (places occupées)")
    limit: int = Field(description="limite configurée (FFMPEG_MAX_CONTAINERS, places GPU en plus)")
    absolute_max: int = Field(ABSOLUTE_MAX, description="maximum absolu : 24 par serveur FFmpeg")
    accel: "AccelStateOut | None" = Field(None, description="accélérations GPU (OpenCL, NVENC) et CPU par conteneur, "
                                                             "publiés par le transcoder")


class WorkersOut(BaseModel):
    workers: list[WorkerOut]
    services: list[AuxServiceOut]
    newsrooms: list[NewsroomOut] = Field([], description="rédactions reliées par MOS ; vide si le lien n'est pas activé")
    ffmpeg: FfmpegOut
    checked_at: datetime


def _beats(queue: TaskQueue) -> dict[str, list[dict]]:
    """Battements de cœur par service (clés expirées absentes d'office)."""
    keys = list(queue.r.scan_iter(f"{WORKER_KEY_PREFIX}*", count=200))
    out: dict[str, list[dict]] = {}
    for raw in (queue.r.mget(keys) if keys else []):
        try:
            beat = json.loads(raw)
            out.setdefault(beat["service"], []).append(beat)
        except (TypeError, ValueError, KeyError):
            continue   # clé expirée entre SCAN et MGET, ou contenu inattendu
    return out


def worker_state(last_seen: float | None) -> str:
    if last_seen is None:
        return "down"
    return "ok" if last_seen <= LATE_AFTER_SECONDS else "late"



def _workflow_online(queue) -> bool:
    from mam.workflows.engine import HEARTBEAT_KEY, HEARTBEAT_SECONDS
    try:
        beat = queue.r.get(HEARTBEAT_KEY)
    except Exception:
        return False
    return bool(beat) and time.time() - float(beat) < HEARTBEAT_SECONDS * 4

@router.get("/workers", response_model=WorkersOut, responses={503: {"description": "file de tâches (Redis) injoignable"}})
def workers_status(queue: Annotated[TaskQueue, Depends(get_queue)],
                   _: Annotated[Principal, Depends(require_capability("activity.view"))]) -> WorkersOut:
    """État des workers d'indexation, de transcodage et de synchronisation de la recherche, de leurs files, des places
    FFmpeg et des services d'ingest et de montage."""
    now = time.time()
    try:
        beats = _beats(queue)
        workers = []
        for service, names in SERVICE_QUEUES.items():
            mine = beats.get(service, [])
            last = max((b.get("beat_at", 0) for b in mine), default=None)
            last_seen = round(max(0.0, now - last), 1) if last else None
            workers.append(WorkerOut(
                service=service, state=worker_state(last_seen), instances=len(mine),
                threads=sum(int(b.get("threads", 0)) for b in mine), busy=sum(int(b.get("busy", 0)) for b in mine),
                last_seen_seconds=last_seen,
                queues=[QueueOut(name=n, **queue.overview(n, now)) for n in names]))
        active = int(queue.r.zcount(SLOTS_KEY, now, "+inf"))
    except Exception as exc:
        log.warning("état des workers indisponible : file de tâches (Redis) injoignable",
                    extra={"event": "workers_status_unavailable", "action": "vérifier le service Redis",
                           "error": repr(exc)[:300]})
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "état des workers indisponible : la file de tâches (Redis) ne répond pas") from None
    services = [AuxServiceOut(service="ingest", online=ingest_routes.service_online(queue)),
                AuxServiceOut(service="storage-mounter", online=storage_routes.service_online(queue)),
                AuxServiceOut(service="workflow", online=_workflow_online(queue))]
    from mam import mos_gateway
    from mam.api.mos_routes import ncs_states
    link = mos_gateway.read_status(queue.r)
    if link and link.get("enabled"):
        services.append(AuxServiceOut(service="mos-gateway", online=mos_gateway.online(link)))
    newsrooms = [NewsroomOut(**n.model_dump(exclude={"error"}), error=bool(n.error)) for n in (ncs_states(link) if link and link.get("enabled") else [])]
    s = get_settings()
    limit = max(1, min(ABSOLUTE_MAX * s.ffmpeg_nodes, s.ffmpeg_max_jobs))
    return WorkersOut(workers=workers, services=services, newsrooms=newsrooms, ffmpeg=FfmpegOut(active=active, limit=limit, absolute_max=ABSOLUTE_MAX * s.ffmpeg_nodes, accel=_accel_state(queue)),
                      checked_at=datetime.now(timezone.utc))
