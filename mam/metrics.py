"""Métriques Prometheus de Theia (bibliothèque prometheus_client).

Deux familles :
- **compteurs de processus** (chaque service, sur son propre port `METRICS_PORT`) : tâches traitées par
  file et par issue, durées, jobs FFmpeg par type de dérivé, scans de stockage, ingest, requêtes HTTP ;
- **état partagé** (exposé par l'API seulement, `StateCollector`) : longueur des files Redis, tâches
  bloquées, places FFmpeg, médias et dérivés par statut, retards (âge du plus ancien en attente),
  enregistrements, stockages. Lu dans Redis et PostgreSQL au plus toutes les `METRICS_STATE_TTL` s, avec
  un délai court ; une source injoignable donne `mam_state_source_up{source} 0` au lieu d'une erreur.
  Plusieurs réplicas d'API exposent les mêmes valeurs : les tableaux de bord prennent `max`.
- **indicateurs de la médiathèque** (`mam_catalog_*`, mam.catalog_metrics, API seulement) : médias par type,
  codec, format, résolution, durée, volume et créations quotidiennes ; recalculés au plus toutes les
  `METRICS_CATALOG_TTL` s (300), sans effet sur les autres métriques en cas d'échec.

Aucun identifiant de média, chemin ou nom d'utilisateur en étiquette (cardinalité bornée, rien de
sensible) ; le nom d'un stockage réseau (choisi par un administrateur) est la seule étiquette libre.
Le port des métriques n'est pas publié par les Services applicatifs : seul Prometheus le lit.
"""
import logging
import os
import threading
import time
from datetime import datetime, timezone

from prometheus_client import REGISTRY, Counter, Gauge, Histogram, start_http_server
from prometheus_client.core import GaugeMetricFamily

log = logging.getLogger("mam.metrics")

QUEUES = ("index", "derive", "derive-live", "search")
DURATION_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1800, 3600, 7200, 14400)
HTTP_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)

# multiprocess_mode : sans effet en processus unique ; avec plusieurs processus (API : PROMETHEUS_MULTIPROC_DIR),
# valeurs des processus vivants additionnées (« livesum ») ou leur maximum (« max »).
BUILD_INFO = Gauge("mam_build_info", "Service Theia démarré (1), avec son nom", ["service"], multiprocess_mode="max")

# --- Files de tâches et workers --------------------------------------------------------------------
TASKS = Counter("mam_tasks_total", "Tâches terminées par file, type et issue (done, retry, abandoned)",
                ["queue", "type", "outcome"])
TASK_DURATION = Histogram("mam_task_duration_seconds", "Durée de traitement d'une tâche", ["queue", "type"],
                          buckets=DURATION_BUCKETS)
TASKS_IN_PROGRESS = Gauge("mam_tasks_in_progress", "Tâches en cours de traitement dans ce processus", ["queue"],
                          multiprocess_mode="livesum")

# --- Workflows (service workflow) ------------------------------------------------------------------
WORKFLOW_STEPS = Counter("mam_workflow_steps_total", "Étapes de workflow par brique et issue (succeeded, postponed, "
                         "retry, failed)", ["brick", "outcome"])
WORKFLOW_STEP_DURATION = Histogram("mam_workflow_step_duration_seconds", "Durée d'exécution d'une brique (hors attentes)",
                                   ["brick"], buckets=DURATION_BUCKETS)
WORKFLOW_RUNS = Counter("mam_workflow_runs_finished_total", "Jobs de workflow terminés par issue (succeeded, failed)",
                        ["outcome"])

# --- FFmpeg et dérivés -----------------------------------------------------------------------------
FFMPEG_JOBS = Counter("mam_ffmpeg_jobs_total", "Jobs FFmpeg terminés par type de dérivé et issue "
                      "(success, failed, timeout, error)", ["kind", "outcome"])
