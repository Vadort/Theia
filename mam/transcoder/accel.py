"""État des accélérations GPU et des ressources FFmpeg, publié par le transcoder pour l'interface (Activité,
Paramètres → Contrôle PAD). Lu dans Redis par l'API, qui ne parle pas au lanceur de conteneurs.

Clé `mam:accel` (hachage) : `nvenc`, `opencl` et `cuda` (Whisper) → {available, reason, checked_at} (dernière vérification réelle,
voir mam.transcoder.nvenc et mam.transcoder.opencl) ; `resources` → {container_cpus, qc_threads, effective_limit,
host_cpus, runner} ; `gpu` → {models, driver} (cartes NVIDIA vues par le pilote de ce serveur, liste vide : aucune). Aucune donnée sensible : raisons lisibles, sans chemin ni secret.
"""
import glob
import json
import logging
import re
import threading
import time
import uuid

from mam import metrics

log = logging.getLogger("mam.transcoder.accel")
KEY = "mam:accel"
REFRESH_KEY = "mam:accel:refresh"      # nouvel essai demandé depuis l'interface (identifiant de la demande)
REFRESH_SECONDS = 60             # au-delà, la demande est abandonnée
TTL_SECONDS = 7 * 86400          # entrées oubliées si le transcoder ne tourne plus depuis longtemps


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


def publisher(redis, name: str):
    """Rappel `on_status` d'un NvencDetector : publie chaque nouveau statut."""
    def publish(status) -> None:
        redis.hset(KEY, name, json.dumps({"available": bool(status.available), "reason": str(status.reason)[:400],
                                          "checked_at": float(status.checked_at or time.time())}))
        redis.expire(KEY, TTL_SECONDS)
    return publish


def publish_resources(redis, **values) -> None:
    try:
        redis.hset(KEY, "resources", json.dumps({**values, "published_at": time.time()}))
        redis.hset(KEY, "gpu", json.dumps(detect_gpu()))
        redis.expire(KEY, TTL_SECONDS)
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


def serve_refresh(redis, checks: list, stop, every: float = 2, retry: float = 5) -> None:
    """Fil du transcoder : fait les essais demandés, puis publie `refresh` = {id, done}. `checks` : fonctions renvoyant
    False tant que rien n'a pu être vérifié (lanceur qui redémarre, conteneurs tous occupés)."""
    while not stop.wait(every):
        try:
            token = redis.get(REFRESH_KEY)
            if not token:
                continue
            token = token.decode() if isinstance(token, bytes) else token
            until, pending = time.monotonic() + REFRESH_SECONDS - 15, list(checks)
            while True:
                pending = [c for c in pending if not c()]
                if not pending or time.monotonic() >= until or stop.wait(retry):
                    break
            redis.hset(KEY, mapping={"gpu": json.dumps(detect_gpu()), "refresh": json.dumps({"id": token, "done": not pending})})
            redis.delete(REFRESH_KEY)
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


def read(redis) -> dict:
    """{nvenc, opencl, cuda, resources, gpu} : chaque entrée absente vaut None (transcoder pas encore démarré)."""
    raw = redis.hgetall(KEY) or {}
    out = {}
    for name in ("nvenc", "opencl", "cuda", "resources", "gpu", "refresh"):
        value = raw.get(name) if name in raw else raw.get(name.encode())
        try:
            out[name] = json.loads(value) if value else None
        except (TypeError, ValueError):
            out[name] = None
    return out
