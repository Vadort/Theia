"""Worker search-sync : file « search » → Elasticsearch, depuis l'état courant de PostgreSQL.

Chaque tâche relit l'asset : présent → document indexé avec sa version ; absent → document supprimé.
Rejouer une tâche est donc sans risque. Les erreurs (Elasticsearch indisponible…) suivent la
politique de la file : nouvelles tentatives, puis liste des échecs ; la reconstruction complète de
l'index (étape 19) répare tout écart.
"""
import logging
import signal
import sys
import threading
import time
import uuid
from collections.abc import Callable

from elasticsearch import ApiError, TransportError
from sqlalchemy.orm import Session

from mam import metrics, tracing
from mam.config import get_settings
from mam.db import get_session
from mam.logs import configure_logging
from mam.models import Asset, Folder
from mam.outage import database_up, is_outage
from mam.queue import Task, TaskQueue, get_queue
from mam.runner import run_workers
from mam.search.index import SearchIndex, build_document, get_search_index
from mam.search.relay import SEARCH_QUEUE, run_relay

log = logging.getLogger("mam.search.sync")


class SearchSync:
    def __init__(self, session_factory: Callable[[], Session], index: SearchIndex, queue: TaskQueue):
        self.session_factory = session_factory
        self.index = index
        self.queue = queue

    def sync(self, asset_id: str) -> str:
        with self.session_factory() as db:
            asset = db.get(Asset, uuid.UUID(asset_id))
            if asset is None:
                self.index.delete(asset_id)
                return "deleted"
            folder = db.get(Folder, asset.folder_id) if asset.folder_id else None
            self.index.upsert(build_document(asset, folder))
            return "indexed"

    def handle(self, task: Task) -> None:
        try:
            result = self.sync(task.asset_id)
        except Exception as exc:
            requeued = self.queue.fail(task, str(exc), outage=is_outage(exc))
            log.warning("synchronisation d'un média vers la recherche en échec (Elasticsearch ?) ; nouvel essai automatique tant que des tentatives restent", extra={"event": "search_sync_failed", "action": "si le message se répète : vérifier Elasticsearch", "error": str(exc)[:300], "requeued": requeued})
        else:
            self.queue.ack(task)
            log.debug("synchronisé", extra={"result": result})


def ensure_when_ready(index: SearchIndex, timeout: float = 600, pause: float = 5,
                      sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> None:
    """Prépare l'index en attendant Elasticsearch s'il redémarre (mise à jour) : s'arrêter en boucle pendant ce temps
    faisait revenir le service à l'ancienne version (Swarm). Au-delà de `timeout` secondes, ou pour une autre erreur
    (structure d'index refusée, identifiants), l'erreur est levée et le conteneur redémarre."""
    deadline, told = clock() + timeout, False
    while True:
        try:
            return index.ensure()
        except (TransportError, ApiError) as exc:
            if isinstance(exc, ApiError) and exc.status_code not in (429, 502, 503, 504) or clock() >= deadline:
                raise
            if not told:
                log.warning("Elasticsearch ne répond pas encore ; nouvel essai toutes les %g s", pause,
                            extra={"event": "search_sync_waiting", "action": "rien à faire s'il redémarre", "error": str(exc)[:300]})
                told = True
            sleep(pause)


def main() -> None:
    configure_logging("search-sync")
    metrics.start_metrics_server("search-sync")
    from mam.db import get_engine
    tracing.setup_tracing("search-sync", engine=get_engine())
    s = get_settings()
    queue = get_queue()
    index = get_search_index()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))      # arrêt demandé pendant l'attente (remplacé par run_workers)
    ensure_when_ready(index)
    stop = threading.Event()
    run_relay(get_session, queue, s.sync_batch_size, s.sync_poll_interval_seconds, stop)
    run_workers(queue, SEARCH_QUEUE, SearchSync(get_session, index, queue).handle, stop=stop,
                healthy=lambda: database_up(get_session) and index.client.ping())


if __name__ == "__main__":
    main()
