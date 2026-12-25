"""Limite globale des conteneurs FFmpeg actifs, partagée par tous les workers et réplicas (Redis).

- **24 au maximum par serveur**, places GPU comprises : `FFMPEG_MAX_CONTAINERS` peut la réduire, une valeur supérieure
  est ramenée à 24.
- Protection contre la surcharge : la limite effective est aussi bornée par la mémoire et les CPU du
  serveur (au plus 80 % de la mémoire et 100 % des CPU réservés par les conteneurs).
- Chaque place est un **bail** à durée limitée, renouvelé pendant le job : si un worker s'arrête
  brutalement, sa place se libère d'elle-même à l'expiration du bail (pas de place perdue).
- Un worker ne prend une tâche dans la file qu'après avoir obtenu une place : les jobs excédentaires
  restent en attente dans la file et démarrent dès qu'une place se libère.
- **Quota des proxys en direct** : un job de proxy en direct occupe sa place pendant toute la réception (plusieurs
  minutes à plusieurs heures). Ils ne peuvent prendre que `limite − 1` places (1 si la limite vaut 1) : il reste
  toujours une place pour les vignettes, proxys et formats pivot (constaté au test de charge : 2 ingest prenaient
  les 2 places et bloquaient tous les autres traitements pendant toute la réception).
- **Plusieurs nœuds FFmpeg** (Swarm, `MAM_NODE`) : la limite globale (`FFMPEG_MAX_CONTAINERS`, plus les places GPU de
  chaque nœud ; 4 nœuds × 24 au plus) vaut pour tout le cluster, et chaque nœud a en plus sa propre limite (`node_limit` : ressources de ce nœud, calculées par son
  lanceur). Une place n'est accordée que si les deux le permettent, dans le même script Redis (atomique).
"""
import logging
import math
import threading
import time
import uuid
from contextlib import contextmanager

log = logging.getLogger("mam.ffmpeg_slots")

ABSOLUTE_MAX = 24                         # par serveur, places CPU et GPU confondues
MAX_NODES = 4                             # workers FFmpeg au plus (scripts/install.sh --worker)
CLUSTER_MAX = ABSOLUTE_MAX * MAX_NODES
KEY = "mam:ffmpeg:slots"
LIVE_KEY = "mam:ffmpeg:slots:live"        # sous-ensemble des baux : jobs de proxy en direct (quota)
NODE_KEY = "mam:ffmpeg:slots:node:"       # + nom du nœud : sous-ensemble des baux de ce nœud (limite par nœud)
MEMORY_SHARE = 0.8

# ZSET : membre = bail, score = expiration (horloge Redis, commune à tous les workers). KEYS[2] : baux des jobs de
# proxy en direct (aussi présents dans KEYS[1]) ; KEYS[3] : baux du nœud. ARGV : limite, bail, jeton, quota live
# (-1 : job ordinaire), limite du nœud (-1 : pas de limite par nœud, un seul nœud FFmpeg).
_ACQUIRE = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then return 0 end
local node = tonumber(ARGV[5])
if node >= 0 and redis.call('ZCARD', KEYS[3]) >= node then return 0 end
if node >= 0 then redis.call('ZADD', KEYS[3], now + tonumber(ARGV[2]), ARGV[3]) end
local live = tonumber(ARGV[4])
if live >= 0 then
  if redis.call('ZCARD', KEYS[2]) >= live then return 0 end
  redis.call('ZADD', KEYS[2], now + tonumber(ARGV[2]), ARGV[3])
