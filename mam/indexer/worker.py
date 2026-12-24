"""Worker d'indexation : lit la file « index », extrait les métadonnées avec ffprobe."""
import logging
import tempfile
import threading
import time
import uuid
from collections.abc import Callable

from sqlalchemy.orm import Session

from mam import metrics, tracing
from mam.config import get_settings
from mam.db import get_session
from mam.logs import configure_logging
from mam.indexer.probe import ProbeError, run_ffprobe, summarize
from mam.mediatypes import NOT_MEDIA_FORMATS, corrected, is_generic, is_media_name
from mam.models import Asset, AssetStatus
from mam.outage import database_up, is_outage, services_up
from mam.pivot import get_pivot_settings, request_pivot
from mam.pivot import profile as pivot_profile
from mam.queue import Task, TaskQueue, get_queue
from mam.reconcile import run_periodically
from mam.runner import run_workers
from mam.storage import S3Storage, get_storage

log = logging.getLogger("mam.indexer")
QUEUE = "index"
DERIVE_QUEUE = "derive"
PROBED_PREFIXES = ("video/", "audio/", "image/", "application/mxf")  # MXF : conteneur vidéo professionnel
# Dérivés à produire selon le type détecté par ffprobe
DERIVATIVES_BY_KIND = {"video": ("thumbnail", "proxy"), "image": ("thumbnail",)}


