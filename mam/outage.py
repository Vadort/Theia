"""Panne d'un service (Redis, MinIO, PostgreSQL, lanceur FFmpeg, stockage réseau) ou vraie erreur d'un travail ?

Constaté aux tests de pannes (scripts/pannes) : Redis coupé 30 s, un travail épuisait ses trois essais en quelques secondes et
le workflow échouait pour de bon. Un travail interrompu par une panne attend maintenant, de plus en plus longtemps, et n'est
repris que lorsque Redis et le stockage des médias répondent."""
from __future__ import annotations

from datetime import timedelta

RECHECK = timedelta(seconds=15)          # service toujours arrêté : prochain contrôle
WAITING = "service momentanément injoignable : reprise automatique"


def is_outage(exc: BaseException | None) -> bool:
    import redis
    from elasticsearch import ApiError, TransportError
    from sqlalchemy.exc import InterfaceError, OperationalError

    from mam.storage import ObjectNotFound, RangeNotSatisfiable, StorageError
    from mam.transcoder.remote import LauncherError
    seen = 0
    while exc is not None and seen < 10:                 # erreur d'origine comprise (raise … from …)
        if isinstance(exc, (ObjectNotFound, RangeNotSatisfiable)):
            return False
        if isinstance(exc, (redis.ConnectionError, redis.TimeoutError, StorageError, LauncherError, OperationalError, InterfaceError, TransportError)):
            return True
        if isinstance(exc, ApiError):                    # Elasticsearch qui démarre ou saturé
            return exc.status_code in (429, 502, 503, 504)
        exc, seen = exc.__cause__, seen + 1
    return False


def delay(attempts: int) -> timedelta:
    """Attente avant l'essai suivant : 10 s, 20 s, 40 s… 5 min au plus."""
    return timedelta(seconds=min(300, 10 * 2 ** max(0, attempts - 1)))


def database_up(session_factory) -> bool:
    from sqlalchemy import text
    try:
        with session_factory() as db:
            db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


def services_up(redis_client, storage) -> bool:
    try:
        if redis_client is not None:
            redis_client.ping()
        ping = getattr(storage, "ping", None)
        if ping is not None:
            ping()
        return True
    except Exception:
        return False