end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[2]), ARGV[3])
return 1
"""
_RENEW = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
if redis.call('ZSCORE', KEYS[1], ARGV[2]) then
  redis.call('ZADD', KEYS[1], now + tonumber(ARGV[1]), ARGV[2])
  if redis.call('ZSCORE', KEYS[2], ARGV[2]) then redis.call('ZADD', KEYS[2], now + tonumber(ARGV[1]), ARGV[2]) end
  if redis.call('ZSCORE', KEYS[3], ARGV[2]) then redis.call('ZADD', KEYS[3], now + tonumber(ARGV[1]), ARGV[2]) end
  return 1
end
return 0
"""
_ACTIVE = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
return redis.call('ZCARD', KEYS[1])
"""


def parse_memory(value: str) -> int:
    """« 768m », « 1g », « 1024k » ou un nombre d'octets → octets."""
    v = value.strip().lower()
    units = {"k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}
    return int(float(v[:-1]) * units[v[-1]]) if v and v[-1] in units else int(v)


def effective_limit(configured: int, container_memory: int | None = None, container_cpus: float | None = None,
                    host_memory: int | None = None, host_cpus: int | None = None, nodes: int = 1) -> int:
    """Limite appliquée à un serveur : configurée (total des `nodes` serveurs), ramenée entre 1 et 24, puis bornée par les ressources du serveur."""
    limit = max(1, min(ABSOLUTE_MAX, int(configured)))
    if configured > ABSOLUTE_MAX * max(1, nodes):
        log.warning("configuration : FFMPEG_MAX_CONTAINERS=%s dépasse le maximum, %d conteneurs FFmpeg simultanés au plus", configured, ABSOLUTE_MAX * max(1, nodes), extra={"event": "ffmpeg_limit_capped", "action": "corriger FFMPEG_MAX_CONTAINERS (24 au plus par serveur)"})
    if host_memory and container_memory:
        limit = min(limit, max(1, math.floor(host_memory * MEMORY_SHARE / container_memory)))
    if host_cpus and container_cpus:
        limit = min(limit, max(1, math.floor(host_cpus / container_cpus)))
    return limit


def live_quota(limit: int, configured: int | None = None) -> int:
    """Places au plus pour les proxys en direct : `limite − 1` (au moins 1), éventuellement réduit par
    FFMPEG_LIVE_MAX ; jamais toutes les places quand il y en a plusieurs."""
    cap = max(1, limit - 1)
    return cap if not configured or configured <= 0 else max(1, min(cap, int(configured)))


class SlotPool:
    def __init__(self, redis_client, limit: int, lease_seconds: int = 60, live_limit: int | None = None,
                 node: str | None = None, node_limit: int | None = None):
        most = CLUSTER_MAX if node else ABSOLUTE_MAX
        if not 1 <= limit <= most:
            raise ValueError(f"limite hors bornes (1 à {most}) : {limit}")
        if node and not 1 <= (node_limit or 0) <= ABSOLUTE_MAX:
            raise ValueError(f"limite du nœud hors bornes (1 à {ABSOLUTE_MAX}) : {node_limit}")
        self.r = redis_client
        self.limit = limit
        self.node = node or None
        self.node_limit = min(int(node_limit), limit) if self.node else None
        self.node_key = NODE_KEY + self.node if self.node else NODE_KEY + "-"
        # Quota des proxys en direct : sur les places que ce nœud peut réellement obtenir.
        self.live_limit = live_quota(self.node_limit or limit, live_limit)
        self.lease = lease_seconds
        self._tokens: set[str] = set()        # places de ce processus, rendues d'un coup à l'arrêt (release_all)
        self._held = threading.local()        # place tenue par ce fil (hold), rendue pendant une attente (pause)
        self._acquire = self.r.register_script(_ACQUIRE)
        self._renew = self.r.register_script(_RENEW)
        self._active = self.r.register_script(_ACTIVE)

    def try_acquire(self, kind: str = "default") -> str | None:
        """Une place, ou None si la limite globale est atteinte ; `kind="live"` : aussi refusée si le quota des
        proxys en direct est atteint."""
        token = uuid.uuid4().hex
        quota = self.live_limit if kind == "live" else -1
        node = self.node_limit if self.node else -1
        ok = self._acquire(keys=[KEY, LIVE_KEY, self.node_key], args=[self.limit, self.lease, token, quota, node])
        if ok != 1:
            return None
        self._tokens.add(token)
        return token

    def renew(self, token: str) -> bool:
        return self._renew(keys=[KEY, LIVE_KEY, self.node_key], args=[self.lease, token]) == 1

    def release(self, token: str) -> None:
        pipe = self.r.pipeline()
        pipe.zrem(KEY, token)
        pipe.zrem(LIVE_KEY, token)
        pipe.zrem(self.node_key, token)
        pipe.execute()
        self._tokens.discard(token)

    def release_all(self) -> int:
        """Arrêt du service : rend tout de suite les places encore tenues, sans attendre l'expiration des baux (60 s)."""
        tokens = list(self._tokens)
        for token in tokens:
            self.release(token)
        return len(tokens)

    def active(self) -> int:
        return int(self._active(keys=[KEY]))

    @contextmanager
    def hold(self, token: str):
        """Renouvelle le bail tant que le bloc s'exécute, puis libère la place (même en cas d'erreur)."""
        stop = threading.Event()
        held = {"token": token}
        outer, self._held.current = getattr(self._held, "current", None), held

        def heartbeat() -> None:
            while not stop.wait(self.lease / 3):
                try:
                    current = held["token"]
                    if current and not self.renew(current) and held["token"] == current:      # sinon : rendue par pause()
                        log.warning("place FFmpeg perdue (bail expiré pendant le job) : la limite globale de conteneurs peut être dépassée brièvement", extra={"event": "ffmpeg_slot_lost", "action": "si le message se répète : vérifier la charge du worker et la latence de Redis"})
                except Exception:
                    log.warning("renouvellement de la place FFmpeg impossible (Redis injoignable) : nouvel essai", exc_info=True, extra={"event": "ffmpeg_slot_renew_failed", "action": "si le message se répète : vérifier le service Redis"})

        thread = threading.Thread(target=heartbeat, name="ffmpeg-slot-heartbeat", daemon=True)
        thread.start()
        try:
            yield token
        finally:
            stop.set()
            thread.join(timeout=2)
            self._held.current = outer
            try:
                if held["token"]:
                    self.release(held["token"])
            except Exception:
                log.warning("place FFmpeg non libérée (Redis injoignable) : elle se libérera seule à l'expiration du bail (60 s)", exc_info=True, extra={"event": "ffmpeg_slot_release_failed"})

    @contextmanager
    def pause(self, kind: str = "default", poll: float = 0.5, sleep=time.sleep):
        """Rend la place tenue par ce fil (hold) pendant le bloc, puis en reprend une. Un traitement qui attend le lanceur
        ne garde rien : constaté en test de charge, des proxys en attente d'une place GPU gardaient toutes les places, et
        les travaux des workflows restaient bloqués 16 minutes devant des places CPU libres."""
        held = getattr(self._held, "current", None)
        if held is None or not held["token"]:
            yield
            return
        token, held["token"] = held["token"], None
        self.release(token)
        yield
        while (token := self.try_acquire(kind)) is None:
            sleep(poll)
        held["token"] = token
