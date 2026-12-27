"""File de tâches fiable sur Redis (sans Celery/RQ).

Clés, pour une file `name` :
- mam:q:{name}             tâches en attente (LPUSH / BLMOVE côté droit = FIFO)
- mam:q:{name}:low         tâches de fond en attente (proxys et vignettes des subclips), servies après les autres
- mam:q:{name}:processing  tâches prises par un worker
- mam:q:{name}:deadlines   hash tâche -> échéance de visibilité (timestamp)
- mam:q:{name}:failed      tâches abandonnées après TASK_MAX_RETRIES (JSON avec l'erreur)
- mam:dedup:{name}:{id}    verrou anti-doublon, posé à l'enqueue, levé à l'ack ou à l'abandon

Garanties :
- anti-doublon : une même tâche (type + asset) ne peut être en file ou en cours qu'une fois ;
- priorité : une tâche prioritaire (proxy en direct) est placée du côté pris en premier par les workers ;
- tâches de fond : prises quand la file ordinaire est vide, et une fois sur LOW_SHARE sinon (elles avancent toujours) ;
- tâches longues : le worker repousse l'échéance de visibilité tant qu'il travaille (`touch`) ;
- au moins une exécution : une tâche dont le worker meurt est reprise par `recover_stale`
  après TASK_VISIBILITY_TIMEOUT. Les traitements doivent donc être idempotents.
"""
import itertools
import json
import logging
import threading
import time
from dataclasses import dataclass
from functools import lru_cache

import redis

from mam import metrics, tracing
from mam.config import get_settings


log = logging.getLogger("mam.queue")
OUTAGE_RETRIES = 30     # essais d'une tâche interrompue par la panne d'un service (mam.outage), en plus de TASK_MAX_RETRIES
PATIENCE_SECONDS = 120  # fin d'une tâche pendant une coupure de Redis : réessayée, sinon le travail fait serait perdu et refait
LOW_SHARE = 5           # file ordinaire jamais vide : une tâche prise sur 5 est une tâche de fond
FAILED_LIST_MAX = 1000  # liste des échecs bornée (mémoire Redis)
FAILED_RECENT_SECONDS = 24 * 3600  # page Activité : seuls les échecs de moins de 24 h sont signalés

# KEYS: dedup, pending | ARGV: ttl, payload, priority ('1' : côté droit, pris en premier par BLMOVE)
_ENQUEUE = """
if redis.call('SET', KEYS[1], '1', 'NX', 'EX', ARGV[1]) then
  if ARGV[3] == '1' then redis.call('RPUSH', KEYS[2], ARGV[2]) else redis.call('LPUSH', KEYS[2], ARGV[2]) end
  return 1
end
return 0
"""

# KEYS: deadlines, dedup | ARGV: raw, deadline, ttl — seulement si la tâche est encore à nous
_TOUCH = """
if redis.call('HEXISTS', KEYS[1], ARGV[1]) == 1 then
  redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])
  redis.call('EXPIRE', KEYS[2], ARGV[3])
  return 1
end
return 0
"""

# KEYS: pending | ARGV: type, asset_id, niveau — tâche en attente replacée selon son niveau. Côté droit = prise en
# premier : elle se met derrière celles de niveau égal ou supérieur, devant toutes les autres. Le niveau est gardé dans la
# tâche (« priority »). Une tâche en cours ou absente n'est pas touchée.
_PRIORITIZE = """
local want, items, found = tonumber(ARGV[3]), redis.call('LRANGE', KEYS[1], 0, -1), nil
local levels = {}
for i, raw in ipairs(items) do
  local t = cjson.decode(raw)
  levels[i] = tonumber(t['priority'] or 0)
  if t['type'] == ARGV[1] and t['asset_id'] == ARGV[2] then found = i end
end
if not found then return 0 end
local task = cjson.decode(items[found])
if want > 0 then task['priority'] = want else task['priority'] = nil end
local payload = cjson.encode(task)
redis.call('LREM', KEYS[1], 1, items[found])
for i = #items, 1, -1 do
  if i ~= found and (levels[i] < want or (want == 0 and levels[i] == 0)) then
    redis.call('LINSERT', KEYS[1], 'AFTER', items[i], payload)
    return 1
  end
end
redis.call('LPUSH', KEYS[1], payload)
return 1
"""

