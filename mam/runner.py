"""Boucle commune des workers : N fils de traitement, reprise des tâches abandonnées, arrêt propre."""
import json
import logging
import secrets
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
OUTAGE_PAUSE_SECONDS = 5
# Battement de cœur des workers (page Activité, GET /system/workers) : une clé par instance, rafraîchie toutes les
# HEARTBEAT_EVERY_SECONDS et expirant seule après HEARTBEAT_TTL_SECONDS (instance arrêtée brutalement).
WORKER_KEY_PREFIX = "mam:worker:"
HEARTBEAT_EVERY_SECONDS = 15
HEARTBEAT_TTL_SECONDS = 60


def service_for_queue(name: str) -> str:
    """Service propriétaire d'une file (index → indexer, derive → transcoder, search → search-sync)."""
    return next((service for service, queues in metrics.SERVICE_QUEUES.items() if name in queues), name)


class _Heartbeat:
    """Publie l'état de cette instance dans Redis : aucun nom d'hôte ni adresse, un identifiant aléatoire."""

    def __init__(self, queue: TaskQueue, service: str, threads: int):
        self.queue, self.service, self.threads = queue, service, threads
        self.key = f"{WORKER_KEY_PREFIX}{service}:{secrets.token_hex(4)}"
        self.started_at = time.time()
        self._busy, self._lock = 0, threading.Lock()

    @contextmanager
    def busy(self):
        with self._lock:
            self._busy += 1
        try:
            yield
        finally:
            with self._lock:
                self._busy -= 1

    def beat(self) -> None:
        with self._lock:
            busy = self._busy
        payload = {"service": self.service, "started_at": self.started_at, "beat_at": time.time(),
                   "threads": self.threads, "busy": busy}
        self.queue.r.set(self.key, json.dumps(payload), ex=HEARTBEAT_TTL_SECONDS)

    def safe_beat(self) -> None:
        try:
            self.beat()
        except Exception:
            log.warning("état du worker non publié (Redis injoignable) : la page Activité peut le montrer arrêté",
                        exc_info=True, extra={"event": "worker_heartbeat_failed",
                                              "action": "si le message se répète : vérifier le service Redis"})

    def run(self, stop: threading.Event) -> None:
        """Battements suivants (le premier est publié avant le démarrage des fils de traitement)."""
        while not stop.wait(HEARTBEAT_EVERY_SECONDS):
            self.safe_beat()

    def clear(self) -> None:
        try:
            self.queue.r.delete(self.key)
        except Exception:
            pass   # la clé expirera seule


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
    """Tant que la tâche est traitée, son échéance de visibilité est repoussée (toutes les 20 s) : un job
    plus long que TASK_VISIBILITY_TIMEOUT (proxy en direct, pivot) n'est pas repris en double. Si le
    worker meurt, plus de renouvellement : la tâche est reprise après le délai, comme avant."""
    done = threading.Event()
    period = max(1.0, min(20.0, queue.visibility_timeout / 3))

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
                stop: threading.Event | None = None, slots=None, live_queue: str | None = None,
                service: str | None = None, healthy: Callable[[], bool] | None = None) -> None:
    """Bloque jusqu'à SIGTERM/SIGINT. Chaque fil traite une tâche à la fois : au plus
    `concurrency` traitements simultanés dans ce processus. `stop` permet un arrêt programmé (tests).
    `slots` (mam.ffmpeg_slots.SlotPool) : limite globale partagée ; un fil ne prend une tâche qu'après
    avoir obtenu une place, sinon la tâche reste en attente dans la file.
    `live_queue` : file des proxys en direct (jobs longs, le direct n'attend pas) : servie en premier tant que le
    quota des places « live » le permet (SlotPool.live_limit, jamais toutes les places) ; sinon la file `name`.
    `service` : nom publié par le battement de cœur (défaut : déduit de la file).
    `healthy` : base, stockage… répondent ? Après une tâche interrompue par une panne (TaskQueue.fail(outage=True)), aucune
    tâche n'est prise tant que la réponse est non : sinon toutes les tâches en attente useraient leurs essais."""
    stop = stop or threading.Event()
    heartbeat = _Heartbeat(queue, service or service_for_queue(name), max(1, concurrency))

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
                if queue.outage.is_set():
                    stop.wait(OUTAGE_PAUSE_SECONDS)
                    if healthy is not None and not healthy():
                        continue
                    queue.outage.clear()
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
                                _keep_visible(queue, task), _measured(qname, task), heartbeat.busy():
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
                # Redis de retour : les tâches en cours signalent d'abord qu'elles vivent (20 s), avant toute reprise.
                last_recover = time.monotonic()
                stop.wait(5)

    threads = [threading.Thread(target=loop, args=(i == 0,), name=f"{name}-{i}", daemon=True)
               for i in range(max(1, concurrency))]
    heartbeat.safe_beat()
    for t in threads:
        t.start()
    beat = threading.Thread(target=heartbeat.run, args=(stop,), name=f"{name}-heartbeat", daemon=True)
    beat.start()
    log.info("worker démarré : file « %s », %d fil(s) de traitement", name, len(threads),
             extra={"event": "worker_started", "queue": name, "threads": len(threads)})
    while any(t.is_alive() for t in threads):
        for t in threads:
            t.join(timeout=1)
    beat.join(5)
    heartbeat.clear()
