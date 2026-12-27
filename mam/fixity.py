"""Intégrité des médias : empreinte SHA-256 de chaque fichier original (versions remplacées comprises), relue régulièrement.

Signale un fichier abîmé (contenu différent), disparu ou illisible. Ne répare rien, ne copie rien, n'écrit jamais sur un
stockage. Lecture lente (réglable, quatre fois plus lente pendant les traitements), un fichier à la fois, par le service guardian.

Jamais de fausse alerte pour une panne : stockage injoignable ou non monté → aucune conclusion, repris plus tard. Une différence
est relue une seconde fois avant d'être signalée. Fichier d'un stockage réseau remplacé par son propriétaire (date ou taille
changées) : nouvelle empreinte ; son absence est déjà signalée par le scan du stockage. Média supprimé (interface, workflow) ou absent
de son stockage d'après l'indexation : jamais un problème d'intégrité, il sort de la liste aussitôt.
"""
from __future__ import annotations

import hashlib
import logging
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, exists, func, or_, select, union
from sqlalchemy.orm import Session

from mam.models import AppSetting, Asset, AssetStatus, AssetVersion, Derivative, DerivativeStatus, FileCheck, WorkflowMediaJob
from mam.storage import ObjectNotFound, StorageError
from mam.storages.files import PREFIX, StorageUnavailable

log = logging.getLogger("mam.fixity")

SETTING_KEY = "fixity"
DEFAULTS = {"enabled": True, "days": 90, "mbps": 20}
ALERT = "fixity:"
PROBLEMS = {"changed": "contenu modifié ou abîmé", "missing": "fichier disparu", "unreadable": "fichier illisible"}
READ_ATTEMPTS = 3
MISSING_ATTEMPTS = 2                       # à une heure d'intervalle : une suppression en cours n'est pas une disparition
RETRY = timedelta(hours=1)
RECHECK_PROBLEM = timedelta(days=1)        # fichier remis en place : le problème se referme seul
CLEAN_SECONDS = 3600


class Stopped(Exception):
    """Service arrêté pendant une lecture : fichier repris au démarrage."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def get_config(db: Session) -> dict:
    row = db.get(AppSetting, SETTING_KEY)
    return {**DEFAULTS, **((row.value or {}) if row else {})}


def _originals():
    """Clés des originaux présents dans Theia ou sur un stockage (pas ceux archivés ailleurs)."""
    archived = Asset.archive["kind"].as_string() == "remote"
    return union(select(Asset.storage_key.label("key")).where(Asset.status == AssetStatus.INDEXED, Asset.missing_since.is_(None),
                                                              or_(Asset.archive.is_(None), Asset.archive["kind"].as_string().is_(None), ~archived)),
                 select(AssetVersion.storage_key.label("key")))


def _watched():
    """Fichiers encore à surveiller : ceux d'un média supprimé ou absent de son stockage n'y sont plus."""
    return FileCheck.storage_key.in_(select(_originals().subquery().c.key))


def summary(db: Session) -> dict:
    keys = _originals().subquery()
    states = dict(db.execute(select(FileCheck.state, func.count()).where(FileCheck.checked_at.is_not(None), _watched()).group_by(FileCheck.state)).all())
    return {"total": db.scalar(select(func.count()).select_from(keys)) or 0, "ok": states.pop("ok", 0), "problems": sum(states.values()),
            "oldest": db.scalar(select(func.min(FileCheck.checked_at)).where(_watched()))}


def problems(db: Session, limit: int = 200) -> list[tuple[FileCheck, Asset | None]]:
    """Fichiers en défaut et un média qui les utilise (original actuel, ou version remplacée)."""
    rows = list(db.scalars(select(FileCheck).where(FileCheck.state != "ok", _watched()).order_by(FileCheck.found_at.desc()).limit(limit)))
    keys = [r.storage_key for r in rows]
    owners = {v.storage_key: a for v, a in db.execute(select(AssetVersion, Asset).join(Asset, Asset.id == AssetVersion.asset_id).where(AssetVersion.storage_key.in_(keys)))}
    owners.update({a.storage_key: a for a in db.scalars(select(Asset).where(Asset.storage_key.in_(keys)))})
    return [(r, owners.get(r.storage_key)) for r in rows]


def alerts(db: Session) -> list[dict]:
    """Mêmes champs qu'Alertmanager, pour mam.alerts."""
    return [{"fingerprint": f"{ALERT}{r.storage_key}", "labels": {"alertname": "MamMediaDamaged", "severity": "critical"},
             "annotations": {"summary": f"Média « {a.title if a else r.storage_key} » : {PROBLEMS.get(r.state, r.state)}"}}
            for r, a in problems(db, 1000)]