# KEYS: low, pending | ARGV: type, asset_id, '1' pour déplacer — tâche de fond retrouvée, et passée dans la file ordinaire
_RAISE_LOW = """
for _, raw in ipairs(redis.call('LRANGE', KEYS[1], 0, -1)) do
  local t = cjson.decode(raw)
  if t['type'] == ARGV[1] and t['asset_id'] == ARGV[2] then
    if ARGV[3] == '1' then
      redis.call('LREM', KEYS[1], 1, raw)
      t['low'] = nil
      redis.call('LPUSH', KEYS[2], cjson.encode(t))
    end
    return 1
  end
end
return 0
"""

# KEYS: deadlines, processing. Échéance sans tâche en cours : posée par recover_stale() juste après la fin de la tâche. Rien
# ne la retirait, et la page Activité annonçait à tort une tâche « sans nouvelles ». reserve() déplace la tâche avant de
# poser l'échéance : une échéance seule est donc toujours un reste.
_DROP_ORPHANS = """
local n = 0
for _, raw in ipairs(redis.call('HKEYS', KEYS[1])) do
  if not redis.call('LPOS', KEYS[2], raw) then n = n + redis.call('HDEL', KEYS[1], raw) end
end
return n
"""

# KEYS: processing, deadlines, dedup | ARGV: raw
_ACK = """
local n = redis.call('LREM', KEYS[1], 1, ARGV[1])
redis.call('HDEL', KEYS[2], ARGV[1])
if n == 1 then redis.call('DEL', KEYS[3]) end
return n
"""

# KEYS: processing, deadlines, pending, failed, dedup | ARGV: raw, retry_payload ('' = abandon), failed_entry, max,
# '1' si la tâche est prioritaire (nouvel essai pris en premier)
_FAIL = """
local n = redis.call('LREM', KEYS[1], 1, ARGV[1])
redis.call('HDEL', KEYS[2], ARGV[1])
if n == 0 then return -1 end
if ARGV[2] ~= '' then
  if ARGV[5] == '1' then redis.call('RPUSH', KEYS[3], ARGV[2]) else redis.call('LPUSH', KEYS[3], ARGV[2]) end
  return 1
end
redis.call('LPUSH', KEYS[4], ARGV[3])
redis.call('LTRIM', KEYS[4], 0, tonumber(ARGV[4]) - 1)
redis.call('DEL', KEYS[5])
return 0
"""


@dataclass(frozen=True)
class Task:
    queue: str
    type: str
    asset_id: str
    attempts: int
    raw: str
    trace: dict | None = None          # contexte OpenTelemetry de la requête ou tâche d'origine
    low: bool = False                  # tâche de fond
    waits: int = 0                     # essais interrompus par la panne d'un service (non comptés comme des échecs)

    @property
    def id(self) -> str:
        return f"{self.type}:{self.asset_id}"