FFMPEG_DURATION = Histogram("mam_ffmpeg_job_duration_seconds", "Durée d'un job FFmpeg", ["kind"], buckets=DURATION_BUCKETS)
FFMPEG_RUNNING = Gauge("mam_ffmpeg_jobs_running", "Jobs FFmpeg en cours dans ce processus", ["kind"], multiprocess_mode="livesum")
# Carte graphique du nœud, lue par le lanceur (mam.launcher.gpu_watch) et publiée par le transcoder du même nœud
GPU = {key: Gauge(f"mam_gpu_{name}", text, ["node", "gpu", "model"], multiprocess_mode="livemax") for key, name, text in (
    ("utilization", "utilization_ratio", "Part du temps où la carte calcule (0 à 1)"),
    ("encoder", "encoder_ratio", "Usage de l'encodeur vidéo de la carte (0 à 1)"),
    ("decoder", "decoder_ratio", "Usage du décodeur vidéo de la carte (0 à 1)"),
    ("memory_used", "memory_used_bytes", "Mémoire de la carte utilisée"),
    ("memory_total", "memory_total_bytes", "Mémoire de la carte"),
    ("temperature", "temperature_celsius", "Température de la carte"),
    ("power", "power_watts", "Puissance consommée (absente si la carte ne la donne pas)"))}
# Travaux média des workflows (service transcoder, nœud media) : type = travail, ou traitement pour « op »
WORKFLOW_MEDIA_KINDS = ("transcode", "qc", "copy", "deposit", "stat", "purge", "purge_files", "script", "script_test", "analyze", "transcribe",
                        "rewrap", "timecode", "convert", "overlay", "slate", "pse", "loudness", "subtitles", "scenes",
                        "conform", "checksum", "sidecar", "audiomap", "upscale", "downscale", "deliver", "archive", "restore", "restore_part", "unarchive", "ocr",
                        "tams_send", "tams_import", "compare", "master", "assemble")
WORKFLOW_MEDIA = Counter("mam_workflow_media_finished_total", "Travaux média des workflows terminés par type et issue "
                         "(done, failed, retry, cancelled)", ["kind", "outcome"])
WORKFLOW_MEDIA_PHASES = ("wait", "ffmpeg", "other")
WORKFLOW_MEDIA_TIME = Counter("mam_workflow_media_time_seconds_total", "Temps des travaux média de workflow : attente d'une place "
                              "(wait), conteneur au travail (ffmpeg), copies et préparation (other)", ["kind", "phase"])
WORKFLOW_MEDIA_DURATION = Histogram("mam_workflow_media_duration_seconds", "Durée d'un travail média de workflow", ["kind"],
                                    buckets=DURATION_BUCKETS)
WORKFLOW_MEDIA_RUNNING = Gauge("mam_workflow_media_running", "Travaux média de workflow en cours dans ce processus",
                               ["kind"], multiprocess_mode="livesum")
DERIVATIVE_BYTES = Counter("mam_derivative_output_bytes_total", "Octets de dérivés produits (prêts)", ["kind"])
LIVE_SEGMENTS = Counter("mam_live_segments_published_total", "Segments du proxy en direct publiés")
FFPROBE_DURATION = Histogram("mam_ffprobe_duration_seconds", "Durée d'une lecture ffprobe (indexation)",
                             buckets=DURATION_BUCKETS)

# --- Stockages réseau ------------------------------------------------------------------------------
SCANS = Counter("mam_storage_scans_total", "Scans de stockage terminés (completed, failed)", ["outcome"])
SCAN_DURATION = Histogram("mam_storage_scan_duration_seconds", "Durée d'un scan de stockage", buckets=DURATION_BUCKETS)
SCAN_FILES = Counter("mam_storage_scan_files_total", "Fichiers vus par les scans, par résultat "
                     "(seen, added, updated, missing, restored, skipped)", ["result"])

# --- Ingest ----------------------------------------------------------------------------------------
INGEST_RECORDINGS = Counter("mam_ingest_recordings_total", "Réceptions terminées par protocole et raison de fin",
                            ["protocol", "end_reason"])
INGEST_BYTES = Counter("mam_ingest_received_bytes_total", "Octets reçus par les ingests", ["protocol"])
INGEST_RECEIVING = Gauge("mam_ingest_receiving", "Réceptions en cours dans le service d'ingest", multiprocess_mode="livesum")
INGEST_FINALIZE = Counter("mam_ingest_finalize_total", "Finalisations (completed, retry, failed)", ["outcome"])

# --- API HTTP --------------------------------------------------------------------------------------
HTTP_REQUESTS = Counter("mam_http_requests_total", "Requêtes HTTP par méthode, route (modèle) et code",
                        ["method", "route", "status"])
HTTP_DURATION = Histogram("mam_http_request_duration_seconds", "Durée des requêtes HTTP", ["method", "route"],
                          buckets=HTTP_BUCKETS)
HTTP_IN_FLIGHT = Gauge("mam_http_requests_in_flight", "Requêtes HTTP en cours", multiprocess_mode="livesum")

