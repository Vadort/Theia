"""Sauvegardes de la base PostgreSQL planifiées depuis l'interface (Paramètres → « Sauvegardes de la base »).

- Contenu : dump complet au format « custom » de PostgreSQL (`pg_dump -Fc`, compressé), relu en entier par
  `pg_restore` avant d'être déposé (`--list` ne lit que le sommaire : des données abîmées passeraient). Une sauvegarde illisible ou vide n'est jamais annoncée comme réussie.
- Destination : dossier d'un stockage SMB/NFS monté en écriture, ou destination de Paramètres → Destinations (SFTP,
  FTPS, FTP, S3). Fichier temporaire puis renommage : jamais de sauvegarde partielle sous son nom final.
- Copie locale : /srv/DB_PGSQL/BACKUP sur le serveur de la base (monté en /DB_PGSQL), activée par défaut, aux mêmes
  horaires et en plus de la destination ci-dessus. Swarm : service db-backup (nœud data, `python -m mam.dbbackup`).
- Autres destinations : service transcoder (nœud media : il a les montages). Une seule à la fois pour toute l'installation.
- Planification : tous les jours choisis à une heure donnée, ou toutes les N heures. Un créneau manqué (machine en
  veille) est rattrapé au retour, une seule fois. Échec : 3 essais, espacés de 10 minutes.
- Rotation : les N dernières sauvegardes planifiées de la destination sont gardées ; seuls les fichiers écrits par
  Theia et notés en base (`db_backups`) sont supprimés. Une sauvegarde lancée à la main reste jusqu'à sa suppression.

Le dump contient les comptes (mots de passe hachés) et les secrets chiffrés : réservé aux administrateurs. La clé
MAM_SECRET_KEY n'y est pas : la conserver à part. Les médias n'y sont pas non plus.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam.models import AppSetting, DbBackup, Storage

log = logging.getLogger("mam.dbbackup")

SETTING_KEY = "db_backup"
USAGE_LABEL = "Sauvegardes de la base"
HOURS = (1, 2, 3, 4, 6, 8, 12)
MAX_ATTEMPTS = 3
RETRY = timedelta(minutes=10)
STALE = timedelta(minutes=15)
MAX_SECONDS = 6 * 3600
TMP_PREFIX = "theia-db-backup-"
DEFAULTS = {"enabled": False, "local": True, "mode": "daily", "time": "02:30", "days": [0, 1, 2, 3, 4, 5, 6], "every_hours": 6,
            "timezone": "Europe/Paris", "keep": 14, "destination": "storage", "storage_id": None, "target_id": None,
            "folder": "theia-sauvegardes", "since": None}
LOCAL_ROOT = "/DB_PGSQL"                                   # /srv/DB_PGSQL du serveur de la base (DB_BACKUP_HOST_ROOT)
LOCAL_FOLDER = "BACKUP"
LOCAL_NAME = "Machine locale (DB_PGSQL/BACKUP)"
PG_BIN = "/opt/pgclient/bin"                               # client PostgreSQL 18 de l'image « media »
DIAGNOSTIC = 400


class BackupFailed(Exception):
    """Échec avec un message lisible."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def get_config(db: Session) -> dict:
    row = db.get(AppSetting, SETTING_KEY)
    return {**DEFAULTS, **((row.value or {}) if row else {})}


def destination_id(cfg: dict) -> str | None:
    """Identifiant de la destination réglée, None si elle reste à choisir."""
    kind = cfg.get("destination")
    return "local" if kind == "local" else cfg.get("storage_id") if kind == "storage" else cfg.get("target_id")


def configured(cfg: dict) -> bool:
    return bool(destination_id(cfg))


def plans(cfg: dict, scheduled: bool = True) -> list[dict]:
    """Réglages, un par copie à faire : machine locale et / ou destination choisie. À la main (`scheduled` faux), sans
    copie locale, la destination enregistrée sert même si ses envois automatiques sont coupés."""
    out = [{**cfg, "destination": "local"}] if cfg["local"] else []
    return out + ([cfg] if configured(cfg) and (cfg["enabled"] or not (scheduled or cfg["local"])) else [])


def same_kind(cfg: dict):
    """Lignes de la copie locale, ou de l'autre destination (qui a pu changer) : chacune suit ses propres créneaux."""
    return DbBackup.destination == "local" if cfg["destination"] == "local" else DbBackup.destination != "local"


