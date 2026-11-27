"""Relais outbox → file Redis « search ».

Lit `search_outbox` (verrouillage `FOR UPDATE SKIP LOCKED` : plusieurs relais possibles), met une
tâche « sync » par asset, puis supprime les lignes traitées dans la même transaction.
- Mise en file réussie : lignes de cet asset supprimées.
- Tâche déjà présente (anti-doublon) : lignes conservées, retentées au tour suivant. Sinon un
  changement arrivé pendant qu'une synchronisation est en cours serait perdu.
- Redis indisponible : rollback, rien n'est perdu.
"""
import logging
import threading

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from mam.auth import utcnow
from mam.models import SearchOutbox
from mam.queue import TaskQueue

log = logging.getLogger("mam.search.relay")
SEARCH_QUEUE = "search"


def relay_once(db: Session, queue: TaskQueue, batch_size: int) -> int:
    """Une passe ; renvoie le nombre d'assets mis en file."""
    rows = db.execute(
        select(SearchOutbox.id, SearchOutbox.asset_id)
        .where(SearchOutbox.available_at <= utcnow())
        .order_by(SearchOutbox.id).limit(batch_size)
        .with_for_update(skip_locked=True)
    ).all()
    if not rows:
        db.rollback()
        return 0
    by_asset: dict = {}
    for row_id, asset_id in rows:
        by_asset.setdefault(asset_id, []).append(row_id)
    done: list[int] = []
    queued = 0
    try:
        for asset_id, row_ids in by_asset.items():
            if queue.enqueue(SEARCH_QUEUE, "sync", str(asset_id)):
                done.extend(row_ids)
                queued += 1
    except Exception:
        db.rollback()
        raise
    if done:
        db.execute(delete(SearchOutbox).where(SearchOutbox.id.in_(done)))
    db.commit()
    return queued


def run_relay(session_factory, queue: TaskQueue, batch_size: int, interval: float,
              stop: threading.Event) -> threading.Thread:
    def loop() -> None:
        while not stop.is_set():
            try:
                with session_factory() as db:
                    moved = relay_once(db, queue, batch_size)
                if moved >= batch_size:
                    continue  # retard à rattraper : pas d'attente
            except Exception:
                log.exception("synchronisation vers la recherche reportée : lecture des changements ou mise en file impossible (PostgreSQL ou Redis injoignable), nouvel essai", extra={"event": "search_relay_failed", "action": "si le message se répète : vérifier Redis et PostgreSQL"})
            stop.wait(interval)

    thread = threading.Thread(target=loop, name="outbox-relay", daemon=True)
    thread.start()
    return thread
