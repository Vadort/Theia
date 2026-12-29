"""État des accélérations GPU et des ressources FFmpeg, publié par le transcoder pour l'interface (Activité,
Paramètres → Contrôle PAD). Lu dans Redis par l'API, qui ne parle pas au lanceur de conteneurs.

Clé `mam:accel` (hachage) : `nvenc`, `opencl` et `cuda` (Whisper) → {available, reason, checked_at} (dernière vérification réelle,
voir mam.transcoder.nvenc et mam.transcoder.opencl) ; `resources` → {container_cpus, qc_threads, effective_limit,
host_cpus, runner} ; `gpu` → {models, driver} (cartes NVIDIA vues par le pilote de ce serveur, liste vide : aucune). Aucune donnée sensible : raisons lisibles, sans chemin ni secret.

Plusieurs workers : `mam:accel` garde le dernier qui a publié ; chacun écrit aussi les siens dans `mam:accel:node:NOM` (mêmes
entrées), et `mam:accel:alive:NOM` expire quand il ne répond plus. Un essai demandé est fait par tous les workers en ligne.
"""
import glob
import json
import logging
import re
import threading
import time
import uuid

from mam import metrics
from mam.config import get_settings

log = logging.getLogger("mam.transcoder.accel")
KEY = "mam:accel"
REFRESH_KEY = "mam:accel:refresh"      # nouvel essai demandé depuis l'interface (identifiant de la demande)
REFRESH_SECONDS = 60             # au-delà, la demande est abandonnée
TTL_SECONDS = 7 * 86400          # entrées oubliées si le transcoder ne tourne plus depuis longtemps
NODES_KEY = "mam:accel:nodes"          # noms des nœuds qui ont publié
NODE_KEY, ALIVE_KEY = "mam:accel:node:", "mam:accel:alive:"
NODE_TTL_SECONDS = 86400         # worker arrêté : affiché « hors ligne » un jour, puis oublié
ALIVE_SECONDS, BEAT_SECONDS = 20, 5
FIELDS = ("nvenc", "opencl", "cuda", "resources", "gpu", "refresh")


def node_name() -> str:
    return get_settings().mam_node or "local"


def _write(redis, values: dict, node: str) -> None:
    """Écrit l'état dans la clé commune (dernier worker qui publie) et dans celle du nœud."""
    pipe = redis.pipeline()
    pipe.hset(KEY, mapping=values)
    pipe.expire(KEY, TTL_SECONDS)
    pipe.hset(NODE_KEY + node, mapping=values)
    pipe.expire(NODE_KEY + node, NODE_TTL_SECONDS)
    pipe.sadd(NODES_KEY, node)
    pipe.execute()


def beat(redis, node: str, seconds: int = ALIVE_SECONDS) -> None:
    pipe = redis.pipeline()
    pipe.set(ALIVE_KEY + node, "1", ex=seconds)
    pipe.expire(NODE_KEY + node, NODE_TTL_SECONDS)
    pipe.execute()


def detect_gpu(root: str = "/proc/driver/nvidia") -> dict:
    """Cartes NVIDIA vues par le pilote du serveur (lisible depuis un conteneur, sans accès au GPU) : modèles et pilote."""
    models, driver = [], None
    for path in sorted(glob.glob(f"{root}/gpus/*/information")):
        try:
            with open(path) as f:
                models += [line.split(":", 1)[1].strip() for line in f if line.startswith("Model:")]
        except OSError:
            continue
    try:
        with open(f"{root}/version") as f:
            found = re.search(r"\b\d{3,}\.\d+(?:\.\d+)?\b", f.readline())
            driver = found.group(0) if found else None
    except OSError:
        pass
    return {"models": models, "driver": driver if models else None}


def gpu_responding(state: dict) -> bool:
    """False : le pilote liste encore la carte, mais plus aucun essai réel ne la trouve (carte décrochée du bus : /proc ne
    change pas avant le redémarrage du serveur). Un seul essai réussi suffit à dire qu'elle répond."""
    checks = [c for c in (state.get(name) for name in ("nvenc", "opencl", "cuda")) if c]
    return any(c.get("available") for c in checks) or not any("carte décrochée" in str(c.get("reason")) for c in checks)


def publisher(redis, name: str, node: str | None = None):
    """Rappel `on_status` d'un NvencDetector : publie chaque nouveau statut."""
    node = node or node_name()

    def publish(status) -> None:
        _write(redis, {name: json.dumps({"available": bool(status.available), "reason": str(status.reason)[:400],
                                         "checked_at": float(status.checked_at or time.time())})}, node)
    return publish


def publish_resources(redis, **values) -> None:
    try:
        _write(redis, {"resources": json.dumps({**values, "published_at": time.time()}), "gpu": json.dumps(detect_gpu())}, node_name())
    except Exception:
        log.warning("ressources FFmpeg non publiées pour l'interface (Redis injoignable)", exc_info=True,
                    extra={"event": "accel_resources_not_published"})


