"""Purge des historiques : jobs au-delà de JOBS_RETENTION_DAYS (30 jours par défaut), journal d'audit au-delà de
AUDIT_RETENTION_DAYS (90 jours par défaut) ; 0 : jamais.

Supprimé définitivement, une fois terminé et plus ancien que la durée de rétention :
- les envois « Send to » (send_jobs) : le fichier livré sur le stockage de destination n'est pas touché ;
- les scans de stockage (storage_scans), sauf le dernier de chaque stockage (affiché sur sa carte) ;
- les exécutions de workflows terminées (réussies, en échec ou annulées), leurs étapes et leurs travaux média
  (transcodage, analyse, transcription…) ; le workflow reste. Les fichiers produits suivent la même durée
  (mam.workflows.engine.sweep_work_files, puis ligne du travail supprimée une fois ses fichiers nettoyés) ;
- les événements du journal d'audit (audit_events, page Activité). Les mêmes événements sont dans Loki
  (label category="audit"), avec la même durée de conservation (deploy/logs/loki.yml).

Jamais supprimé : un job en attente ou en cours ; les jobs de vignette, de proxy et de pivot (table derivatives),
dont la ligne EST le dérivé (clé du fichier dans le stockage objet) : une ligne par média et par type, qui ne
grossit pas avec le temps et disparaît avec le média.

Tâche de fond de l'indexer, une fois par heure ; un verrou Redis évite que plusieurs réplicas purgent en même temps.
"""
import logging
import threading
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from mam.models import AuditEvent, SendJob, StorageScan, WorkflowMediaJob, WorkflowRun, WorkflowStep

log = logging.getLogger("mam.retention")

LOCK_KEY = "mam:retention:lock"
ACTIVE_SEND = ("pending", "processing")
ACTIVE_SCAN = ("pending", "running")


def purge(db: Session, days: int, now: datetime | None = None, audit_days: int = 0) -> dict[str, int]:
    """Supprime les jobs terminés plus anciens que `days` jours et les événements d'audit plus anciens que
    `audit_days` jours ; renvoie le nombre de lignes supprimées par table."""
    now = now or datetime.now(timezone.utc)
    audit = 0
    if audit_days > 0:
        audit = db.execute(delete(AuditEvent).where(AuditEvent.created_at < now - timedelta(days=audit_days))
                           .execution_options(synchronize_session=False)).rowcount or 0
    if days <= 0:
        db.commit()
        return {"send_jobs": 0, "storage_scans": 0, "workflow_runs": 0, "workflow_media_jobs": 0, "audit_events": audit}
    cutoff = now - timedelta(days=days)
    sends = db.execute(delete(SendJob).where(
        SendJob.status.not_in(ACTIVE_SEND),
        func.coalesce(SendJob.finished_at, SendJob.updated_at, SendJob.created_at) < cutoff,
    ).execution_options(synchronize_session=False)).rowcount
    # Le dernier scan de chaque stockage est gardé : la carte du stockage l'affiche.
    keep = select(StorageScan.storage_id, func.max(StorageScan.created_at).label("last")).group_by(StorageScan.storage_id).subquery()
    kept_ids = select(StorageScan.id).join(keep, (StorageScan.storage_id == keep.c.storage_id) & (StorageScan.created_at == keep.c.last))
    scans = db.execute(delete(StorageScan).where(
        StorageScan.status.not_in(ACTIVE_SCAN),
        func.coalesce(StorageScan.ended_at, StorageScan.created_at) < cutoff,
        StorageScan.id.not_in(kept_ids),
    ).execution_options(synchronize_session=False)).rowcount
    old_runs = select(WorkflowRun.id).where(WorkflowRun.status.in_(("succeeded", "failed", "cancelled")),
                                            func.coalesce(WorkflowRun.finished_at, WorkflowRun.created_at) < cutoff)
    db.execute(delete(WorkflowStep).where(WorkflowStep.run_id.in_(old_runs)).execution_options(synchronize_session=False))
    runs = db.execute(delete(WorkflowRun).where(WorkflowRun.id.in_(old_runs))
                      .execution_options(synchronize_session=False)).rowcount
    # Travaux média des workflows : terminés, plus anciens que la rétention, fichiers déjà nettoyés (sinon au passage
    # suivant, après sweep_work_files) ; ceux d'une exécution encore conservée restent.
    media_jobs = db.execute(delete(WorkflowMediaJob).where(
        WorkflowMediaJob.status.in_(("done", "failed", "cancelled")), WorkflowMediaJob.cleaned.is_(True),
        func.coalesce(WorkflowMediaJob.finished_at, WorkflowMediaJob.created_at) < cutoff,
        ~select(WorkflowRun.id).where(WorkflowRun.id == WorkflowMediaJob.run_id).exists(),
    ).execution_options(synchronize_session=False)).rowcount
    db.commit()
    return {"send_jobs": sends or 0, "storage_scans": scans or 0, "workflow_runs": runs or 0,
            "workflow_media_jobs": media_jobs or 0, "audit_events": audit}


def run_periodically(session_factory: Callable[[], Session], redis, days: int, stop: threading.Event,
                     interval: int = 3600, audit_days: int = 0) -> threading.Thread | None:
    """Purge au démarrage puis toutes les `interval` secondes (une instance à la fois grâce au verrou Redis)."""
    if days <= 0 and audit_days <= 0:
        log.info("purge des jobs et de l'audit désactivée (JOBS_RETENTION_DAYS=0, AUDIT_RETENTION_DAYS=0)",
                 extra={"event": "jobs_retention_disabled"})
        return None

    def loop() -> None:
        wait = 60                                                   # laisse PostgreSQL démarrer
        while not stop.wait(wait):
            wait = interval
            try:
                if not redis.set(LOCK_KEY, "1", nx=True, ex=max(1, interval - 60)):
                    continue
                with session_factory() as db:
                    done = purge(db, days, audit_days=audit_days)
                if any(done.values()):
                    log.info(f"historique purgé (jobs : {days} j, audit : {audit_days} j ; 0 = conservés)",
                             extra={"event": "jobs_purged", **done})
            except Exception:
                wait = 300
                log.exception("purge des anciens jobs impossible (PostgreSQL ou Redis injoignable ?) : nouvel essai dans 5 min",
                              extra={"event": "jobs_purge_failed", "action": "si le message se répète : vérifier PostgreSQL et Redis"})

    thread = threading.Thread(target=loop, name="jobs-retention", daemon=True)
    thread.start()
    return thread
