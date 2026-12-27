"""Rattrapage depuis PostgreSQL : remet en file le travail dont la tâche Redis a disparu.

PostgreSQL est la source de vérité. Si Redis perd ses données (redémarrage sans persistance,
éviction, panne lors d'une mise en file), des assets ou dérivés peuvent rester en `pending`
ou `processing` sans tâche. Ce module les retrouve et les remet en file. L'anti-doublon de la
file rend l'opération sans risque : une tâche encore présente n'est pas dupliquée.

Ne touche pas aux éléments `failed` : leur relance est une décision explicite.
"""
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import and_, exists, select
from sqlalchemy.orm import Session

from mam.auth import utcnow
from mam.models import Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus
from mam.queue import TaskQueue

log = logging.getLogger("mam.reconcile")
INDEX_QUEUE, DERIVE_QUEUE = "index", "derive"
# Doit rester cohérent avec mam.indexer.worker.DERIVATIVES_BY_KIND
EXPECTED_DERIVATIVES = {"video": ("thumbnail", "proxy"), "image": ("thumbnail",)}
LOCK_KEY = "mam:lock:reconcile"
BATCH = 500


@dataclass
class ReconcileReport:
    index: int = 0
    derive: int = 0
    missing_derivatives: int = 0

    @property
    def total(self) -> int:
        return self.index + self.derive + self.missing_derivatives


def reconcile(db: Session, queue: TaskQueue, stale_seconds: int) -> ReconcileReport:
    """Une passe de rattrapage. Un traitement plus long que `stale_seconds` n'est pas doublé : son verrou anti-doublon est
    gardé tant qu'il tourne (TaskQueue.touch)."""
    cutoff = utcnow() - timedelta(seconds=stale_seconds)
    report = ReconcileReport()
    active = (AssetStatus.PENDING, AssetStatus.PROCESSING)

    # 1. Assets jamais indexés ou bloqués en cours d'indexation.
    for asset_id in db.scalars(select(Asset.id).where(Asset.status.in_(active), Asset.updated_at < cutoff)
                               .limit(BATCH)):
        report.index += queue.enqueue(INDEX_QUEUE, "index", str(asset_id))

    # Subclips créés avant les médias enfants : enfants ajoutés (proxy et vignette demandés aussitôt).
    from mam import subclips
    subclips.enqueue(queue, subclips.backfill(db))

    # 2. Dérivés bloqués en attente ou en cours.
    rows = db.execute(select(Derivative.asset_id, Derivative.kind, Derivative.priority, Asset.subclip_id).join(Asset, Asset.id == Derivative.asset_id).where(
        Derivative.status.in_((DerivativeStatus.PENDING, DerivativeStatus.PROCESSING)),
        Derivative.removed_at.is_(None), Derivative.updated_at < cutoff).limit(BATCH))
    for asset_id, kind, level, clip in rows:
        added = queue.enqueue(DERIVE_QUEUE, kind.value, str(asset_id), low=clip is not None)      # subclip : tâche de fond
        report.derive += added
        if added and level:
            queue.prioritize(DERIVE_QUEUE, kind.value, str(asset_id), level)

    # 3. Assets indexés dont un dérivé attendu n'a jamais été créé (tâche perdue avant traitement).
    detected = Asset.media_metadata["detected_kind"].as_string()
    for media_kind, kinds in EXPECTED_DERIVATIVES.items():
        for kind in kinds:
            missing = select(Asset.id, Asset.subclip_id).where(
                Asset.status == AssetStatus.INDEXED, detected == media_kind, Asset.updated_at < cutoff,
                ~exists().where(and_(Derivative.asset_id == Asset.id, Derivative.kind == kind)), ~subclips.waits_for_parent(),
            ).limit(BATCH)
            for asset_id, clip in db.execute(missing):
                report.missing_derivatives += queue.enqueue(DERIVE_QUEUE, kind, str(asset_id), low=clip is not None)

    # 4. Forme d'onde absente d'une vidéo dont le proxy est prêt (médias antérieurs à la forme d'onde, tâche perdue).
    proxy_ready = exists().where(and_(Derivative.asset_id == Asset.id, Derivative.kind == DerivativeKind.PROXY,
                                      Derivative.status == DerivativeStatus.READY, Derivative.updated_at < cutoff))
    no_waveform = ~exists().where(and_(Derivative.asset_id == Asset.id, Derivative.kind == DerivativeKind.WAVEFORM))
    for asset_id, clip in db.execute(select(Asset.id, Asset.subclip_id).where(
            Asset.status == AssetStatus.INDEXED, detected == "video", proxy_ready, no_waveform).limit(BATCH)):
        report.missing_derivatives += queue.enqueue(DERIVE_QUEUE, DerivativeKind.WAVEFORM.value, str(asset_id), low=clip is not None)

    if report.total:
        log.warning("rattrapage : tâches bloquées ou perdues remises en file (traitement repris automatiquement)", extra={
            "event": "reconcile", "index": report.index, "derive": report.derive,
            "missing_derivatives": report.missing_derivatives})
    return report


def run_periodically(session_factory: Callable[[], Session], queue: TaskQueue, interval: int, stale_seconds: int,
                     stop: threading.Event) -> threading.Thread:
    """Lance le rattrapage en tâche de fond. Un verrou Redis évite que plusieurs réplicas
    le fassent en même temps (sans être nécessaire à la correction : l'anti-doublon suffit)."""

    def loop() -> None:
        while not stop.wait(interval):
            try:
                if queue.r.set(LOCK_KEY, "1", nx=True, ex=max(1, interval - 1)):
                    with session_factory() as db:
                        reconcile(db, queue, stale_seconds)
            except Exception:
                log.exception("rattrapage des tâches impossible pour cet intervalle (Redis ou PostgreSQL injoignable) : nouvel essai au prochain intervalle", extra={"event": "reconcile_failed", "action": "si le message se répète : vérifier Redis et PostgreSQL"})

    thread = threading.Thread(target=loop, name="reconcile", daemon=True)
    thread.start()
    return thread
