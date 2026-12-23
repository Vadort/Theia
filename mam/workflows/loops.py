"""Anti-boucle des workflows (Paramètres → « Boucles de workflows »).

Un média qui repasse plus de N fois dans le même workflow en M minutes tourne en rond (ex. un webhook qui s'appelle lui-même,
un mot-clé retiré à chaque passage) : le lancement suivant est arrêté, en échec, avec la raison ; « Relancer » reste possible.

Comptés : les lancements automatiques (Média prêt, Recherche enregistrée, Webhook, Watch folder). Pas
comptés : un lancement à la main, le déclencheur « Planifié » (l'horloge le limite) et les sous-workflows (« Pour chaque » en lance
plusieurs sur un même média ; leurs appels en rond sont refusés à l'enregistrement).

Un workflow qui CRÉE un média, lequel le relance, boucle sur des médias toujours nouveaux : les médias d'origine (`origin_id`) déjà
passés dans ce workflow comptent aussi, quel que soit le délai. Dix médias tirés d'un même original ne sont pas une boucle.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from mam.models import AppSetting, Asset, Workflow, WorkflowRun, WorkflowStep

log = logging.getLogger("mam.workflows.loops")

SETTING_KEY = "workflow_loops"
DEFAULTS = {"enabled": True, "max_runs": 5, "minutes": 5}
AUTOMATIC = ("asset.ready", "search.match", "webhook.receive", "folder.watch")
PREFIX = "boucle détectée"


def get_config(db: Session) -> dict:
    row = db.get(AppSetting, SETTING_KEY)
    return {**DEFAULTS, **((row.value or {}) if row else {})}


def _ancestors(db: Session, asset: Asset, limit: int) -> list[uuid.UUID]:
    out, current = [], asset.origin_id
    while current is not None and current != asset.id and current not in out and len(out) < limit:
        out.append(current)
        current = db.scalar(select(Asset.origin_id).where(Asset.id == current))
    return out


def detect(db: Session, wf: Workflow, asset: Asset | None, key_prefix: str | None = None, now: datetime | None = None) -> str | None:
    """Raison de l'arrêt si un lancement de plus serait une boucle, sinon None. `key_prefix` : fichier d'un watch folder (déposé
    de nouveau, il donne chaque fois un nouveau média)."""
    cfg = get_config(db)
    if not cfg["enabled"] or (asset is None and key_prefix is None):
        return None
    automatic = WorkflowRun.triggered_by.in_(AUTOMATIC)
    same = []
    if asset is not None:
        same.append(WorkflowRun.asset_id == asset.id)
    if key_prefix:
        same.append(WorkflowRun.trigger_key.startswith(key_prefix, autoescape=True))
    since = (now or datetime.now(timezone.utc)) - timedelta(minutes=cfg["minutes"])
    recent = db.scalar(select(func.count()).select_from(WorkflowRun).where(WorkflowRun.workflow_id == wf.id, automatic, or_(*same), WorkflowRun.created_at >= since))
    if recent >= cfg["max_runs"]:
        return f"{PREFIX} : déjà {recent} passages dans ce workflow en {cfg['minutes']} min"
    older = _ancestors(db, asset, cfg["max_runs"]) if asset is not None and asset.origin_id else []
    if older:
        passed = db.scalar(select(func.count(func.distinct(WorkflowRun.asset_id))).where(WorkflowRun.workflow_id == wf.id, automatic, WorkflowRun.asset_id.in_(older)))
        if passed + recent >= cfg["max_runs"]:
            return f"{PREFIX} : ce workflow crée des médias qui le relancent ({passed + recent} de suite)"
    return None


def already_stopped(db: Session, wf: Workflow, asset: Asset, now: datetime | None = None) -> bool:
    """Boucle déjà signalée pour ce média : un seul job en échec par période, pas un par lancement refusé."""
    since = (now or datetime.now(timezone.utc)) - timedelta(minutes=get_config(db)["minutes"])
    return db.scalar(select(WorkflowRun.id).where(WorkflowRun.workflow_id == wf.id, WorkflowRun.asset_id == asset.id, WorkflowRun.status == "failed",
                                                  WorkflowRun.error.startswith(PREFIX), WorkflowRun.created_at >= since).limit(1)) is not None


def stop(db: Session, run: WorkflowRun, reason: str) -> None:
    """L'exécution tout juste créée ne démarre pas : première brique en échec (« Relancer » la fait repartir)."""
    now = datetime.now(timezone.utc)
    for step in db.scalars(select(WorkflowStep).where(WorkflowStep.run_id == run.id, WorkflowStep.position >= 0)):
        step.status, step.error, step.finished_at = "failed", reason, now
    run.status, run.error, run.finished_at = "failed", reason, now
    db.flush()
    log.warning("workflow arrêté : %s", reason, extra={"event": "workflow_loop_stopped", "workflow_id": str(run.workflow_id), "run_id": str(run.id),
                "asset_id": str(run.asset_id), "action": "corriger le workflow ; réglage : Paramètres → Boucles de workflows"})


def launch(db: Session, wf: Workflow, asset: Asset | None, trigger_key: str, triggered_by: str) -> WorkflowRun | None:
    """Lancement automatique, contrôlé. Renvoie None si la boucle est déjà signalée ; une exécution en échec si elle vient de
    l'être."""
    from mam.workflows.engine import create_run
    reason = detect(db, wf, asset)
    if reason and already_stopped(db, wf, asset):
        return None
    run = create_run(db, wf, asset, trigger_key, triggered_by)
    if reason:
        stop(db, run, reason)
    return run
