"""Attente de PostgreSQL avant les migrations et le démarrage de l'API (`python -m mam.waitdb`).

Constaté en production : un déploiement qui recrée aussi PostgreSQL (changement de réglage commun à tous les
services) démarrait l'API pendant que la base redémarrait ; `alembic upgrade head` échouait aussitôt (« failed to
resolve host 'postgres' »), le conteneur s'arrêtait et Swarm revenait à l'ancienne version de l'API. Désormais :
nouvel essai toutes les 3 s pendant WAIT_DB_SECONDS (180 par défaut), puis échec explicite."""
import logging
import os
import sys
import time

log = logging.getLogger("mam.waitdb")


def wait_for_db(url: str, timeout: float, interval: float = 3.0, connect=None, clock=time.monotonic,
                sleep=time.sleep) -> bool:
    if connect is None:
        from sqlalchemy import create_engine, text
        from sqlalchemy.pool import NullPool
        from mam.db import failover_args
        engine = create_engine(url, poolclass=NullPool, connect_args={"connect_timeout": 5, **failover_args(url)})

        def connect():
            with engine.connect() as conn:
                conn.execute(text("select 1"))
    deadline, warned = clock() + timeout, False
    while True:
        try:
            connect()
            return True
        except Exception as exc:
            if clock() >= deadline:
                log.error("PostgreSQL injoignable depuis %d s : démarrage abandonné (%s)", timeout, type(exc).__name__,
                          extra={"event": "db_wait_failed", "action": "vérifier le service PostgreSQL"})
                return False
            if not warned:
                warned = True
                log.warning("PostgreSQL pas encore joignable (redémarrage ?) : attente avant les migrations",
                            extra={"event": "db_waiting"})
            sleep(interval)


def main() -> int:
    from mam.config import get_settings
    from mam.logs import configure_logging
    configure_logging("api")
    return 0 if wait_for_db(get_settings().database_url, float(os.environ.get("WAIT_DB_SECONDS", "180"))) else 1


if __name__ == "__main__":
    sys.exit(main())
