"""Boucle commune des workers : N fils de traitement, reprise des tâches abandonnées, arrêt propre."""
import logging
import signal
import threading
import time
from collections.abc import Callable

from mam.logs import log_context
from mam.queue import Task, TaskQueue

log = logging.getLogger("mam.runner")
RECOVER_EVERY_SECONDS = 30


def run_workers(queue: TaskQueue, name: str, handle: Callable[[Task], None], concurrency: int = 1,
                stop: threading.Event | None = None, slots=None) -> None:
    """Bloque jusqu'à SIGTERM/SIGINT. Chaque fil traite une tâche à la fois : au plus
    `concurrency` traitements simultanés dans ce processus. `stop` permet un arrêt programmé (tests).
    `slots` (mam.ffmpeg_slots.SlotPool) : limite globale partagée ; un fil ne prend une tâche qu'après
    avoir obtenu une place, sinon la tâche reste en attente dans la file."""
    stop = stop or threading.Event()

    def on_signal(*_):
        log.info("arrêt demandé, fin après les tâches en cours")
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    def loop(recover: bool) -> None:
        last_recover = 0.0
        while not stop.is_set():
            try:
                if recover and time.monotonic() - last_recover > RECOVER_EVERY_SECONDS:
                    queue.recover_stale(name)
                    last_recover = time.monotonic()
                token = None
                if slots is not None:
                    token = slots.try_acquire()
                    if token is None:      # limite globale atteinte : la tâche attend dans la file
                        stop.wait(1)
                        continue
                try:
                    task = queue.reserve(name, timeout=5)
                    if task is not None:
                        with log_context(queue=name, task=task.type, asset_id=task.asset_id, attempt=task.attempts + 1):
                            if token is not None:
                                with slots.hold(token):
                                    handle(task)
                            else:
                                handle(task)
                finally:
                    if token is not None:
                        slots.release(token)
            except Exception:
                log.exception("erreur de la boucle (Redis indisponible ?), nouvel essai dans 5 s")
                stop.wait(5)

    threads = [threading.Thread(target=loop, args=(i == 0,), name=f"{name}-{i}", daemon=True)
               for i in range(max(1, concurrency))]
    for t in threads:
        t.start()
    log.info("file %r : %d fil(s) de traitement", name, len(threads))
    while any(t.is_alive() for t in threads):
        for t in threads:
            t.join(timeout=1)
