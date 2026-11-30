"""Planification de la synchronisation AD/LDAP (fil du worker indexer).

Toutes les LDAP_POLL_SECONDS : exécutions abandonnées (service arrêté en cours) marquées « interrompue » ; puis
synchronisation si une demande manuelle attend (Redis) ou si l'échéance est passée (interval_minutes après le
début de la dernière exécution ; après un échec, nouvel essai au plus tard une heure après). Verrou Redis : une
seule synchronisation à la fois, même avec plusieurs workers ; il est renouvelé pendant l'exécution."""
import json
import logging
import threading
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta

import redis
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from mam import secretbox
from mam.config import get_settings
from mam.ldapsync import (LOCK_KEY, LOCK_SECONDS, REQUEST_KEY, STALE_SECONDS, configured, load_config, load_secret)
from mam.ldapsync.directory import DirUser, connect, iter_users
from mam.ldapsync.sync import run_sync, utcnow
from mam.models import LdapSyncRun

log = logging.getLogger("mam.ldapsync")
RETRY_AFTER_FAILURE_MINUTES = 60


def directory_fetch(cfg: dict, password: str) -> Callable[[], Iterator[DirUser]]:
    def fetch() -> Iterator[DirUser]:
        conn = connect(cfg, cfg["bind_dn"], password)
        try:
            yield from iter_users(conn, cfg)
        finally:
            try:
                conn.unbind()
            except Exception:  # noqa: BLE001
                pass
    return fetch


def mark_stale(db: Session) -> int:
    limit = utcnow() - timedelta(seconds=STALE_SECONDS)
    runs = db.scalars(select(LdapSyncRun).where(LdapSyncRun.status == "running")).all()
    n = 0
    for r in runs:
        last = r.heartbeat_at or r.started_at
        if last is not None and (last if last.tzinfo else last.replace(tzinfo=utcnow().tzinfo)) < limit:
            r.status, r.finished_at = "interrupted", utcnow()
            r.message = "interrompue (service arrêté pendant l'exécution) : les comptes déjà traités sont à jour, " \
                        "la prochaine exécution complète le reste"
            n += 1
    db.commit()
    return n


def is_due(db: Session, cfg: dict) -> bool:
    last = db.scalars(select(LdapSyncRun).order_by(LdapSyncRun.started_at.desc()).limit(1)).first()
    if last is None:
        return True
    if last.status == "running":
        return False
    started = last.started_at if last.started_at.tzinfo else last.started_at.replace(tzinfo=utcnow().tzinfo)
    minutes = cfg["interval_minutes"]
    if last.status in ("failed", "interrupted"):
        minutes = min(minutes, RETRY_AFTER_FAILURE_MINUTES)
    return utcnow() >= started + timedelta(minutes=minutes)


class LdapScheduler:
    def __init__(self, session_factory: Callable[[], Session], r: redis.Redis,
                 fetch_factory: Callable[[dict, str], Callable[[], Iterator[DirUser]]] = directory_fetch):
        self.Session = session_factory
        self.r = r
        self.fetch_factory = fetch_factory
        self.token = uuid.uuid4().hex

    def tick(self) -> uuid.UUID | None:
        """Une vérification ; renvoie l'id de l'exécution lancée (None : rien à faire)."""
        with self.Session() as db:
            mark_stale(db)
            cfg = load_config(db)
            request = self.r.get(REQUEST_KEY)
            if not cfg.get("enabled") or not configured(cfg):
                if request:
                    self.r.delete(REQUEST_KEY)
                return None
            if not request and not is_due(db, cfg):
                return None
        if not self.r.set(LOCK_KEY, self.token, nx=True, ex=LOCK_SECONDS):
            return None
        try:
            return self._run(cfg, request)
        finally:
            if self.r.get(LOCK_KEY) == self.token:
                self.r.delete(LOCK_KEY)

    def _run(self, cfg: dict, request: str | None) -> uuid.UUID:
        by = None
        if request:
            self.r.delete(REQUEST_KEY)
            try:
                by = uuid.UUID(json.loads(request).get("by"))
            except (ValueError, TypeError, AttributeError):
                by = None
        with self.Session() as db:
            run = LdapSyncRun(trigger="manual" if request else "auto", requested_by=by, status="running",
                              started_at=utcnow(), heartbeat_at=utcnow(), errors=[])
            db.add(run)
            db.commit()
            run_id = run.id
            try:
                password = load_secret(db)
            except (secretbox.SecretKeyMissing, secretbox.SecretUnreadable) as exc:
                password, problem = None, str(exc)
            else:
                problem = None if password else "mot de passe du compte de service non défini"
            if problem:
                run.status, run.finished_at, run.message = "failed", utcnow(), problem
                db.commit()
                return run_id

        def heartbeat() -> None:
            self.r.expire(LOCK_KEY, LOCK_SECONDS)
            with self.Session() as db:
                db.execute(update(LdapSyncRun).where(LdapSyncRun.id == run_id).values(heartbeat_at=utcnow()))
                db.commit()

        log.info("synchronisation AD/LDAP lancée", extra={"event": "ldap_sync_started", "trigger": run.trigger})
        run_sync(self.Session, cfg, self.fetch_factory(cfg, password), run_id, heartbeat)
        return run_id

    def run_forever(self, stop: threading.Event) -> None:
        interval = max(5, get_settings().ldap_poll_seconds)
        while not stop.wait(interval):
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - la boucle ne doit jamais s'arrêter
                log.exception("synchronisation AD/LDAP : vérification impossible (PostgreSQL ou Redis injoignable ?), "
                              "nouvel essai au prochain intervalle", extra={"event": "ldap_sync_error"})