# --- Planification --------------------------------------------------------------------------------------------------

def _slots(cfg: dict, day) -> list[datetime]:
    """Créneaux d'un jour local, en heure universelle."""
    tz = ZoneInfo(cfg["timezone"])
    if cfg["mode"] == "hours":
        times = [dtime(h) for h in range(0, 24, int(cfg["every_hours"]))]
    elif day.weekday() in cfg["days"]:
        hour, minute = cfg["time"].split(":")
        times = [dtime(int(hour), int(minute))]
    else:
        times = []
    return [datetime.combine(day, t, tzinfo=tz).astimezone(timezone.utc) for t in times]


def last_slot(cfg: dict, now: datetime) -> datetime | None:
    today = now.astimezone(ZoneInfo(cfg["timezone"])).date()
    past = [s for d in range(8) for s in _slots(cfg, today - timedelta(days=d)) if s <= now]
    return max(past, default=None)


def next_slot(cfg: dict, now: datetime) -> datetime | None:
    if not plans(cfg):
        return None
    today = now.astimezone(ZoneInfo(cfg["timezone"])).date()
    return min((s for d in range(9) for s in _slots(cfg, today + timedelta(days=d)) if s > now), default=None)


def new_backup(db: Session, cfg: dict, origin: str, slot: datetime | None = None, user_id=None) -> DbBackup:
    from mam.workflows.transfer import get_target, label
    if cfg["destination"] == "local":
        name = LOCAL_NAME
    elif cfg["destination"] == "storage":
        storage = db.get(Storage, uuid.UUID(cfg["storage_id"]))
        name = storage.name if storage else "stockage supprimé"
    else:
        target = get_target(db, cfg["target_id"])
        name = label(target) if target else "destination supprimée"
    row = DbBackup(id=uuid.uuid4(), origin=origin, slot=slot, requested_by=user_id, destination=cfg["destination"],
                   destination_id=destination_id(cfg), destination_name=name[:255],
                   folder=LOCAL_FOLDER if cfg["destination"] == "local" else cfg.get("folder") or "", status="pending",
                   attempts=0, created_at=utcnow())
    db.add(row)
    return row


def backup_dirs(db: Session, storage_id) -> set[str]:
    """Dossiers de sauvegarde sur ce stockage : jamais indexés comme médias."""
    dirs = {f for f in db.scalars(select(DbBackup.folder).where(DbBackup.destination == "storage",
                                                               DbBackup.destination_id == str(storage_id)).distinct()) if f}
    cfg = get_config(db)
    if cfg["destination"] == "storage" and str(cfg["storage_id"]) == str(storage_id) and cfg["folder"]:
        dirs.add(cfg["folder"])
    return dirs


BACKUP_NAME = re.compile(r"theia-base-\d{8}t\d{6}z-[0-9a-f]{8}\.dump")


def is_backup_file(path: str) -> bool:
    """Fichier de sauvegarde de la base, reconnu à son nom : le dossier peut être vu sous une autre écriture (majuscules
    d'un partage SMB, second stockage sur le même partage)."""
    return BACKUP_NAME.fullmatch(os.path.basename(path).lower()) is not None


def in_folder(path: str, folder: str) -> bool:
    """`path` est ce dossier ou dedans (majuscules ignorées, comme sur un partage SMB)."""
    path, folder = (unicodedata.normalize("NFC", x).casefold().strip("/") + "/" for x in (path, folder))
    return path.startswith(folder)


def folders_overlap(a: str, b: str) -> bool:
    return in_folder(a, b) or in_folder(b, a)


# --- Réplique -------------------------------------------------------------------------------------------------------

def replica_status(db: Session) -> dict | None:
    """État de la réplique PostgreSQL (deploy/postgres/ha.sh), vu de la base principale. None : pas de réplique."""
    from mam.config import get_settings
    if not get_settings().db_replica_host or db.bind.dialect.name != "postgresql":
        return None
    on_replica = db.scalar(text("select current_setting('cluster_name')")) == "theia-replica"
    row = db.execute(text("select state, coalesce(pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn), 0)::bigint, "
                          "coalesce(extract(epoch from replay_lag), 0)::float from pg_stat_replication "
                          "where application_name like 'theia\\_%' order by state = 'streaming' desc limit 1")).first()
    return {"connected": bool(row and row[0] == "streaming"), "lag_bytes": int(row[1]) if row else None,
            "lag_seconds": round(float(row[2]), 1) if row else None, "on_replica": on_replica}