class Checker:
    def __init__(self, session, storage, stop=None, clock=utcnow, sleep=time.sleep):
        self.session, self.storage, self.stop, self.clock, self.sleep = session, storage, stop, clock, sleep
        self.cleaned = 0.0

    def poll(self) -> bool:
        """Contrôle un fichier. False : rien à faire pour le moment."""
        with self.session() as db:
            cfg = get_config(db)
            if not cfg["enabled"]:
                return False
            if time.monotonic() - self.cleaned > CLEAN_SECONDS or not self.cleaned:
                db.execute(delete(FileCheck).where(FileCheck.storage_key.not_in(_originals())).execution_options(synchronize_session=False))
                db.commit()
                self.cleaned = time.monotonic()
            key = self._next(db, cfg)
            if key is None:
                return False
            row = db.get(FileCheck, key)
            known = (row.sha256, row.signature, row.state, row.attempts) if row else (None, None, "ok", 0)
            size = db.scalar(select(Asset.size_bytes).where(Asset.storage_key == key).limit(1)) or db.scalar(
                select(AssetVersion.size_bytes).where(AssetVersion.storage_key == key))
            if row and row.accepted:
                size = None
        self._check(key, size, *known, cfg["mbps"])
        return True

    def _next(self, db: Session, cfg: dict) -> str | None:
        keys, now = _originals().subquery(), self.clock()
        new = db.scalar(select(keys.c.key).where(~exists().where(FileCheck.storage_key == keys.c.key)).limit(1))
        if new:
            return new
        return db.scalar(select(FileCheck.storage_key).join(keys, keys.c.key == FileCheck.storage_key).where(or_(
            FileCheck.retry_at <= now,
            FileCheck.retry_at.is_(None) & or_(FileCheck.checked_at.is_(None), FileCheck.checked_at <= now - timedelta(days=cfg["days"]))))
            .order_by(FileCheck.checked_at.asc().nulls_first()).limit(1))

    def _busy(self) -> bool:
        with self.session() as db:
            return bool(db.scalar(select(exists().where(Derivative.status == DerivativeStatus.PROCESSING))) or
                        db.scalar(select(exists().where(WorkflowMediaJob.status == "processing"))))

    def _hash(self, key: str, mbps: int) -> tuple[str, int]:
        obj, digest, size = self.storage.open(key), hashlib.sha256(), 0
        rate, begin, looked = mbps * 1e6, time.monotonic(), time.monotonic()
        rate = rate / 4 if self._busy() else rate
        done = 0
        try:
            for chunk in obj.chunks:
                digest.update(chunk)
                size += len(chunk)
                done += len(chunk)
                if self.stop is not None and self.stop.is_set():
                    raise Stopped
                if (ahead := done / rate - (time.monotonic() - begin)) > 0.05:
                    self.sleep(min(ahead, 2))
                if time.monotonic() - looked > 30:
                    rate = mbps * 1e6 / 4 if self._busy() else mbps * 1e6
                    begin = looked = time.monotonic()
                    done = 0
        except (Stopped, StorageError):
            raise
        except Exception as exc:                                       # flux coupé (réseau, disque) : botocore, urllib3, OSError
            raise StorageError(f"lecture interrompue : {type(exc).__name__}") from exc
        finally:
            obj.close()
        if size != obj.length:                                          # connexion coupée : pas un défaut du fichier
            raise StorageError("lecture interrompue")
        return digest.hexdigest(), size

    def _check(self, key: str, expected: int | None, sha: str | None, signature: str | None, state: str, attempts: int, mbps: int) -> None:
        network = key.startswith(PREFIX)
        try:
            self.storage.size(key) if not network else None
            current = self.storage.version(key)[0][:200] if network else None
            found, size = self._hash(key, mbps)
            replaced = network and (sha is None or current != signature)
            if network and self.storage.version(key)[0][:200] != current:  # en cours d'écriture par son propriétaire
                raise StorageError("fichier modifié pendant la lecture")
            wrong = not replaced and (found != sha if sha else expected is not None and size != expected)
            if wrong:
                again, size = self._hash(key, mbps)
                wrong = again != sha if sha else size != expected
                found = again
        except ObjectNotFound:
            if network:                                                # le scan du stockage le signale déjà sur la fiche
                return self._save(key, postpone=True)
            if state != "missing" and attempts + 1 < MISSING_ATTEMPTS:
                return self._save(key, postpone=True, attempts=attempts + 1)
            return self._save(key, state="missing")
        except StorageUnavailable:
            return self._save(key, postpone=True)
        except StorageError:
            try:
                self.storage.ping()
            except StorageError:                                       # stockage objet arrêté : aucune conclusion
                self.sleep(30)
                return None
            return self._save(key, state="unreadable") if attempts + 1 >= READ_ATTEMPTS else self._save(key, postpone=True, attempts=attempts + 1)
        if wrong:
            return self._save(key, state="changed")
        return self._save(key, state="ok", sha=found, size=size, signature=current)

    def _rewritten(self, db: Session, key: str) -> bool:
        """Fichier remplacé par Theia elle-même (workflow « Créer un asset » puis « Transcoder ») pendant ou juste avant cette
        lecture : ce qui a été lu ne dit rien de son intégrité."""
        jobs = db.scalars(select(WorkflowMediaJob.params).where(WorkflowMediaJob.kind == "copy", or_(
            WorkflowMediaJob.status.in_(("pending", "processing")), WorkflowMediaJob.finished_at > self.clock() - RETRY)))
        return any(pair.get("dst") == key for p in jobs for pair in (p or {}).get("pairs") or [])

    def _save(self, key: str, *, state: str | None = None, sha: str | None = None, size: int | None = None, signature: str | None = None,
              postpone: bool = False, attempts: int = 0) -> None:
        now = self.clock()
        with self.session() as db:
            keys = _originals().subquery()
            if db.scalar(select(keys.c.key).where(keys.c.key == key).limit(1)) is None:
                return                                                 # média supprimé entre-temps
            if not postpone and self._rewritten(db, key):
                state, postpone = None, True
            row = db.get(FileCheck, key)
            if row is None:
                row = FileCheck(storage_key=key, state="ok", accepted=False, attempts=0)
                db.add(row)
            if postpone:                                               # nouvel essai dans une heure, état inchangé
                row.attempts, row.retry_at = attempts, now + RETRY
                db.commit()
                return
            new_problem = state != "ok" and row.state != state
            row.attempts, row.checked_at, row.retry_at = 0, now, None if state == "ok" else now + RECHECK_PROBLEM
            if state == "ok":
                if row.sha256 != sha:
                    row.recorded_at = now
                row.sha256, row.size_bytes, row.signature, row.found_at = sha, size, signature, None
            elif new_problem or row.found_at is None:
                row.found_at = now
            row.state = state
            db.commit()
        if new_problem:
            log.error("fichier original en défaut : %s", PROBLEMS[state], extra={
                "event": "media_damaged", "state": state, "key": key, "action": "Paramètres → Intégrité des médias ; remettre le bon fichier depuis une copie"})
