"""Boucle commune des workers : N fils de traitement, reprise des tâches abandonnées, arrêt propre."""
import logging
import signal
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager

from mam import metrics, tracing
from mam.logs import log_context
from mam.queue import Task, TaskQueue

log = logging.getLogger("mam.runner")
RECOVER_EVERY_SECONDS = 30


@contextmanager
def _measured(name: str, task: Task):
    """Durée et tâches en cours (métriques), span de la tâche rattaché à sa trace d'origine."""
    started = time.monotonic()
    metrics.TASKS_IN_PROGRESS.labels(name).inc()
    try:
        with tracing.task_span(name, task.type, task.asset_id, task.attempts + 1, task.trace):
            yield
    finally:
        metrics.TASKS_IN_PROGRESS.labels(name).dec()
        metrics.TASK_DURATION.labels(name, task.type).observe(time.monotonic() - started)


@contextmanager
def _keep_visible(queue: TaskQueue, task: Task):
    """Tant que la tâche est traitée, son échéance de visibilité est repoussée (tiers du délai) : un job
    plus long que TASK_VISIBILITY_TIMEOUT (proxy en direct, pivot) n'est pas repris en double. Si le
    worker meurt, plus de renouvellement : la tâche est reprise après le délai, comme avant."""
    done = threading.Event()
    period = max(1.0, queue.visibility_timeout / 3)

    def beat() -> None:
        while not done.wait(period):
            try:
                if not queue.touch(task):
                    return
            except Exception:
                log.warning("échéance de la tâche en cours non prolongée (Redis injoignable) : elle pourra être reprise par un autre worker", exc_info=True, extra={"event": "task_lease_renew_failed", "action": "si le message se répète : vérifier le service Redis"})
    thread = threading.Thread(target=beat, name=f"visible-{task.id}", daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join(5)


def run_workers(queue: TaskQueue, name: str, handle: Callable[[Task], None], concurrency: int = 1,
                stop: threading.Event | None = None, slots=None, live_queue: str | None = None) -> None:
    """Bloque jusqu'à SIGTERM/SIGINT. Chaque fil traite une tâche à la fois : au plus
    `concurrency` traitements simultanés dans ce processus. `stop` permet un arrêt programmé (tests).
    `slots` (mam.ffmpeg_slots.SlotPool) : limite globale partagée ; un fil ne prend une tâche qu'après
    avoir obtenu une place, sinon la tâche reste en attente dans la file.
    `live_queue` : file des proxys en direct (jobs longs, le direct n'attend pas) : servie en premier tant que le
    quota des places « live » le permet (SlotPool.live_limit, jamais toutes les places) ; sinon la file `name`."""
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
                    if live_queue:
                        queue.recover_stale(live_queue)
                    last_recover = time.monotonic()
                token, qname = None, name
                if slots is not None:
                    # Un fil inoccupé ne garde jamais de place : sinon les places FFmpeg seraient prises en permanence
                    # par des fils qui attendent une tâche, au détriment des autres demandeurs (envois « Send to »).
                    if live_queue and queue.waiting(live_queue) > 0:
                        token = slots.try_acquire("live")          # refusée si le quota « live » est atteint
                        if token is not None:
                            qname = live_queue
                    if token is None:
                        if queue.waiting(name) == 0:
                            stop.wait(1)
                            continue
                        token = slots.try_acquire()
                        if token is None:      # limite globale atteinte : la tâche attend dans la file
                            stop.wait(1)
                            continue
                elif live_queue and queue.waiting(live_queue) > 0:
                    qname = live_queue
                try:
                    task = queue.reserve(qname, timeout=1 if token is not None else 5)
                    if task is not None:
                        with log_context(queue=qname, task=task.type, asset_id=task.asset_id, attempt=task.attempts + 1), \
                                _keep_visible(queue, task), _measured(qname, task):
                            if token is not None:
                                with slots.hold(token):
                                    handle(task)
                            else:
                                handle(task)
                finally:
                    if token is not None:
                        slots.release(token)
            except Exception:
                log.exception("worker en pause : lecture de la file impossible (Redis injoignable ?), nouvel essai dans 5 s", extra={"event": "worker_loop_error", "action": "si le message se répète : vérifier le service Redis"})
                stop.wait(5)

    threads = [threading.Thread(target=loop, args=(i == 0,), name=f"{name}-{i}", daemon=True)
               for i in range(max(1, concurrency))]
    for t in threads:
        t.start()
    log.info("worker démarré : file « %s », %d fil(s) de traitement", name, len(threads),
             extra={"event": "worker_started", "queue": name, "threads": len(threads)})
    while any(t.is_alive() for t in threads):
        for t in threads:
            t.join(timeout=1)