# --- Exécution (service transcoder) ---------------------------------------------------------------------------------

def pg_tool(name: str) -> str:
    path = os.path.join(PG_BIN, name)
    found = path if os.access(path, os.X_OK) else shutil.which(name)
    if not found:
        raise BackupFailed(f"« {name} » absent de cette installation (image « media » de Theia, ou client PostgreSQL 18)")
    return found


def _conninfo(url: str) -> tuple[str, dict]:
    """(chaîne de connexion sans mot de passe, environnement qui le porte) : jamais de secret dans les arguments."""
    from sqlalchemy.engine import make_url

    from mam.db import failover_args
    u = make_url(url)
    parts = {"host": u.host or "localhost", "port": str(u.port or 5432), "user": u.username, "dbname": u.database,
             "connect_timeout": "10", "application_name": "theia-backup", **failover_args(url)}
    quoted = " ".join("{}='{}'".format(k, str(v).replace("\\", "\\\\").replace("'", "\\'")) for k, v in parts.items() if v)
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TZ")}
    lib = os.path.join(os.path.dirname(PG_BIN), "lib")
    if os.path.isdir(lib):
        env["LD_LIBRARY_PATH"] = lib
    return quoted, {**env, "PGPASSWORD": u.password or ""}


class _Reader:
    def __init__(self, raw, beat):
        self.raw, self.beat = raw, beat

    def read(self, n: int = -1) -> bytes:
        self.beat()
        return self.raw.read(n)


