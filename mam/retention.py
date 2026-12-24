"""Purge des historiques ; 0 jour : jamais.

Durées des jobs : Paramètres → « Suppression des jobs » (une pour les workflows, une pour les autres jobs) ; tant que rien n'y est
enregistré, JOBS_RETENTION_DAYS (30 jours par défaut) et WORKFLOW_FILES_DAYS. Journal d'audit : AUDIT_RETENTION_DAYS (90 jours par défaut).

Supprimé définitivement, une fois terminé et plus ancien que la durée de rétention :
- les envois « Send to » (send_jobs) : le fichier livré sur le stockage de destination n'est pas touché ;
- les scans de stockage (storage_scans), sauf le dernier de chaque stockage (affiché sur sa carte) ;
- les exécutions de workflows terminées (réussies, en échec ou annulées), leurs étapes et leurs travaux média
  (transcodage, analyse, transcription…) ; le workflow reste. Les fichiers produits suivent la même durée
  (mam.workflows.engine.sweep_work_files, puis ligne du travail supprimée une fois ses fichiers nettoyés) ;
- les événements du journal d'audit (audit_events, page Activité). Les mêmes événements sont dans Loki
  (label category="audit"), avec la même durée de conservation (deploy/logs/loki.yml).

Vignettes, proxys, formes d'onde et formats pivot terminés : la ligne (table derivatives) EST le fichier du média ; elle est seulement
retirée de la page Jobs (`removed_at`, comme « Supprimer le job »). Le fichier reste, et disparaît avec le média.

Jamais supprimé : un job en attente ou en cours.

Tâche de fond de l'indexer, une fois par heure ; un verrou Redis évite que plusieurs réplicas purgent en même temps.
"""
import logging
import threading
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from mam.config import get_settings
from mam.models import AppSetting, AuditEvent, Derivative, DerivativeStatus, SendJob, StorageScan, WorkflowMediaJob, WorkflowRun, WorkflowStep

log = logging.getLogger("mam.retention")

LOCK_KEY = "mam:retention:lock"
ACTIVE_SEND = ("pending", "processing")
ACTIVE_SCAN = ("pending", "running")
SETTING_KEY = "retention"


def get_config(db: Session) -> dict:
    """Durées en vigueur, en jours : {"jobs_days", "workflow_days", "files_days"} (0 : conservés)."""
    row, env = db.get(AppSetting, SETTING_KEY), get_settings()
    if row is None or not row.value:
        return {"jobs_days": env.jobs_retention_days, "workflow_days": env.jobs_retention_days, "files_days": env.workflow_files_days}
    return {"jobs_days": row.value["jobs_days"], "workflow_days": row.value["workflow_days"], "files_days": row.value["workflow_days"]}


def _old_sends(cutoff: datetime):
    return (SendJob.status.not_in(ACTIVE_SEND), func.coalesce(SendJob.finished_at, SendJob.updated_at, SendJob.created_at) < cutoff)


def _old_derivatives(cutoff: datetime):
    return (Derivative.removed_at.is_(None), Derivative.status.in_((DerivativeStatus.READY, DerivativeStatus.FAILED)), Derivative.updated_at < cutoff)


def _old_runs(cutoff: datetime):
    return (WorkflowRun.status.in_(("succeeded", "failed", "cancelled")), func.coalesce(WorkflowRun.finished_at, WorkflowRun.created_at) < cutoff)


def preview(db: Session, jobs_days: int, workflow_days: int, now: datetime | None = None) -> dict[str, int]:
    """Nombre de jobs de workflow et d'autres jobs que ces durées feraient supprimer au prochain passage."""
    now = now or datetime.now(timezone.utc)

    def count(model, where, days: int) -> int:
        return db.scalar(select(func.count()).select_from(model).where(*where(now - timedelta(days=days)))) if days > 0 else 0
    return {"jobs": count(SendJob, _old_sends, jobs_days) + count(Derivative, _old_derivatives, jobs_days), "workflows": count(WorkflowRun, _old_runs, workflow_days)}


