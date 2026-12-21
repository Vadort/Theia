"""État des accélérations GPU et des ressources FFmpeg, publié par le transcoder pour l'interface (Activité,
Paramètres → Contrôle PAD). Lu dans Redis par l'API, qui ne parle pas au lanceur de conteneurs.

Clé `mam:accel` (hachage) : `nvenc`, `opencl` et `cuda` (Whisper) → {available, reason, checked_at} (dernière vérification réelle,
voir mam.transcoder.nvenc et mam.transcoder.opencl) ; `resources` → {container_cpus, qc_threads, effective_limit,
host_cpus, runner}. Aucune donnée sensible : raisons lisibles, sans chemin ni secret.
"""
import json
import logging
import time

log = logging.getLogger("mam.transcoder.accel")
KEY = "mam:accel"
TTL_SECONDS = 7 * 86400          # entrées oubliées si le transcoder ne tourne plus depuis longtemps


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
        redis.expire(KEY, TTL_SECONDS)
    except Exception:
        log.warning("ressources FFmpeg non publiées pour l'interface (Redis injoignable)", exc_info=True,
                    extra={"event": "accel_resources_not_published"})


def read(redis) -> dict:
    """{nvenc, opencl, resources} : chaque entrée absente vaut None (transcoder pas encore démarré)."""
    raw = redis.hgetall(KEY) or {}
    out = {}
    for name in ("nvenc", "opencl", "cuda", "resources"):
        value = raw.get(name) if name in raw else raw.get(name.encode())
        try:
            out[name] = json.loads(value) if value else None
        except (TypeError, ValueError):
            out[name] = None
    return out