class DbBackups:
    """Fil des sauvegardes. `runner` : le MediaRunner du transcoder (session, stockages montés), inutile à la copie locale.
    `local` / `remote` : copies faites par ce service (DB_PGSQL / autres destinations). Un seul service par
    installation s'occupe de DB_PGSQL, sinon les fichiers seraient dispersés entre serveurs."""

    def __init__(self, runner, database_url: str, work_root: str | None = None, clock=utcnow, local: bool = True, remote: bool = True):
        self.mine = ([] if local else [DbBackup.destination != "local"]) + ([] if remote else [DbBackup.destination == "local"])
        self.runner, self.session = runner, runner.session
        self.database_url, self.work_root, self.clock = database_url, work_root, clock

    def run_forever(self, stop, tick: float = 15.0) -> None:
        while not stop.is_set():
            try:
                while self.poll() and not stop.is_set():
                    pass
            except Exception:
                log.exception("sauvegarde de la base : erreur (nouvel essai)", extra={"event": "db_backup_error"})
            stop.wait(tick)

    def poll(self) -> bool:
        """Un passage : reprise, planification, puis une suppression ou une sauvegarde. Vrai s'il y a eu du travail."""
        self._recover()
        self._schedule()
        with self.session() as db:
            doomed = db.scalar(select(DbBackup.id).where(DbBackup.status == "deleting", *self.mine,
                                                         (DbBackup.next_at.is_(None)) | (DbBackup.next_at <= self.clock())).limit(1))
        if doomed:
            self._delete(doomed)
            return True
        claimed = self._claim()
        if claimed:
            self._run(claimed)
            self._rotate()
        return bool(claimed)

    def _recover(self) -> None:
        """Service arrêté pendant une sauvegarde : reprise (elle compte comme un essai)."""
        with self.session() as db:
            limit = self.clock() - STALE
            for row in db.scalars(select(DbBackup).where(DbBackup.status == "running", DbBackup.heartbeat_at < limit)):
                if row.attempts >= MAX_ATTEMPTS:
                    row.status, row.error, row.finished_at = "failed", "service arrêté pendant la sauvegarde", self.clock()
                else:
                    row.status, row.next_at = "pending", None
            db.commit()

    def _schedule(self) -> None:
        now = self.clock()
        with self.session() as db:
            cfg = get_config(db)
            todo = plans(cfg)
            if not todo:
                return
            slot = last_slot(cfg, now)
            since = datetime.fromisoformat(cfg["since"]) if cfg.get("since") else None
            if slot is None or (since and slot < since):
                return
            for plan in todo:
                latest = _aware(db.scalar(select(func.max(DbBackup.slot)).where(same_kind(plan))))
                if latest is not None and latest >= slot:
                    continue
                new_backup(db, plan, "scheduled", slot=slot)
                try:
                    db.commit()                            # créneau et destination uniques : un seul service crée la ligne
                except IntegrityError:
                    db.rollback()

    def _claim(self) -> uuid.UUID | None:
        now = self.clock()
        with self.session() as db:
            if db.bind.dialect.name == "postgresql" and not db.scalar(
                    text("select pg_try_advisory_xact_lock(hashtext('theia-db-backup'))")):
                return None
            if db.scalar(select(DbBackup.id).where(DbBackup.status == "running").limit(1)):
                return None
            row = db.scalar(select(DbBackup).where(DbBackup.status == "pending", *self.mine,
                                                   (DbBackup.next_at.is_(None)) | (DbBackup.next_at <= now))
                            .order_by(DbBackup.created_at).limit(1))
            if row is None:
                return None
            row.status, row.attempts, row.started_at, row.heartbeat_at, row.error = "running", row.attempts + 1, now, now, None
            db.commit()
            return row.id

    def _beat(self, backup_id):
        last = [time.monotonic()]

        def beat(*_):
            if time.monotonic() - last[0] >= 20:
                last[0] = time.monotonic()
                with self.session() as db:
                    db.execute(update(DbBackup).where(DbBackup.id == backup_id, DbBackup.status == "running")
                               .values(heartbeat_at=self.clock()))
                    db.commit()
        return beat

    def _run(self, backup_id: uuid.UUID) -> None:
        with self.session() as db:
            row = db.get(DbBackup, backup_id)
            dest = {"destination": row.destination, "id": row.destination_id, "folder": row.folder, "name": row.destination_name}
            attempts, origin = row.attempts, row.origin
        begin = time.monotonic()
        try:
            work = tempfile.mkdtemp(prefix=TMP_PREFIX, dir=self.work_root)
            try:
                beat = self._beat(backup_id)
                path = os.path.join(work, "theia.dump")
                tables = self._dump(path, beat)
                size = os.path.getsize(path)
                with open(path, "rb") as fh:
                    digest = hashlib.file_digest(_Digestable(fh, beat), "sha256").hexdigest()
                filename = f"theia-base-{self.clock():%Y%m%dT%H%M%SZ}-{str(backup_id)[:8]}.dump"
                where = self._store(path, size, filename, dest, beat)
            finally:
                shutil.rmtree(work, ignore_errors=True)
            values = {"status": "done", "path": where, "size": size, "tables": tables, "sha256": digest, "error": None}
            log.info("sauvegarde de la base faite : %s (%d octets) vers %s", filename, size, dest["name"],
                     extra={"event": "db_backup_done", "seconds": round(time.monotonic() - begin, 1)})
        except Exception as exc:
            from mam.workflows.media import JobFailed
            from mam.workflows.transfer import TransferError
            known = isinstance(exc, (BackupFailed, JobFailed, TransferError))
            message = (str(exc) if known or isinstance(exc, RuntimeError) else f"{type(exc).__name__}: {exc}")[:1000]
            again = origin == "scheduled" and attempts < MAX_ATTEMPTS
            values = {"status": "pending" if again else "failed", "next_at": self.clock() + RETRY if again else None, "error": message}
            log.error("sauvegarde de la base en échec (essai %d) : %s", attempts, message[:DIAGNOSTIC],
                      extra={"event": "db_backup_failed", "action": "vérifier la destination (Paramètres → Sauvegardes de la base)"})
        with self.session() as db:
            db.execute(update(DbBackup).where(DbBackup.id == backup_id, DbBackup.status == "running", DbBackup.attempts == attempts)
                       .values(finished_at=self.clock(), **values))
            db.commit()

    def _dump(self, path: str, beat) -> int:
        """Dump vérifié ; nombre de tables contenues."""
        conninfo, env = _conninfo(self.database_url)
        with self.session() as db:
            size = db.scalar(text("select pg_database_size(current_database())")) if db.bind.dialect.name == "postgresql" else 0
        free = shutil.disk_usage(os.path.dirname(path)).free
        if free < size + 512 * 1024 ** 2:
            raise BackupFailed(f"pas assez de place pour préparer la sauvegarde ({free // 1024 ** 2} Mo libres)")
        self._exec([pg_tool("pg_dump"), "-Fc", "--no-password", "-f", path, "-d", conninfo], env, beat, "pg_dump")
        os.chmod(path, 0o600)
        listing = self._exec([pg_tool("pg_restore"), "--list", path], env, beat, "relecture de la sauvegarde")
        tables = listing.count(" TABLE DATA ")
        if tables < 1:
            raise BackupFailed("sauvegarde vide : aucune table")
        self._exec([pg_tool("pg_restore"), "-f", os.devnull, path], env, beat, "vérification de la sauvegarde")
        return tables

    @staticmethod
    def _exec(args: list[str], env: dict, beat, what: str) -> str:
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            proc = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err)
            end = time.monotonic() + MAX_SECONDS
            try:
                while True:
                    try:
                        proc.wait(1)
                        break
                    except subprocess.TimeoutExpired:
                        beat()
                        if time.monotonic() > end:
                            raise BackupFailed(f"{what} : arrêté après {MAX_SECONDS // 3600} h") from None
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            if proc.returncode:
                err.seek(0)
                detail = " ".join(err.read()[-2000:].decode("utf-8", "replace").split())[-DIAGNOSTIC:]
                raise BackupFailed(f"{what} en échec (code {proc.returncode}) : {detail}")
            out.seek(0)
            return out.read().decode("utf-8", "replace")

    def _target(self, target_id: str) -> dict:
        from mam.workflows.transfer import get_target
        with self.session() as db:
            target = get_target(db, target_id)
        if target is None:
            raise BackupFailed("destination supprimée (Paramètres → Destinations)")
        return target

    def _store(self, path: str, size: int, filename: str, dest: dict, beat) -> str:
        """Dépôt de la sauvegarde ; chemin (relatif au stockage ou à la destination) à garder en base."""
        rel = "/".join(p for p in (dest["folder"], filename) if p)
        if dest["destination"] == "target":
            from mam.workflows import transfer
            target = self._target(dest["id"])
            with open(path, "rb") as fh, transfer.connect(target) as remote:
                remote.put(fh, transfer.remote_path(target, rel), size, "fail", beat)
            return rel
        if dest["destination"] == "local":
            directory = self._local_dir()
            free = shutil.disk_usage(LOCAL_ROOT).free
            if free < size + 512 * 1024 ** 2:
                raise BackupFailed(f"pas assez de place sur la machine locale ({free // 1024 ** 2} Mo libres)")
        else:
            _name, _sid, _base, directory = self.runner._deposit_dir({"storage_id": dest["id"], "subdir": dest["folder"]})
        os.makedirs(directory, exist_ok=True)
        final, tmp = os.path.join(directory, filename), os.path.join(directory, f".{filename}.tmp")
        try:
            with open(path, "rb") as src, open(tmp, "wb") as dst:
                if dest["destination"] == "local":
                    os.fchmod(dst.fileno(), 0o600)         # comptes et secrets chiffrés : illisible des autres utilisateurs
                shutil.copyfileobj(_Reader(src, beat), dst, 4 * 1024 * 1024)
                dst.flush()
                os.fsync(dst.fileno())
            if os.path.getsize(tmp) != size:
                raise BackupFailed("copie incomplète sur le stockage")
            os.replace(tmp, final)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        return rel

    @staticmethod
    def _local_dir() -> str:
        """Dossier BACKUP. DB_PGSQL non monté : échec, sinon la sauvegarde disparaîtrait avec le conteneur."""
        if not os.path.ismount(LOCAL_ROOT):
            raise BackupFailed("dossier DB_PGSQL non monté : mettez à jour la pile (stack.yml ou docker-compose.yml)")
        return os.path.join(LOCAL_ROOT, LOCAL_FOLDER)

    def _rotate(self) -> None:
        """Sauvegardes planifiées au-delà du nombre à garder, sur la destination et le dossier actuels."""
        with self.session() as db:
            cfg = get_config(db)
            for plan in plans(cfg, scheduled=False):
                for row in db.scalars(select(DbBackup).where(
                        DbBackup.origin == "scheduled", DbBackup.status == "done", DbBackup.destination == plan["destination"],
                        DbBackup.destination_id == destination_id(plan))
                        .order_by(DbBackup.finished_at.desc()).offset(max(1, int(cfg["keep"])))).all():
                    row.status, row.next_at = "deleting", None
            # Créneaux marqués « déjà faits » puis dépassés : lignes inutiles.
            latest = db.scalar(select(func.max(DbBackup.slot)))
            for row in db.scalars(select(DbBackup).where(DbBackup.status == "deleted")):
                if row.slot != latest:
                    db.delete(row)
            # Échecs anciens : seul l'historique est allégé (aucun fichier).
            limit = self.clock() - timedelta(days=90)
            for row in db.scalars(select(DbBackup).where(DbBackup.status == "failed", DbBackup.created_at < limit)):
                db.delete(row)
            db.commit()

    @staticmethod
    def _destination_gone(db: Session, kind: str, dest_id: str) -> bool:
        """Destination ou stockage supprimé de Theia (et non en panne) : réessayer ne servirait à rien."""
        if kind == "local":
            return False
        if kind == "target":
            from mam.workflows.transfer import get_target
            return get_target(db, dest_id) is None
        return db.get(Storage, uuid.UUID(dest_id)) is None

    def _delete(self, backup_id: uuid.UUID) -> None:
        with self.session() as db:
            row = db.get(DbBackup, backup_id)
            dest_kind, dest_id, path = row.destination, row.destination_id, row.path
            if path and self._destination_gone(db, dest_kind, dest_id):
                log.warning("sauvegarde de la base retirée de la liste ; destination supprimée de Theia, fichier laissé sur place : %s",
                            path, extra={"event": "db_backup_left_behind", "action": "supprimer ce fichier à la main s'il est inutile"})
                path = None
        try:
            if path and dest_kind == "target":
                from mam.workflows import transfer
                target = self._target(dest_id)
                with transfer.connect(target) as remote:
                    full = transfer.remote_path(target, path)
                    if remote.exists(full):
                        remote.delete(full)
            elif path:
                if dest_kind == "local":
                    directory = self._local_dir()
                else:
                    _name, _sid, _base, directory = self.runner._deposit_dir({"storage_id": dest_id, "subdir": os.path.dirname(path)})
                try:
                    os.remove(os.path.join(directory, os.path.basename(path)))
                except FileNotFoundError:
                    pass
        except Exception as exc:
            log.warning("ancienne sauvegarde de la base non supprimée : %s", str(exc)[:DIAGNOSTIC],
                        extra={"event": "db_backup_delete_failed", "action": "nouvel essai dans 1 h"})
            with self.session() as db:
                row = db.get(DbBackup, backup_id)
                row.error, row.next_at = f"suppression impossible : {exc}"[:1000], self.clock() + timedelta(hours=1)
                db.commit()
            return
        with self.session() as db:
            row = db.get(DbBackup, backup_id)
            if row is not None and row.origin == "scheduled" and row.slot is not None and row.slot == db.scalar(select(func.max(DbBackup.slot))):
                row.status, row.path, row.error, row.next_at = "deleted", None, None, None     # créneau déjà fait : pas refait
            elif row is not None:
                db.delete(row)
            db.commit()
        log.info("sauvegarde de la base supprimée : %s", path, extra={"event": "db_backup_deleted"})