_server_started = False
_lock = threading.Lock()

# Combinaisons d'étiquettes connues, publiées à 0 dès le démarrage de chaque service : un compteur à étiquettes
# n'existe sinon qu'après son premier événement, et les tableaux de bord affichaient « No data » (lu comme une panne)
# au lieu de 0 tant que rien ne s'était produit.
TASK_TYPES = {"index": ("index",), "derive": ("thumbnail", "proxy", "pivot", "live", "waveform"), "derive-live": ("live",), "search": ("sync",)}
SERVICE_QUEUES = {"indexer": ("index",), "transcoder": ("derive", "derive-live"), "search-sync": ("search",)}
FFMPEG_KINDS = ("thumbnail", "proxy", "pivot", "live", "proxy_reuse", "waveform")


def prime(service: str) -> None:
    """Crée à 0 les séries attendues pour ce service (aucun effet sur les valeurs déjà comptées)."""
    for queue in SERVICE_QUEUES.get(service, ()):
        TASKS_IN_PROGRESS.labels(queue)
        for task_type in TASK_TYPES[queue]:
            for outcome in ("done", "retry", "abandoned"):
                TASKS.labels(queue, task_type, outcome)
    if service == "transcoder":
        for kind in FFMPEG_KINDS:
            FFMPEG_RUNNING.labels(kind)
            DERIVATIVE_BYTES.labels(kind)
            for outcome in ("success", "failed", "timeout", "error"):
                FFMPEG_JOBS.labels(kind, outcome)
        for kind in WORKFLOW_MEDIA_KINDS:
            WORKFLOW_MEDIA_RUNNING.labels(kind)
            for outcome in ("done", "failed", "retry", "cancelled"):
                WORKFLOW_MEDIA.labels(kind, outcome)
            for phase in WORKFLOW_MEDIA_PHASES:
                WORKFLOW_MEDIA_TIME.labels(kind, phase)
    if service == "indexer":                       # le scanner des stockages tourne dans l'indexer
        for outcome in ("completed", "failed", "cancelled"):
            SCANS.labels(outcome)
        for result in ("seen", "added", "updated", "missing", "restored", "skipped", "pending"):
            SCAN_FILES.labels(result)
    if service == "workflow":
        for outcome in ("succeeded", "failed"):
            WORKFLOW_RUNS.labels(outcome)
    if service == "ingest":
        INGEST_BYTES.labels("srt")
        INGEST_BYTES.labels("rtmp")
        for outcome in ("completed", "retry", "failed"):
            INGEST_FINALIZE.labels(outcome)


def start_metrics_server(service: str, port: int | None = None) -> int | None:
    """Démarre le serveur /metrics de ce processus sur METRICS_PORT (0 ou absent : désactivé). Une fois.

    Plusieurs processus (API lancée avec plusieurs workers : PROMETHEUS_MULTIPROC_DIR défini) : chaque processus
    écrit ses valeurs dans ce dossier partagé ; le premier qui obtient le port sert /metrics pour tous (agrégation
    MultiProcessCollector, état partagé compris), les autres ne servent rien (port déjà pris)."""
    global _server_started
    port = int(os.environ.get("METRICS_PORT", "0") or 0) if port is None else port
    BUILD_INFO.labels(service).set(1)
    prime(service)
    with _lock:
        if _server_started or port <= 0:
            return None
        addr = os.environ.get("METRICS_ADDR", "0.0.0.0")
        if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
            from prometheus_client import CollectorRegistry, multiprocess
            registry = CollectorRegistry()
            multiprocess.MultiProcessCollector(registry)
            if _state_collector is not None:
                registry.register(_state_collector)
            try:
                start_http_server(port, addr=addr, registry=registry)
            except OSError:                    # un autre processus de ce service sert déjà /metrics pour tous
                _server_started = True
                return None
        else:
            start_http_server(port, addr=addr)
        _server_started = True
    log.info("métriques Prometheus exposées", extra={"port": port})
    return port


def _age(dt: datetime | None, now: float) -> float:
    if dt is None:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, now - dt.timestamp())