class Indexer:
    def __init__(self, session_factory: Callable[[], Session], storage: S3Storage, queue: TaskQueue,
                 probe: Callable[[str, int], dict] = run_ffprobe, probe_timeout: int = 60):
        self.session_factory = session_factory
        self.storage = storage
        self.queue = queue
        self.probe = probe
        self.probe_timeout = probe_timeout

    def handle(self, task: Task) -> None:
        """Traite une tâche et la confirme ou la signale en échec. Ne lève pas d'exception."""
        try:
            kind = self.index(task.asset_id)
            self._enqueue_derivatives(task.asset_id, kind)
        except Exception as exc:  # erreur transitoire : stockage, base, délai ffprobe…
            requeued = self.queue.fail(task, str(exc), outage=is_outage(exc))
            fields = {"asset_id": task.asset_id, "attempt": task.attempts + 1, "error": f"{type(exc).__name__}: {exc}"[:500]}
            if requeued is True:
                log.warning("indexation du média en échec (tentative %d) : nouvel essai automatique", task.attempts + 1,
                            extra={"event": "index_attempt_failed", **fields})
                self._set_status(task.asset_id, AssetStatus.PENDING, f"nouvelle tentative prévue : {exc}")
            elif requeued is False:
                log.error("indexation du média abandonnée après %d tentatives", task.attempts + 1,
                          extra={"event": "index_abandoned", **fields,
                                 "action": "consulter l'erreur sur la fiche du média, corriger la cause puis relancer le traitement"})
                self._set_status(task.asset_id, AssetStatus.FAILED,
                                 f"abandon après {task.attempts + 1} tentatives : {exc}")
            # None : la tâche a déjà été reprise par un autre worker, ne rien écraser.
        else:
            self.queue.ack(task)

    def _enqueue_derivatives(self, asset_id: str, kind: str | None) -> None:
        if DERIVATIVES_BY_KIND.get(kind):               # (ré)indexation : nouvelle demande, jobs retirés réaffichés
            from sqlalchemy import update as _update
            from mam.models import Derivative
            with self.session_factory() as db:
                db.execute(_update(Derivative).where(Derivative.asset_id == uuid.UUID(asset_id), Derivative.removed_at.is_not(None))
                           .values(removed_at=None).execution_options(synchronize_session=False))
                db.commit()
        reusable = "proxy" in DERIVATIVES_BY_KIND.get(kind, ()) and self._live_proxy_reusable(asset_id)
        for task_type in DERIVATIVES_BY_KIND.get(kind, ()):
            # Tâches courtes en tête de file : la vignette (< 1 s, aperçu immédiat dans la médiathèque) et le proxy d'un
            # ingest qui réutilise le proxy en direct (réassemblage de quelques secondes, sans réencodage). Les proxys
            # complets et les formats pivot (dizaines de secondes à heures) suivent dans l'ordre d'arrivée.
            self.queue.enqueue(DERIVE_QUEUE, task_type, asset_id, priority=task_type == "thumbnail" or reusable)
        if kind == "video":                          # format pivot, si la génération automatique est active
            with self.session_factory() as db:
                settings = get_pivot_settings(db)
                prof = pivot_profile(settings["profile"])
                if settings["auto"] and prof is not None:
                    request_pivot(db, self.queue, uuid.UUID(asset_id), prof)

    def _live_proxy_reusable(self, asset_id: str) -> bool:
        """Média d'un ingest dont le proxy en direct est (ou sera) réutilisable comme proxy définitif."""
        from sqlalchemy import select
        from mam import live
        from mam.models import IngestRecording
        try:
            with self.session_factory() as db:
                return db.scalar(select(IngestRecording.id).where(
                    IngestRecording.asset_id == uuid.UUID(asset_id),
                    IngestRecording.live_status.in_(live.ACTIVE + ("complete",))).limit(1)) is not None
        except Exception:
            return False                                 # ordre normal : jamais bloquant

    def _probe_in_place(self, key: str) -> dict | None:
        """ffprobe directement sur l'original (fichier du stockage réseau monté, ou URL signée du stockage
        objet lue par requêtes partielles) : quelques Ko lus au lieu d'une copie complète. None si la
        lecture directe n'est pas possible ou échoue : l'appelant se replie sur la copie complète, et seul
        un ffprobe local décide qu'un format est illisible (une erreur réseau n'est jamais définitive)."""
        source_for = getattr(self.storage, "probe_source", None)
        if source_for is None:
            return None
        try:
            source = source_for(key)
            with tracing.span("ffprobe", **{"mam.probe.in_place": True}):
                return self.probe(source, self.probe_timeout)
        except Exception as exc:
            log.info("lecture directe impossible, copie complète", extra={"error": type(exc).__name__})
            return None

    def index(self, asset_id: str) -> str | None:
        """Indexe l'asset ; renvoie le type détecté (video, image…) s'il est indexé."""
        with self.session_factory() as db:
            asset = db.get(Asset, uuid.UUID(asset_id))
            if asset is None:
                log.info("tâche d'indexation ignorée : média supprimé entre-temps", extra={"event": "index_task_skipped", "asset_id": asset_id})
                return None
            if asset.subclip_id:                         # subclip : fiche technique reprise du parent, rien à analyser
                from mam.subclips import refresh_child
                refresh_child(db, asset.subclip.parent, asset.subclip).status = AssetStatus.INDEXED
                db.commit()
                return (asset.media_metadata or {}).get("detected_kind")
            asset.status = AssetStatus.PROCESSING
            db.commit()

            base = {"filename": asset.filename, "mime_type": asset.mime_type, "size_bytes": asset.size_bytes}
            # Média attendu (type ou extension média) : illisible = échec. Type générique sans extension média
            # (ex. .MOV envoyé en application/octet-stream par le navigateur) : ffprobe décide, sans échec.
            media_expected = asset.mime_type.startswith(PROBED_PREFIXES) or is_media_name(asset.filename)
            if not media_expected and not is_generic(asset.mime_type):
                # Type non média : on indexe les métadonnées de base sans appeler ffprobe.
                from mam.projects import link_cited, read_project
                project = read_project(self.storage, asset)      # projet de montage : relié aux médias qu'il cite
                if project and project["media"]:
                    link_cited(db, asset, project["media"])
                self._finish(db, asset, AssetStatus.INDEXED, {**base, "detected_kind": None, **({"project": project} if project else {})},
                             None, None)
                return None

            started = time.monotonic()
            probe = self._probe_in_place(asset.storage_key)
            if probe is None:
                # Repli : copie complète puis ffprobe local (stockage sans lecture directe, ou échec en place).
                with tempfile.NamedTemporaryFile(prefix="mam-index-") as tmp:
                    self.storage.download(asset.storage_key, tmp)
                    tmp.flush()
                    try:
                        with tracing.span("ffprobe"):
                            probe = self.probe(tmp.name, self.probe_timeout)  # ProbeTimeout => retenté
                    except ProbeError as exc:
                        metrics.FFPROBE_DURATION.observe(time.monotonic() - started)
                        if not media_expected:       # fichier générique illisible par ffprobe : pas un média
                            self._finish(db, asset, AssetStatus.INDEXED, {**base, "detected_kind": None}, None, None)
                            return None
                        # Format illisible : erreur définitive, pas de nouvelle tentative.
                        self._finish(db, asset, AssetStatus.FAILED, base, None, f"format non pris en charge : {exc}")
                        return None

            metrics.FFPROBE_DURATION.observe(time.monotonic() - started)
            kind, duration, metadata = summarize(probe)
            fmt = (metadata.get("format_name") or "").split(",", 1)[0]
            if not media_expected and (kind == "unknown" or fmt in NOT_MEDIA_FORMATS):
                self._finish(db, asset, AssetStatus.INDEXED, {**base, "detected_kind": None}, None, None)
                return None
            declared = asset.mime_type
            fixed = corrected(declared, asset.filename, kind, metadata.get("format_name") or "")
            extra = {"type_mismatch": fixed is not None and not is_generic(declared)}
            if fixed:                                   # type annoncé faux ou générique : corrigé d'après ffprobe
                asset.mime_type = fixed
                extra.update(mime_type=fixed, declared_mime_type=declared)
                log.info("type du média corrigé d'après son contenu", extra={"asset_id": str(asset.id),
                                                                              "declared": declared, "detected": fixed})
            metadata = {**base, **metadata, **extra}
            self._finish(db, asset, AssetStatus.INDEXED, metadata, duration, None)
            return kind

    @staticmethod
    def _finish(db: Session, asset: Asset, status: AssetStatus, metadata: dict,
                duration: float | None, error: str | None) -> None:
        asset.status = status
        asset.media_metadata = metadata
        asset.duration_seconds = duration
        asset.error = error
        if status is AssetStatus.INDEXED:
            # Workflows « Média prêt » : exécutions créées dans la même transaction que le statut (ni perdues, ni
            # en double si l'indexation est rejouée).
            from mam.workflows.engine import on_asset_ready
            on_asset_ready(db, asset)
            from mam.subclips import refresh_all
            refresh_all(db, asset)
        db.commit()
        log.info("indexation du média terminée : %s", status.value,
                 extra={"event": "asset_indexed" if status.value == "indexed" else "asset_index_failed", "asset_id": str(asset.id),
                        "status": status.value})

    def _set_status(self, asset_id: str, status: AssetStatus, error: str) -> None:
        try:
            with self.session_factory() as db:
                asset = db.get(Asset, uuid.UUID(asset_id))
                if asset is not None:
                    asset.status = status
                    asset.error = error[:2000]
                    db.commit()
        except Exception:
            log.exception("statut du média %s non enregistré (PostgreSQL injoignable) : le rattrapage le reprendra", asset_id, extra={"event": "index_status_not_saved", "action": "si le message se répète : vérifier le service PostgreSQL"})