def purge(db: Session, days: int, now: datetime | None = None, audit_days: int = 0, workflow_days: int | None = None) -> dict[str, int]:
    """Supprime les envois et scans terminés depuis plus de `days` jours (vignettes, proxys, pivots : retirés de la page Jobs), les jobs de workflow depuis plus de `workflow_days` (par
    défaut `days`) et les événements d'audit plus anciens que `audit_days` ; renvoie le nombre de lignes supprimées par table."""
    now = now or datetime.now(timezone.utc)
    workflow_days = days if workflow_days is None else workflow_days
    audit = 0
    if audit_days > 0:
        audit = db.execute(delete(AuditEvent).where(AuditEvent.created_at < now - timedelta(days=audit_days))
                           .execution_options(synchronize_session=False)).rowcount or 0
    done = {"send_jobs": 0, "storage_scans": 0, "derivative_jobs": 0, "workflow_runs": 0, "workflow_media_jobs": 0, "audit_events": audit}

    def drop(model, *where) -> int:
        return db.execute(delete(model).where(*where).execution_options(synchronize_session=False)).rowcount or 0

    if days > 0:
        cutoff = now - timedelta(days=days)
        done["send_jobs"] = drop(SendJob, *_old_sends(cutoff))
        # Fichier et date du dérivé inchangés : seul le job disparaît de la page Jobs.
        done["derivative_jobs"] = db.execute(update(Derivative).where(*_old_derivatives(cutoff)).values(
            removed_at=now, updated_at=Derivative.updated_at).execution_options(synchronize_session=False)).rowcount or 0
        # Le dernier scan de chaque stockage est gardé : la carte du stockage l'affiche.
        keep = select(StorageScan.storage_id, func.max(StorageScan.created_at).label("last")).group_by(StorageScan.storage_id).subquery()
        kept_ids = select(StorageScan.id).join(keep, (StorageScan.storage_id == keep.c.storage_id) & (StorageScan.created_at == keep.c.last))
        done["storage_scans"] = drop(StorageScan, StorageScan.status.not_in(ACTIVE_SCAN),
                                     func.coalesce(StorageScan.ended_at, StorageScan.created_at) < cutoff, StorageScan.id.not_in(kept_ids))
    if workflow_days > 0:
        cutoff = now - timedelta(days=workflow_days)
        old_runs = select(WorkflowRun.id).where(*_old_runs(cutoff))
        drop(WorkflowStep, WorkflowStep.run_id.in_(old_runs))
        done["workflow_runs"] = drop(WorkflowRun, WorkflowRun.id.in_(old_runs))
        # Travaux média des workflows : terminés, plus anciens que la rétention, fichiers déjà nettoyés (sinon au passage
        # suivant, après sweep_work_files) ; ceux d'une exécution encore conservée restent.
        done["workflow_media_jobs"] = drop(
            WorkflowMediaJob, WorkflowMediaJob.status.in_(("done", "failed", "cancelled")), WorkflowMediaJob.cleaned.is_(True),
            func.coalesce(WorkflowMediaJob.finished_at, WorkflowMediaJob.created_at) < cutoff,
            ~select(WorkflowRun.id).where(WorkflowRun.id == WorkflowMediaJob.run_id).exists())
    db.commit()
    return done


def run_periodically(session_factory: Callable[[], Session], redis, stop: threading.Event, interval: int = 3600,
                     audit_days: int = 0) -> threading.Thread:
    """Purge au démarrage puis toutes les `interval` secondes (une instance à la fois grâce au verrou Redis). Durées relues à chaque
    passage : un changement dans Paramètres n'attend pas de redémarrage."""
    def loop() -> None:
        wait = 60                                                   # laisse PostgreSQL démarrer
        while not stop.wait(wait):
            wait = interval
            try:
                if not redis.set(LOCK_KEY, "1", nx=True, ex=max(1, interval - 60)):
                    continue
                with session_factory() as db:
                    cfg = get_config(db)
                    done = purge(db, cfg["jobs_days"], audit_days=audit_days, workflow_days=cfg["workflow_days"])
                if any(done.values()):
                    log.info(f"historique purgé (jobs : {cfg['jobs_days']} j, workflows : {cfg['workflow_days']} j, audit : {audit_days} j ; "
                             "0 = conservés)", extra={"event": "jobs_purged", **done})
            except Exception:
                wait = 300
                log.exception("purge des anciens jobs impossible (PostgreSQL ou Redis injoignable ?) : nouvel essai dans 5 min",
                              extra={"event": "jobs_purge_failed", "action": "si le message se répète : vérifier PostgreSQL et Redis"})

    thread = threading.Thread(target=loop, name="jobs-retention", daemon=True)
    thread.start()
    return thread