class StateCollector:
    """État partagé de Theia (files Redis, PostgreSQL), calculé à la demande et mis en cache."""

    def __init__(self, session_factory, redis_client, ttl: float | None = None, visibility_timeout: int = 900,
                 clock=time.time):
        self.session_factory = session_factory
        self.r = redis_client
        self.ttl = float(os.environ.get("METRICS_STATE_TTL", "15")) if ttl is None else ttl
        self.visibility_timeout = visibility_timeout
        self.clock = clock
        self.catalog_ttl = float(os.environ.get("METRICS_CATALOG_TTL", "300"))
        self._catalog: tuple[float, list] | None = None
        self._cache: tuple[float, list] | None = None
        self._lock = threading.Lock()

    def describe(self):
        return []                          # pas de description statique : évite un calcul à l'enregistrement

    def collect(self):
        with self._lock:
            now = self.clock()
            if self._cache is None or now - self._cache[0] >= self.ttl:
                self._cache = (now, self._compute(now))
            return list(self._cache[1])

    # -- calcul ------------------------------------------------------------------------------------
    def _compute(self, now: float) -> list:
        up = GaugeMetricFamily("mam_state_source_up", "Source de l'état partagé joignable (redis, postgres)", labels=["source"])
        out = [up]
        try:
            out += self._redis(now)
            up.add_metric(["redis"], 1)
        except Exception:
            log.warning("métriques d'état incomplètes : Redis injoignable (files et places FFmpeg non mesurées)", exc_info=True, extra={"event": "metrics_redis_unreachable", "action": "si le message se répète : vérifier le service Redis"})
            up.add_metric(["redis"], 0)
        try:
            from mam import mxl_metrics
            out += mxl_metrics.collect(self.r, now)
        except Exception:
            log.warning("indicateurs MXL non calculés (domaines illisibles ou Redis injoignable)", exc_info=True,
                        extra={"event": "metrics_mxl_failed", "action": "si le message se répète : vérifier la page MXL et Redis"})
        try:
            out += self._postgres(now)
            up.add_metric(["postgres"], 1)
        except Exception:
            log.warning("métriques d'état incomplètes : PostgreSQL injoignable (médias, dérivés et ingests non mesurés)", exc_info=True, extra={"event": "metrics_postgres_unreachable", "action": "si le message se répète : vérifier le service PostgreSQL"})
            up.add_metric(["postgres"], 0)
            if self._catalog is not None:          # base injoignable : derniers indicateurs de la médiathèque
                out += self._catalog[1]
        return out

    def _catalog_metrics(self, db, now: float) -> list:
        """Indicateurs de la médiathèque, dans la session du collecteur (aucune connexion de plus), recalculés au
        plus toutes les catalog_ttl secondes ; en cas d'échec, dernières valeurs conservées."""
        if self._catalog is not None and now - self._catalog[0] < self.catalog_ttl:
            return self._catalog[1]
        from sqlalchemy import text

        from mam import catalog_metrics
        try:
            if db.bind.dialect.name == "postgresql":
                db.execute(text("SET LOCAL statement_timeout = 10000"))
            metrics = catalog_metrics.collect(db, now)
        except Exception:
            log.warning("indicateurs de la médiathèque non calculés (PostgreSQL lent ou erreur) : dernières valeurs "
                        "conservées si elles existent", exc_info=True,
                        extra={"event": "metrics_catalog_failed", "action": "si le message se répète : vérifier PostgreSQL"})
            return self._catalog[1] if self._catalog is not None else []
        self._catalog = (now, metrics)
        return metrics

    def _redis(self, now: float) -> list:
        tasks = GaugeMetricFamily("mam_queue_tasks", "Tâches par file et état (pending, processing, failed)",
                                  labels=["queue", "state"])
        stale = GaugeMetricFamily("mam_queue_stale_tasks", "Tâches en cours dont l'échéance de visibilité est "
                                  "dépassée (worker arrêté ou bloqué)", labels=["queue"])
        oldest = GaugeMetricFamily("mam_queue_oldest_processing_seconds", "Ancienneté de la plus vieille tâche en cours "
                                   "(depuis sa prise ou son dernier renouvellement)", labels=["queue"])
        pipe = self.r.pipeline()
        for q in QUEUES:
            base = f"mam:q:{q}"
            pipe.llen(base)
            pipe.llen(f"{base}:processing")
            pipe.llen(f"{base}:failed")
            pipe.hvals(f"{base}:deadlines")
            pipe.llen(f"{base}:low")
        res = pipe.execute()
        for i, q in enumerate(QUEUES):
            pending, processing, failed, deadlines, low = res[5 * i:5 * i + 5]
            tasks.add_metric([q, "pending"], pending + low)
            tasks.add_metric([q, "processing"], processing)
            tasks.add_metric([q, "failed"], failed)
            values = [float(d) for d in deadlines]
            stale.add_metric([q], sum(1 for d in values if d < now))
            oldest.add_metric([q], max([now - (d - self.visibility_timeout) for d in values] or [0.0]))
        slots = GaugeMetricFamily("mam_ffmpeg_slots_active", "Places FFmpeg occupées (limite globale partagée, Docker)")
        slots.add_metric([], self.r.zcount("mam:ffmpeg:slots", now, "+inf"))
        beat = self.r.get("mam:ingest:heartbeat")
        hb = GaugeMetricFamily("mam_ingest_heartbeat_age_seconds", "Âge du dernier battement de cœur du service d'ingest "
                               "(absent : service non déployé)")
        if beat:
            hb.add_metric([], max(0.0, now - float(beat)))
        return [tasks, stale, oldest, slots, hb, *self._newsrooms(now)]

    def _newsrooms(self, now: float) -> list:
        """Lien MOS avec les rédactions (mam.mos_gateway) ; non activé : mesures décrites, sans valeur."""
        from mam import mos_gateway
        state = mos_gateway.read_status(self.r)
        beat = GaugeMetricFamily("mam_mos_heartbeat_age_seconds", "Âge du dernier signal de la passerelle MOS (absent : lien non activé)")
        up = GaugeMetricFamily("mam_mos_connected", "Rédaction reliée par MOS (1) ou non (0)", labels=["ncs"])
        waiting = GaugeMetricFamily("mam_mos_pending_messages", "Messages MOS en attente d'envoi, par rédaction", labels=["ncs"])
        seen = GaugeMetricFamily("mam_mos_last_exchange_age_seconds", "Âge du dernier échange avec la rédaction", labels=["ncs"])
        if state and state.get("enabled"):
            beat.add_metric([], max(0.0, now - state["at"]))
            for n in state["ncs"]:
                up.add_metric([n["id"]], int(n["open"] > 0 and mos_gateway.online(state)))
                waiting.add_metric([n["id"]], n["pending"])
                last = max((x for x in (n.get("in"), n.get("out")) if x), default=None)
                if last:
                    seen.add_metric([n["id"]], max(0.0, now - last))
        return [beat, up, waiting, seen]

    def _postgres(self, now: float) -> list:
        from sqlalchemy import func, select, text

        from mam.models import (Asset, AssetStatus, Derivative, DerivativeStatus, IngestRecording, SearchOutbox,
                                Storage, StorageScan)
        with self.session_factory() as db:
            if db.bind.dialect.name == "postgresql":
                db.execute(text("SET LOCAL statement_timeout = 3000"))
            assets = GaugeMetricFamily("mam_assets", "Médias par statut", labels=["status"])
            for status, n in db.execute(select(Asset.status, func.count()).group_by(Asset.status)):
                assets.add_metric([status.value], n)
            missing = GaugeMetricFamily("mam_assets_missing_from_storage", "Médias absents de leur stockage au dernier scan")
            missing.add_metric([], db.scalar(select(func.count()).where(Asset.missing_since.is_not(None))) or 0)
            waiting = GaugeMetricFamily("mam_asset_oldest_unindexed_seconds", "Âge du plus ancien média en attente ou en "
                                        "cours d'indexation (depuis sa dernière modification)")
            oldest_asset = db.scalar(select(func.min(Asset.updated_at)).where(Asset.status.in_((AssetStatus.PENDING, AssetStatus.PROCESSING))))
            waiting.add_metric([], _age(oldest_asset, now))

            # Jobs retirés de la page Jobs (removed_at) exclus, et 0 publié pour chaque type × statut : supprimer le
            # dernier job en échec fait retomber la série à 0 au lieu de la figer (ou de la faire disparaître).
            from mam.models import DerivativeKind
            derivs = GaugeMetricFamily("mam_derivatives", "Dérivés par type et statut (hors jobs retirés de la page "
                                       "Jobs)", labels=["kind", "status"])
            dcounts = {(k.value, st.value): 0 for k in DerivativeKind for st in DerivativeStatus}
            for kind, status, n in db.execute(select(Derivative.kind, Derivative.status, func.count())
                                              .where(Derivative.removed_at.is_(None))
                                              .group_by(Derivative.kind, Derivative.status)):
                dcounts[(kind.value, status.value)] = n
            for (kind, status), n in dcounts.items():
                derivs.add_metric([kind, status], n)
            dwait = GaugeMetricFamily("mam_derivative_oldest_pending_seconds", "Âge du plus ancien dérivé en attente ou en "
                                      "cours, par type", labels=["kind"])
            ages = {k.value: 0.0 for k in DerivativeKind}                 # 0 : rien en attente pour ce type
            for kind, oldest in db.execute(select(Derivative.kind, func.min(Derivative.updated_at))
                                           .where(Derivative.status.in_((DerivativeStatus.PENDING, DerivativeStatus.PROCESSING)),
                                                  Derivative.removed_at.is_(None))
                                           .group_by(Derivative.kind)):
                ages[kind.value] = _age(oldest, now)
            for kind, age in ages.items():
                dwait.add_metric([kind], age)

            recs = GaugeMetricFamily("mam_ingest_recordings", "Enregistrements d'ingest par statut", labels=["status"])
            for status, n in db.execute(select(IngestRecording.status, func.count()).group_by(IngestRecording.status)):
                recs.add_metric([status], n)
            lives = GaugeMetricFamily("mam_live_proxies", "Proxys en direct par état", labels=["status"])
            for status, n in db.execute(select(IngestRecording.live_status, func.count())
                                        .where(IngestRecording.live_status.is_not(None))
                                        .group_by(IngestRecording.live_status)):
                lives.add_metric([status], n)

            storages = GaugeMetricFamily("mam_storages", "Stockages réseau par état de montage", labels=["state"])
            counts = {"mounted": 0, "unmounted": 0, "error": 0}          # 0 publié pour chaque état (pas de « No data »)
            counts.update(dict(db.execute(select(Storage.state, func.count()).group_by(Storage.state)).all()))
            for state, n in counts.items():
                storages.add_metric([state], n)
            last_scan = GaugeMetricFamily("mam_storage_last_scan_age_seconds", "Âge du dernier scan terminé, par stockage "
                                          "actif", labels=["storage"])
            for name, at in db.execute(select(Storage.name, Storage.last_scan_at).where(Storage.enabled.is_(True))):
                if at is not None:
                    last_scan.add_metric([name], _age(at, now))
            scans = GaugeMetricFamily("mam_storage_scans", "Scans en attente ou en cours", labels=["status"])
            running = {"pending": 0, "running": 0}
            running.update(dict(db.execute(select(StorageScan.status, func.count())
                                           .where(StorageScan.status.in_(("pending", "running"))).group_by(StorageScan.status)).all()))
            for status, n in running.items():
                scans.add_metric([status], n)

            outbox = GaugeMetricFamily("mam_search_outbox_pending", "Changements à synchroniser vers Elasticsearch")
            outbox.add_metric([], db.scalar(select(func.count()).select_from(SearchOutbox)) or 0)
            outbox_age = GaugeMetricFamily("mam_search_outbox_oldest_seconds", "Âge du plus ancien changement non synchronisé")
            outbox_age.add_metric([], _age(db.scalar(select(func.min(SearchOutbox.created_at))), now))
            from mam import object_quota
            from mam.config import get_settings
            obj_used = GaugeMetricFamily("mam_object_storage_used_bytes", "Espace occupé par les médias dans le stockage "
                                         "objet (originaux, versions, dérivés ; tailles enregistrées en base)")
            obj_used.add_metric([], object_quota.used_bytes(db))
            obj_limit = GaugeMetricFamily("mam_object_storage_limit_bytes", "Limite d'espace des médias (MINIO_MAX_SIZE ; "
                                          "0 : sans limite)")
            obj_limit.add_metric([], get_settings().minio_max_bytes)
            workflows = self._workflow_metrics(db, now) + self._backup_metrics(db, now) + self._antenna_metrics(db, now)
            catalog = self._catalog_metrics(db, now)          # en dernier : un échec n'affecte pas les mesures ci-dessus
        return [assets, missing, waiting, derivs, dwait, recs, lives, storages, last_scan, scans, outbox, outbox_age,
                obj_used, obj_limit, *workflows, *catalog]

    def _workflow_metrics(self, db, now: float) -> list:
        """Workflows : jobs par statut, étapes actives par brique et état, travaux média, attente du moteur. Un échec
        (tables absentes…) ne retire que ces mesures."""
        from sqlalchemy import func, select

        from mam.models import Workflow, WorkflowMediaJob, WorkflowRun, WorkflowStep
        try:
            with db.begin_nested():
                defs = GaugeMetricFamily("mam_workflows", "Workflows par état (enabled, disabled)", labels=["state"])
                wf = {"enabled": 0, "disabled": 0}
                for enabled, n in db.execute(select(Workflow.enabled, func.count()).group_by(Workflow.enabled)):
                    wf["enabled" if enabled else "disabled"] = n
                for state, n in wf.items():
                    defs.add_metric([state], n)
                runs = GaugeMetricFamily("mam_workflow_runs", "Jobs de workflow par statut", labels=["status"])
                rc = {s: 0 for s in ("pending", "running", "succeeded", "failed", "cancelled")}
                rc.update(dict(db.execute(select(WorkflowRun.status, func.count()).group_by(WorkflowRun.status)).all()))
                for st, n in rc.items():
                    runs.add_metric([st], n)
                steps = GaugeMetricFamily("mam_workflow_steps_active", "Étapes actives par brique et état "
                                          "(ready, joining, running, on_hold)", labels=["brick", "state"])
                for brick, st, n in db.execute(select(WorkflowStep.brick, WorkflowStep.status, func.count())
                                               .where(WorkflowStep.status.in_(("ready", "joining", "running", "on_hold")))
                                               .group_by(WorkflowStep.brick, WorkflowStep.status)):
                    steps.add_metric([brick[:40], st], n)
                jobs = GaugeMetricFamily("mam_workflow_media_jobs", "Travaux média des workflows (nœud media) par type et "
                                         "statut", labels=["kind", "status"])
                # « op » : nom du traitement (rewrap, overlay, upscale…), comme les compteurs du transcoder.
                counts: dict = {}
                for kind, op, st, n in db.execute(
                        select(WorkflowMediaJob.kind, WorkflowMediaJob.params["op"].as_string().label("op"), WorkflowMediaJob.status,
                               func.count()).where(WorkflowMediaJob.status.in_(("pending", "processing")))
                        .group_by(WorkflowMediaJob.kind, "op", WorkflowMediaJob.status)):
                    label = (op or "op") if kind == "op" else kind
                    label = label if label in WORKFLOW_MEDIA_KINDS else "other"
                    counts[label, st] = counts.get((label, st), 0) + n
                for (label, st), n in counts.items():
                    jobs.add_metric([label, st], n)
                for st in ("pending", "processing"):
                    jobs.add_metric(["all", st], db.scalar(select(func.count()).select_from(WorkflowMediaJob)
                                                           .where(WorkflowMediaJob.status == st)) or 0)
                late = GaugeMetricFamily("mam_workflow_oldest_ready_seconds", "Retard du moteur : âge de la plus ancienne "
                                         "étape prête à exécuter (0 : aucune)")
                due = datetime.fromtimestamp(now, timezone.utc)
                oldest = db.scalar(select(func.min(func.coalesce(WorkflowStep.next_attempt_at, WorkflowStep.created_at)))
                                   .where(WorkflowStep.status == "ready",
                                          (WorkflowStep.next_attempt_at.is_(None)) | (WorkflowStep.next_attempt_at <= due)))
                late.add_metric([], _age(oldest, now))
            return [defs, runs, steps, jobs, late]
        except Exception as exc:
            log.warning("métriques des workflows indisponibles : %s", exc, extra={"event": "metrics_workflow_failed"})
            return []


    def _antenna_metrics(self, db, now: float) -> list:
        """Conduites de la rédaction (mam.mos) et passages à l'antenne lus dans les journaux du playout (mam.airlog)."""
        from sqlalchemy import func, select

        from mam import mos
        from mam.models import AirEvent, MosPlaceholder, Rundown
        try:
            with db.begin_nested():
                rundowns = GaugeMetricFamily("mam_rundowns", "Conduites reçues de la rédaction")
                videos = GaugeMetricFamily("mam_rundown_videos", "Vidéos de Theia dans les conduites, par état (ready, processing, "
                                           "archived, missing, waiting, unknown)", labels=["state"])
                wanted = GaugeMetricFamily("mam_rundown_wanted_videos", "Vidéos demandées par la rédaction, sans média associé")
                cfg = mos.get_config(db)
                if cfg["enabled"]:
                    rows = list(db.scalars(select(Rundown)))
                    items = [i["obj"] for r in rows for _, i in mos.own_items(r, cfg["mos_id"])]
                    states, counts = mos.resolve(db, items), dict.fromkeys(("ready", "processing", "archived", "missing", "waiting", "unknown"), 0)
                    for obj in items:
                        counts[states[obj]["state"] if obj else "unknown"] += 1
                    rundowns.add_metric([], len(rows))
                    for state, n in counts.items():
                        videos.add_metric([state], n)
                    wanted.add_metric([], db.scalar(select(func.count()).select_from(MosPlaceholder).where(MosPlaceholder.asset_id.is_(None))) or 0)
                aired = GaugeMetricFamily("mam_air_events_24h", "Passages à l'antenne des dernières 24 h lus dans les journaux du playout, "
                                          "par état (aired, partial, failed)", labels=["status"])
                since = datetime.fromtimestamp(now - 86400, timezone.utc)
                for status, n in db.execute(select(AirEvent.status, func.count()).where(AirEvent.started_at >= since).group_by(AirEvent.status)):
                    aired.add_metric([status], n)
            return [rundowns, videos, wanted, aired]
        except Exception as exc:
            log.warning("métriques des conduites indisponibles : %s", exc, extra={"event": "metrics_antenna_failed"})
            return []

    def _backup_metrics(self, db, now: float) -> list:
        """Sauvegardes planifiées de la base et réplique PostgreSQL (mam.dbbackup) ; réplique absente : non publiée."""
        from sqlalchemy import func, select

        from mam import dbbackup
        from mam.models import DbBackup
        try:
            with db.begin_nested():
                cfg = dbbackup.get_config(db)
                on = GaugeMetricFamily("mam_db_backup_enabled", "Sauvegardes planifiées de la base actives (1) ou non (0)")
                active = dbbackup.plans(cfg)
                on.add_metric([], int(bool(active)))
                failed = GaugeMetricFamily("mam_db_backup_last_failed", "Dernière sauvegarde terminée de la base en échec (1) ou non (0)")
                # Copie locale et autre destination jugées à part : la réussite de l'une ne cache pas l'échec de l'autre.
                last = [db.scalar(select(DbBackup.status).where(DbBackup.status.in_(("done", "failed")), dbbackup.same_kind(p))
                                  .order_by(DbBackup.finished_at.desc()).limit(1)) for p in dbbackup.plans(cfg, scheduled=False)]
                failed.add_metric([], int("failed" in last))
                late = GaugeMetricFamily("mam_db_backup_late_seconds", "Retard de la sauvegarde planifiée de la base : temps écoulé "
                                         "depuis le dernier créneau s'il n'est pas honoré (0 : à jour)")
                delay = 0.0
                for plan in active:
                    slot = dbbackup.last_slot(cfg, datetime.fromtimestamp(now, timezone.utc))
                    since = datetime.fromisoformat(cfg["since"]) if cfg.get("since") else None
                    done = db.scalar(select(func.max(DbBackup.slot)).where(DbBackup.status.in_(("done", "deleting", "deleted")),
                                                                         dbbackup.same_kind(plan)))
                    if slot and (since is None or slot >= since) and (done is None or dbbackup._aware(done) < slot):
                        delay = max(delay, now - slot.timestamp())
                late.add_metric([], delay)
                out = [on, failed, late]
                r = dbbackup.replica_status(db)            # sans réplique : mesures décrites, sans valeur (aucune alerte)
                for name, doc, key in (
                        ("mam_db_replica_connected", "Réplique PostgreSQL connectée et à jour en continu (1) ou non (0)", "connected"),
                        ("mam_db_replica_lag_bytes", "Retard de la réplique PostgreSQL", "lag_bytes"),
                        ("mam_db_on_replica", "Base principale sur le worker, après une bascule (1), ou sur le manager (0)", "on_replica")):
                    g = GaugeMetricFamily(name, doc)
                    if r is not None:
                        g.add_metric([], int(r[key] or 0))
                    out.append(g)
            return out
        except Exception as exc:
            log.warning("métriques des sauvegardes de la base indisponibles : %s", exc, extra={"event": "metrics_backup_failed"})
            return []


_state_registered = False
_state_collector = None


def register_state_collector(session_factory, redis_client, visibility_timeout: int) -> None:
    """État partagé (files, statuts) : dans le registre servi (celui de l'agrégation multiprocessus le cas échéant)."""
    global _state_registered, _state_collector
    with _lock:
        if not _state_registered:
            _state_collector = StateCollector(session_factory, redis_client, visibility_timeout=visibility_timeout)
            if not os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
                REGISTRY.register(_state_collector)
            _state_registered = True