class _Digestable:
    """Lecture par blocs avec signe de vie (hashlib.file_digest)."""

    def __init__(self, raw, beat):
        self.raw, self.beat = raw, beat

    def readinto(self, buf) -> int:
        self.beat()
        return self.raw.readinto(buf)

    def readable(self) -> bool:
        return True


def main() -> None:
    """Service db-backup (Swarm, nœud de la base) : copies de DB_PGSQL seulement."""
    from types import SimpleNamespace

    from mam.config import get_settings
    from mam.db import get_session
    from mam.logs import configure_logging
    configure_logging("db-backup")
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    # Préparation dans DB_PGSQL : même disque que le fichier final, restes d'un arrêt brutal effacés au démarrage.
    for name in os.listdir(LOCAL_ROOT):
        if name.startswith(TMP_PREFIX):
            shutil.rmtree(os.path.join(LOCAL_ROOT, name), ignore_errors=True)
    # Restauration demandée depuis Paramètres (mam.dbrestore) : dans son propre fil.
    from mam import dbrestore
    from mam.queue import get_queue
    from mam.storage import get_s3_storage
    restorer = dbrestore.Restorer(get_queue().r, get_session, get_settings().database_url, get_s3_storage(), LOCAL_ROOT)
    threading.Thread(target=dbrestore.run_forever, args=(restorer, stop), name="db-restore", daemon=True).start()
    log.info("sauvegardes locales de la base : service prêt", extra={"event": "db_backup_ready"})
    DbBackups(SimpleNamespace(session=get_session), get_settings().database_url, LOCAL_ROOT, remote=False).run_forever(stop)


if __name__ == "__main__":
    main()