class TaskQueue:
    def __init__(self, client: redis.Redis, max_retries: int, visibility_timeout: int, dedup_ttl: int):
        self.r = client
        self.max_retries = max_retries
        self.visibility_timeout = visibility_timeout
        self.dedup_ttl = dedup_ttl
        self._turns = itertools.count(1)     # partage entre file ordinaire et tâches de fond (reserve)
        self.outage = threading.Event()      # service en panne constaté par une tâche : les fils attendent (mam.runner)
        # Opérations multi-clés atomiques : un crash ne peut pas laisser un verrou sans tâche.
        self._enqueue = client.register_script(_ENQUEUE)
        self._ack = client.register_script(_ACK)
        self._fail = client.register_script(_FAIL)
        self._touch = client.register_script(_TOUCH)
        self._drop_orphans = client.register_script(_DROP_ORPHANS)
        self._raise_low = client.register_script(_RAISE_LOW)
        self._prioritize = client.register_script(_PRIORITIZE)

    @staticmethod
    def _keys(name: str) -> tuple[str, str, str, str]:
        base = f"mam:q:{name}"
        return base, f"{base}:processing", f"{base}:deadlines", f"{base}:failed"

    @staticmethod
    def _low(name: str) -> str:
        return f"mam:q:{name}:low"

    @staticmethod
    def _dedup_key(name: str, task_id: str) -> str:
        return f"mam:dedup:{name}:{task_id}"

    @staticmethod
    def _encode(task_type: str, asset_id: str, attempts: int, trace_ctx: dict | None = None, level: int = 0, waits: int = 0,
                low: bool = False) -> str:
        data = {"type": task_type, "asset_id": asset_id, "attempts": attempts}
        if level:
            data["priority"] = level
        if low:
            data["low"] = True
        if waits:
            data["waits"] = waits
        if trace_ctx:
            data["trace"] = trace_ctx
        return json.dumps(data, sort_keys=True)

    def enqueue(self, name: str, task_type: str, asset_id: str, priority: bool = False, low: bool = False) -> bool:
        """Ajoute la tâche ; renvoie False si elle est déjà en file ou en cours. `priority` : prise avant
        les tâches déjà en attente (sans dépasser la limite des conteneurs FFmpeg, appliquée par les workers). `low` : tâche de fond,
        servie après la file ordinaire."""
        pending = self._low(name) if low else self._keys(name)[0]
        dedup = self._dedup_key(name, f"{task_type}:{asset_id}")
        # Span « producteur » : le contexte joint à la tâche en fait le parent du span « consommateur » du worker,
        # ce qui relie les deux services (graphe des services calculé par Alloy).
        with tracing.producer_span(name, task_type, asset_id) as span:
            added = bool(self._enqueue(keys=[dedup, pending],
                                       args=[self.dedup_ttl, self._encode(task_type, asset_id, 0, tracing.inject(), low=low),
                                             "1" if priority else "0"]))
            if span is not None:
                span.set_attribute("mam.task.enqueued", added)      # False : déjà en file ou en cours (anti-doublon)
            return added

    def prioritize(self, name: str, task_type: str, asset_id: str, level: int) -> bool:
        """Change le niveau de priorité (0 à 3, mam.priority) d'une tâche en attente ; False si elle n'attend pas.
        Une tâche de fond qui reçoit une priorité rejoint la file ordinaire."""
        if self._promote(name, task_type, asset_id, move=int(level) > 0) and int(level) <= 0:
            return True
        return bool(self._prioritize(keys=[self._keys(name)[0]], args=[task_type, asset_id, int(level)]))

    def _promote(self, name: str, task_type: str, asset_id: str, move: bool) -> bool:
        """Tâche de fond en attente ? `move` : passée dans la file ordinaire."""
        return bool(self._raise_low(keys=[self._low(name), self._keys(name)[0]], args=[task_type, asset_id, "1" if move else "0"]))

    def touch(self, task: Task) -> bool:
        """Repousse l'échéance de visibilité d'une tâche en cours (job long : proxy en direct, pivot). Sans
        effet si la tâche a déjà été reprise ailleurs. Un worker arrêté ne touche plus : reprise normale."""
        _, _, deadlines, _ = self._keys(task.queue)
        return bool(self._touch(keys=[deadlines, self._dedup_key(task.queue, task.id)],
                                args=[task.raw, time.time() + self.visibility_timeout, self.dedup_ttl]))

    def reserve(self, name: str, timeout: float = 5) -> Task | None:
        """Prend la prochaine tâche (bloquant jusqu'à `timeout` secondes)."""
        pending, processing, deadlines, _ = self._keys(name)
        # BLMOVE est atomique ; une commande bloquante ne peut pas être dans un script Lua.
        # Si le worker meurt avant HSET, recover_stale() pose l'échéance plus tard.
        # Tâches de fond : une fois sur LOW_SHARE, et dès que la file ordinaire est vide.
        low, raw = self._low(name), None
        for source in (low, pending) if next(self._turns) % LOW_SHARE == 0 else (pending, low):
            raw = raw or self.r.lmove(source, processing, "RIGHT", "LEFT")
        raw = raw or self.r.blmove(pending, processing, timeout, "RIGHT", "LEFT")
        if raw is None:
            return None
        self.r.hset(deadlines, raw, time.time() + self.visibility_timeout)
        data = json.loads(raw)
        return self._task(name, raw, data)

    @staticmethod
    def _task(name: str, raw: str, data: dict) -> Task:
        return Task(name, data["type"], data["asset_id"], data["attempts"], raw, data.get("trace"), bool(data.get("low")),
                    data.get("waits") or 0)

    def _patient(self, call):
        """Redis coupé au moment de noter la fin d'une tâche : nouvel essai toutes les 2 s, PATIENCE_SECONDS au plus."""
        end, told = time.monotonic() + PATIENCE_SECONDS, False
        while True:
            try:
                return call()
            except (redis.ConnectionError, redis.TimeoutError) as exc:
                if time.monotonic() >= end:
                    raise
                if not told:
                    told = True
                    log.warning("fin d'une tâche non notée (Redis injoignable) : nouvel essai", extra={"event": "queue_waiting_redis", "error": str(exc)[:200]})
                time.sleep(2)

    def ack(self, task: Task) -> None:
        """Tâche terminée avec succès (sans effet si elle a déjà été reprise ailleurs)."""
        _, processing, deadlines, _ = self._keys(task.queue)
        if self._patient(lambda: self._ack(keys=[processing, deadlines, self._dedup_key(task.queue, task.id)], args=[task.raw])):
            metrics.TASKS.labels(task.queue, task.type, "done").inc()

    def fail(self, task: Task, error: str, outage: bool = False) -> bool | None:
        """Échec : remet en file si des tentatives restent, sinon abandon.

        Renvoie True si la tâche est replanifiée, False si elle est abandonnée,
        None si elle ne nous appartient plus (déjà reprise par recover_stale) : ne rien faire.
        `outage` : interrompue par la panne d'un service ; ce n'est pas un échec de la tâche, et les fils attendent le
        retour du service avant d'en prendre une autre.
        """
        pending, processing, deadlines, failed = self._keys(task.queue)
        outage = outage and task.waits < OUTAGE_RETRIES
        attempts, waits = task.attempts + (0 if outage else 1), task.waits + (1 if outage else 0)
        if outage:
            self.outage.set()
        level = int(json.loads(task.raw).get("priority") or 0)
        retry = self._encode(task.type, task.asset_id, attempts, task.trace, level, waits, task.low) if attempts < self.max_retries else ""
        failed_entry = json.dumps({"type": task.type, "asset_id": task.asset_id, "attempts": attempts,
                                   "error": error[:2000], "failed_at": time.time()})
        result = self._patient(lambda: self._fail(keys=[processing, deadlines, self._low(task.queue) if task.low else pending, failed, self._dedup_key(task.queue, task.id)],
                                                  args=[task.raw, retry, failed_entry, FAILED_LIST_MAX, "1" if level else "0"]))
        if result != -1:
            metrics.TASKS.labels(task.queue, task.type, "retry" if result else "abandoned").inc()
        return None if result == -1 else bool(result)

    def recover_stale(self, name: str) -> int:
        """Reprend les tâches dont le worker n'a pas répondu à temps (comptées comme un échec)."""
        _, processing, deadlines, _ = self._keys(name)
        now = time.time()
        recovered = 0
        for raw in self.r.lrange(processing, 0, -1):
            deadline = self.r.hget(deadlines, raw)
            if deadline is None:
                # Worker mort entre BLMOVE et HSET : on lui accorde un délai complet.
                self.r.hsetnx(deadlines, raw, now + self.visibility_timeout)
                continue
            if float(deadline) < now:
                data = json.loads(raw)
                task = self._task(name, raw, data)
                # Script atomique : un seul processus gagne la reprise.
                if self.fail(task, "délai de visibilité dépassé (worker arrêté ?)") is not None:
                    recovered += 1
        self._drop_orphans(keys=[deadlines, processing])
        return recovered

    def failed(self, name: str, limit: int = 100) -> list[dict]:
        """Dernières tâches abandonnées, la plus récente en premier."""
        return [json.loads(x) for x in self.r.lrange(self._keys(name)[3], 0, limit - 1)]

    def ping(self) -> None:
        self.r.ping()

    def waiting(self, name: str) -> int:
        """Nombre de tâches en attente (lecture simple, sans réserver)."""
        return int(self.r.llen(self._keys(name)[0])) + int(self.r.llen(self._low(name)))

    def stats(self, name: str) -> dict[str, int]:
        _, processing, _, failed = self._keys(name)
        return {"pending": self.waiting(name), "processing": self.r.llen(processing), "failed": self.r.llen(failed)}

    def overview(self, name: str, now: float | None = None) -> dict:
        """État d'une file pour la page Activité : tâches en attente, en cours, abandonnées, en cours dont l'échéance
        de visibilité est dépassée (worker arrêté ou bloqué), abandonnées depuis moins de FAILED_RECENT_SECONDS
        (failed_recent : l'historique plus ancien n'est plus signalé) et ancienneté de la plus vieille tâche en cours (s).
        Même calcul que le collecteur Prometheus (mam.metrics), en une seule aller-retour Redis."""
        now = time.time() if now is None else now
        pending, processing, deadlines, failed = self._keys(name)
        pipe = self.r.pipeline()
        pipe.llen(pending)
        pipe.llen(self._low(name))
        pipe.llen(processing)
        pipe.llen(failed)
        pipe.hvals(deadlines)
        pipe.lrange(failed, 0, FAILED_LIST_MAX - 1)
        n_pending, n_low, n_processing, n_failed, values, entries = pipe.execute()
        values = [float(d) for d in values]
        return {"pending": int(n_pending) + int(n_low), "processing": int(n_processing), "failed": int(n_failed),
                "failed_recent": _count_recent(entries, now - FAILED_RECENT_SECONDS),
                "stale": sum(1 for d in values if d < now),
                "oldest_processing_seconds": round(max([now - (d - self.visibility_timeout) for d in values] or [0.0]), 1)}


def _count_recent(entries: list[str], since: float) -> int:
    """Échecs abandonnés après `since` (liste la plus récente en premier ; entrée illisible : ignorée)."""
    n = 0
    for raw in entries:
        try:
            at = float(json.loads(raw).get("failed_at", 0))
        except (TypeError, ValueError, AttributeError):
            continue
        if at < since:
            break
        n += 1
    return n


@lru_cache
def get_queue() -> TaskQueue:
    s = get_settings()
    # socket_timeout explicite et > attente de BLMOVE (reserve, 5 s) : avec redis-py 8, la lecture expirait
    # pendant l'attente bloquante et une tâche livrée à cet instant restait « en cours » jusqu'au visibility timeout.
    client = redis.Redis.from_url(s.redis_url, decode_responses=True, socket_connect_timeout=5, socket_timeout=30)
    return TaskQueue(client, s.task_max_retries, s.task_visibility_timeout, s.task_dedup_ttl)