def request_refresh(redis) -> str:
    """Demande un nouvel essai réel du GPU au transcoder ; une demande déjà en cours est partagée."""
    token = uuid.uuid4().hex
    if redis.set(REFRESH_KEY, token, nx=True, ex=REFRESH_SECONDS):
        return token
    current = redis.get(REFRESH_KEY)
    return (current.decode() if isinstance(current, bytes) else current) or token


def _finish_refresh(redis, token: str) -> None:
    """Demande terminée quand tous les workers en ligne ont fait leurs essais : le dernier publie le résultat commun."""
    online = [n for n in _nodes(redis) if n["online"]]
    if any((n["refresh"] or {}).get("id") != token for n in online):
        return
    pipe = redis.pipeline()
    pipe.hset(KEY, "refresh", json.dumps({"id": token, "done": all(n["refresh"]["done"] for n in online)}))
    pipe.delete(REFRESH_KEY)
    pipe.execute()


def serve_refresh(redis, checks: list, stop, every: float = 2, retry: float = 5, node: str | None = None) -> None:
    """Fil du transcoder : fait les essais demandés, puis publie `refresh` = {id, done}. `checks` : fonctions renvoyant
    False tant que rien n'a pu être vérifié (lanceur qui redémarre, conteneurs tous occupés)."""
    node = node or node_name()
    served, next_beat = None, 0.0
    while not stop.wait(every):
        try:
            if time.monotonic() >= next_beat:
                beat(redis, node)
                next_beat = time.monotonic() + BEAT_SECONDS
            token = redis.get(REFRESH_KEY)
            token = token.decode() if isinstance(token, bytes) else token
            if not token:
                continue
            if token == served:                      # fait ici ; un autre worker a pu s'arrêter avant de répondre
                _finish_refresh(redis, token)
                continue
            beat(redis, node, REFRESH_SECONDS + ALIVE_SECONDS)       # pas de battement pendant les essais
            until, pending = time.monotonic() + REFRESH_SECONDS - 15, list(checks)
            while True:
                pending = [c for c in pending if not c()]
                if not pending or time.monotonic() >= until or stop.wait(retry):
                    break
            _write(redis, {"gpu": json.dumps(detect_gpu())}, node)
            redis.hset(NODE_KEY + node, "refresh", json.dumps({"id": token, "done": not pending}))
            beat(redis, node)
            served = token
            _finish_refresh(redis, token)
        except Exception:
            log.warning("nouvel essai du GPU non fait : prochaine demande", exc_info=True, extra={"event": "accel_refresh_failed"})


def start_refresh(redis, checks: list, stop) -> None:
    threading.Thread(target=serve_refresh, args=(redis, checks, stop), name="accel-refresh", daemon=True).start()


def publish_gpu_usage(rows: list[dict], node: str) -> None:
    """Mesures de la carte pour Prometheus ; ce qui n'est plus mesuré disparaît, jamais de valeur figée."""
    for key, gauge in metrics.GPU.items():
        gauge.clear()
        for row in rows:
            if row.get(key) is not None:
                gauge.labels(node, row["index"], row["name"]).set(row[key] / 100 if key in ("utilization", "encoder", "decoder") else row[key])


def watch_gpu(usage, node: str, stop, every: float = 15) -> None:
    while not stop.wait(every):
        try:
            rows = usage()
        except Exception:                            # lanceur qui redémarre : mesures absentes, jamais une panne
            rows = []
        publish_gpu_usage(rows, node)


def _nodes(redis) -> list[dict]:
    """État de chaque worker, par nom : {node, online, nvenc, opencl, cuda, resources, gpu, refresh}."""
    names = sorted(n.decode() if isinstance(n, bytes) else n for n in redis.smembers(NODES_KEY))
    if not names:
        return []
    pipe = redis.pipeline()
    for n in names:
        pipe.hgetall(NODE_KEY + n)
        pipe.exists(ALIVE_KEY + n)
    got = pipe.execute()
    return [{"node": n, "online": bool(got[2 * i + 1]), **_decode(got[2 * i])} for i, n in enumerate(names) if got[2 * i]]


def read(redis) -> dict:
    """{nvenc, opencl, cuda, resources, gpu} : chaque entrée absente vaut None (transcoder pas encore démarré).
    `nodes` : les mêmes, worker par worker."""
    return {**_decode(redis.hgetall(KEY) or {}), "nodes": _nodes(redis)}


def _decode(raw: dict) -> dict:
    out = {}
    for name in FIELDS:
        value = raw.get(name) if name in raw else raw.get(name.encode())
        try:
            out[name] = json.loads(value) if value else None
        except (TypeError, ValueError):
            out[name] = None
    return out