def main() -> None:
    configure_logging("indexer")
    metrics.start_metrics_server("indexer")
    from mam.db import get_engine
    tracing.setup_tracing("indexer", engine=get_engine())
    settings = get_settings()
    queue = get_queue()
    indexer = Indexer(get_session, get_storage(), queue, probe_timeout=settings.ffprobe_timeout_seconds)
    stop = threading.Event()
    # Rattrapage depuis PostgreSQL : l'indexer est toujours déployé, il porte cette tâche de fond.
    run_periodically(get_session, queue, settings.reconcile_interval_seconds, settings.reconcile_stale_seconds, stop)
    # Purge des envois Send to et scans et jobs de workflow terminés (Paramètres → Suppression des jobs) et du journal d'audit (AUDIT_RETENTION_DAYS).
    from mam.retention import run_periodically as purge_periodically
    purge_periodically(get_session, queue.r, stop, audit_days=settings.audit_retention_days)
    # Indexation en place et réconciliation des stockages SMB/NFS (scans manuels et périodiques).
    from mam.storages.scanner import Scanner
    threading.Thread(target=Scanner(get_session, queue).run_forever, args=(stop,), name="storage-scanner", daemon=True).start()
    # Synchronisation des utilisateurs depuis AD/LDAP (si activée dans l'interface ; verrou Redis : une à la fois).
    from mam.ldapsync.scheduler import LdapScheduler
    threading.Thread(target=LdapScheduler(get_session, queue.r).run_forever, args=(stop,), name="ldap-sync",
                     daemon=True).start()
    run_workers(queue, QUEUE, indexer.handle, stop=stop,
                healthy=lambda: database_up(get_session) and services_up(None, get_storage()))


if __name__ == "__main__":
    main()
