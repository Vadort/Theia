"""Restauration de la base depuis l'interface (Paramètres → « Sauvegardes de la base »), avec aperçu.

1. Préparation : la sauvegarde (historique ou fichier déposé) est relue en entier puis restaurée dans une base NEUVE,
   mise au niveau de la version installée et comparée à la base en service. Theia continue de tourner.
2. L'administrateur lit l'aperçu, puis confirme (mot de passe, mot à saisir).
3. Échange : un changement de nom, dans une transaction (une à deux secondes). L'ancienne base est gardée à côté
   (`mam_avant_<date>`) : « Revenir en arrière » refait l'échange. Theia ne la supprime jamais de lui-même.

Un dump est un programme SQL : un fichier déposé pourrait contenir n'importe quoi. Il est donc restauré par un compte
PostgreSQL provisoire sans aucun droit ailleurs, et la base obtenue n'est acceptée que si elle ne contient que ce que Theia
crée (tables, index, types énumérés, valeurs par défaut connues) ; la seule fonction de Theia est réécrite depuis le code.

État dans Valkey (`mam:db-restore`) et non en base : la base change pendant l'opération. Travail fait par le service des
copies locales (db-backup en Swarm, transcoder en Compose), jamais par l'API. Theia arrêté : scripts/restore.sh.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone

import redis
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from mam import dbbackup
from mam.dbbackup import BackupFailed
from mam.models import DbBackup

log = logging.getLogger("mam.dbrestore")

KEY = "mam:db-restore"
OBJECT_PREFIX = "restore/"
UPLOAD_MAX = 20 * 1024 ** 3
TMP_PREFIX = dbbackup.TMP_PREFIX + "restore-"             # effacé au démarrage avec les restes de sauvegardes
STALE_SECONDS = 180
READY_HOURS = 24                                           # aperçu jamais confirmé : base préparée supprimée
BUSY = ("waiting", "fetching", "preparing", "apply", "applying", "revert", "cancel")
SAMPLE = 20
CHECKED_FILES = 500
# Ce que l'aperçu compte, dans l'ordre d'affichage.
COUNTED = ("assets", "folders", "users", "groups", "workflows", "subclips", "storages", "ingest_sources")
FUNCTION = "mam_new_asset_code"
CANCELLED = "annulé : base restaurée depuis une sauvegarde"
# Une sauvegarde contient des jobs « en cours » à cette date : les reprendre referait des envois ou des suppressions.
# Sessions : celles fermées depuis ne doivent pas redevenir valables. Mêmes instructions dans scripts/restore.sh.
AFTER_RESTORE = (
    "delete from sessions",
    f"update workflow_media_jobs set status = 'cancelled', error = '{CANCELLED}', finished_at = now() where status in ('pending', 'processing')",
    f"update workflow_steps set status = 'cancelled', error = '{CANCELLED}', finished_at = now() where status not in ('succeeded', 'failed', 'cancelled')",
    f"update workflow_runs set status = 'cancelled', error = '{CANCELLED}', finished_at = now() where status in ('pending', 'running')",
    f"update send_jobs set status = 'failed', error = '{CANCELLED}', finished_at = now() where status in ('pending', 'processing')",
)
_DEFAULT = re.compile(r"""^(?:'[^']*'(?:::[\w ."]+(?:\(\d+\))?)?|-?\d+(?:\.\d+)?|true|false|now\(\)|CURRENT_TIMESTAMP
                          |nextval\('[\w."]+'::regclass\)|(?:public\.)?mam_new_asset_code\(\)|gen_random_uuid\(\))$""", re.X)
_CALL = re.compile(r'[\w"]+\s*\(')


class RestoreConflict(Exception):
    """Action impossible dans l'état actuel."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --- État -----------------------------------------------------------------------------------------------------------

def load(r) -> dict | None:
    raw = r.get(KEY)
    return json.loads(raw) if raw else None


def change(r, allowed: tuple, values: dict, restore_id: str | None = None, replace: bool = False) -> dict:
    """Change l'état s'il est dans `allowed` (None : aucune restauration) ; sinon RestoreConflict. Atomique."""
    with r.pipeline() as pipe:
        for _ in range(20):
            try:
                pipe.watch(KEY)
                raw = pipe.get(KEY)
                state = json.loads(raw) if raw else None
                if (state["status"] if state else None) not in allowed or (restore_id and (not state or state["id"] != restore_id)):
                    raise RestoreConflict("cette restauration n'est plus dans cet état : actualisez la page")
                new = {**({} if replace or not state else state), **values, "beat": time.time()}
                pipe.multi()
                pipe.set(KEY, json.dumps(new))
                pipe.execute()
                return new
            except redis.WatchError:
                continue
    raise RestoreConflict("une autre action est en cours : réessayez")


def request(r, source: dict, user_id: uuid.UUID, username: str) -> dict:
    """Nouvelle demande. `source` : {name, key} (fichier déposé dans le stockage objet) ou {name, backup_id, fetch}."""
    if (state := load(r)) and state["status"] == "ready":
        raise RestoreConflict("une sauvegarde est déjà prête à être restaurée : confirmez-la ou annulez-la d'abord")
    return change(r, (None, "done", "failed"), {
        "id": uuid.uuid4().hex, "status": "waiting", "step": None, "source": source, "by": str(user_id), "by_name": username,
        "created_at": utcnow().isoformat(), "error": None, "preview": None, "new": None, "old": None}, replace=True)


# --- Bases ----------------------------------------------------------------------------------------------------------

def _engine(url: str, database: str, user: tuple[str, str] | None = None):
    from mam.db import failover_args
    u = make_url(url).set(database=database)
    if user:
        u = u.set(username=user[0], password=user[1])
    return create_engine(u, poolclass=NullPool, connect_args={"connect_timeout": 10, **failover_args(url)})


def _sql(url: str, database: str, *statements: str) -> None:
    """Instructions hors transaction (create / drop / alter database)."""
    engine = _engine(url, database)
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        for s in statements:
            c.exec_driver_sql(s)


def _names(url: str) -> tuple[str, re.Pattern, re.Pattern]:
    main = make_url(url).database
    if not re.fullmatch(r"[A-Za-z_]\w{0,30}", main or ""):
        raise BackupFailed(f"nom de base non pris en charge : {main}")
    return main, re.compile(rf"^{main}_(?:avant|annulee)_\d{{14}}$"), re.compile(rf"^{main}_restauration_\d{{14}}$")


def previous(url: str) -> list[dict]:
    """Anciennes bases gardées (interface et scripts/restore.sh), la plus récente d'abord."""
    _main, kept, _new = _names(url)
    with _engine(url, "postgres").connect() as c:
        rows = c.execute(text("select datname, pg_database_size(datname) from pg_database where datallowconn")).all()
    found = [{"name": n, "size": int(s), "created_at": datetime.strptime(n[-14:], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)}
             for n, s in rows if kept.match(n)]
    return sorted(found, key=lambda x: x["created_at"], reverse=True)


def drop_previous(url: str, name: str) -> None:
    if name not in {p["name"] for p in previous(url)}:
        raise RestoreConflict("cette ancienne base n'existe plus")
    _sql(url, "postgres", f'drop database "{name}" with (force)')


def swap(url: str, new: str, keep_as: str) -> None:
    """`new` prend le nom de la base en service, qui devient `keep_as` : les deux changements de nom, ou aucun."""
    main, _kept, _new = _names(url)
    _sql(url, "postgres", f'alter database "{main}" allow_connections false')
    engine = _engine(url, "postgres")
    try:
        for attempt in range(8):
            try:
                with engine.begin() as c:
                    c.execute(text("select pg_terminate_backend(pid, 5000) from pg_stat_activity where datname in (:a, :b)"), {"a": main, "b": new})
                    c.exec_driver_sql(f'alter database "{main}" rename to "{keep_as}"')
                    c.exec_driver_sql(f'alter database "{new}" rename to "{main}"')
                break
            except Exception:
                if attempt == 7:
                    raise
                time.sleep(0.5)
    finally:
        reopen(url, keep_as)


def reopen(url: str, *also: str) -> None:
    """Connexions de nouveau acceptées (échange interrompu : la base en service resterait fermée)."""
    main = _names(url)[0]
    with _engine(url, "postgres").connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        closed = c.execute(text("select datname from pg_database where not datallowconn and datname = any(:n)"), {"n": [main, *also]}).scalars().all()
        for name in closed:
            c.exec_driver_sql(f'alter database "{name}" allow_connections true')


# --- Contrôles ------------------------------------------------------------------------------------------------------

_FORBIDDEN = {
    "schéma": "select nspname from pg_namespace where nspname !~ '^pg_' and nspname not in ('public', 'information_schema')",
    "extension": "select extname from pg_extension where extname <> 'plpgsql'",
    "fonction": f"select proname from pg_proc p join pg_namespace n on n.oid = p.pronamespace where nspname = 'public' "
                f"and not (proname = '{FUNCTION}' and pronargs = 0 and prokind = 'f' and not prosecdef)",
    "déclencheur": "select tgname from pg_trigger where not tgisinternal union all select evtname from pg_event_trigger",
    "règle": "select rulename from pg_rewrite where oid >= 16384",
    "objet": "select relname from pg_class c join pg_namespace n on n.oid = c.relnamespace where nspname = 'public' "
             "and relkind not in ('r', 'i', 'S', 't')",
    "type": "select typname from pg_type t join pg_namespace n on n.oid = t.typnamespace where nspname = 'public' "
            "and typtype not in ('e', 'c') and typcategory <> 'A'",
    "opérateur": "select oprname from pg_operator where oid >= 16384 union all select castfunc::text from pg_cast where oid >= 16384",
    "politique": "select polname from pg_policy",
    "réglage": "select unnest(setconfig) from pg_db_role_setting s join pg_database d on d.oid = s.setdatabase where datname = current_database()",
}


def inspect(c) -> None:
    """Refuse une base qui contient autre chose que ce que Theia crée."""
    for what, query in _FORBIDDEN.items():
        if found := c.execute(text(query)).scalars().first():
            raise BackupFailed(f"fichier refusé : {what} inconnu de Theia ({str(found)[:80]})")
    for expr in c.execute(text("select pg_get_expr(adbin, adrelid) from pg_attrdef")).scalars():
        if not _DEFAULT.match(expr):
            raise BackupFailed(f"fichier refusé : valeur par défaut inconnue de Theia ({expr[:80]})")
    # Index partiels ou calculés, contraintes de contrôle : jamais d'appel de fonction dans Theia.
    for expr in c.execute(text(
            "select coalesce(pg_get_expr(indpred, indrelid), '') || coalesce(pg_get_expr(indexprs, indrelid), '') from pg_index "
            "where indrelid >= 16384 union all select pg_get_expr(conbin, conrelid) from pg_constraint where contype = 'c' and connamespace = 'public'::regnamespace")).scalars():
        if _CALL.search(expr or ""):
            raise BackupFailed(f"fichier refusé : expression inconnue de Theia ({expr[:80]})")


def _scripts():
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    cfg = Config()
    cfg.set_main_option("script_location", os.environ.get("MAM_MIGRATIONS") or os.path.abspath("migrations"))
    return ScriptDirectory.from_config(cfg)


def compare(cur: Session, new: Session, missing) -> dict:
    """Aperçu : nombres d'éléments aujourd'hui et dans la sauvegarde, médias qui disparaissent ou reviennent."""
    def count(db, table):
        return db.scalar(text(f"select count(*) from {table}"))          # noms fixes (COUNTED)
    now_ids = set(cur.scalars(text("select id from assets")))
    old_ids = set(new.scalars(text("select id from assets")))
    lost, back = now_ids - old_ids, old_ids - now_ids
    titles = [{"code": code, "title": title} for code, title in cur.execute(
        text("select code, title from assets where id = any(:ids) order by created_at desc"), {"ids": sorted(lost, key=str)[:5000]}).all()[:SAMPLE]]
    keys = new.scalars(text("select storage_key from assets where id = any(:ids) and storage_id is null limit :n"),
                       {"ids": list(back), "n": CHECKED_FILES}).all()
    return {"counts": [{"what": t, "now": count(cur, t), "backup": count(new, t)} for t in COUNTED],
            "last_activity": (at := new.scalar(text("select max(created_at) from audit_events"))) and at.isoformat(),
            "lost": len(lost), "lost_sample": titles, "back": len(back), "back_without_file": sum(1 for k in keys if missing(k)),
            "running": count(cur, "workflow_runs where status in ('pending', 'running')")}


# --- Exécution ------------------------------------------------------------------------------------------------------

class Fetcher:
    """Sauvegardes d'un stockage SMB/NFS ou d'une destination distante : copiées dans le stockage objet par le service qui a
    les montages (transcoder) ; la suite est faite par `Restorer`."""

    def __init__(self, r, runner, storage, work_root: str | None = None):
        self.r, self.runner, self.storage, self.work_root = r, runner, storage, work_root

    def poll(self) -> bool:
        state = load(self.r)
        if not state or state["status"] != "waiting" or not state["source"].get("fetch"):
            return False
        try:
            state = change(self.r, ("waiting",), {"status": "fetching", "step": "copie du fichier depuis sa destination"}, state["id"])
        except RestoreConflict:
            return False
        key = f"{OBJECT_PREFIX}{state['id']}.dump"
        beat = _beater(self.r, state["id"], "fetching")
        try:
            with tempfile.TemporaryDirectory(prefix=TMP_PREFIX, dir=self.work_root) as work:
                path = os.path.join(work, "theia.dump")
                self._copy(state["source"]["backup_id"], path, beat)
                with open(path, "rb") as fh:
                    self.storage.put(key, dbbackup._Reader(fh, beat), "application/octet-stream")
            change(self.r, ("fetching",), {"status": "waiting", "step": None, "source": {**state["source"], "fetch": False, "key": key}}, state["id"])
        except Exception as exc:
            _failed(self.r, state["id"], exc)
        return True

    def _copy(self, backup_id: str, path: str, beat) -> None:
        with self.runner.session() as db:
            row = db.get(DbBackup, uuid.UUID(backup_id))
            if row is None or not row.path:
                raise BackupFailed("sauvegarde introuvable")
            kind, dest, rel = row.destination, row.destination_id, row.path
        with open(path, "wb") as out:
            if kind == "target":
                from mam.workflows import transfer
                with self.runner.session() as db:
                    target = transfer.get_target(db, dest)
                if target is None:
                    raise BackupFailed("destination supprimée (Paramètres → Destinations)")
                with transfer.connect(target) as remote:
                    remote.get(transfer.remote_path(target, rel), out, beat)
            else:
                *_x, directory = self.runner._deposit_dir({"storage_id": dest, "subdir": os.path.dirname(rel)})
                with open(os.path.join(directory, os.path.basename(rel)), "rb") as src:
                    shutil.copyfileobj(dbbackup._Reader(src, beat), out, 4 * 1024 * 1024)


def _beater(r, restore_id: str, status: str):
    last = [0.0]

    def beat(*_):
        if time.monotonic() - last[0] >= 5:
            last[0] = time.monotonic()
            change(r, (status,), {}, restore_id)                       # demande annulée entre-temps : RestoreConflict, arrêt
    return beat


def _failed(r, restore_id: str, exc: Exception) -> None:
    if isinstance(exc, RestoreConflict):                               # annulée pendant le travail : état déjà changé
        return
    message = str(exc) if isinstance(exc, (BackupFailed, RuntimeError)) else f"{type(exc).__name__}: {exc}"
    log.error("restauration de la base en échec : %s", message[:dbbackup.DIAGNOSTIC],
              extra={"event": "db_restore_failed", "action": "la base en service n'a pas été modifiée"})
    try:
        change(r, BUSY, {"status": "failed", "step": None, "error": message[:1000]}, restore_id)
    except RestoreConflict:
        pass


class Restorer:
    def __init__(self, r, session, database_url: str, storage, work_root: str | None = None, reindex=None):
        self.r, self.session, self.url, self.storage, self.work_root = r, session, database_url, storage, work_root
        self.reindex = reindex or _reindex
        self.main, self.kept, self.prepared = _names(database_url)

    def start(self) -> None:
        """Au démarrage : une base restée fermée par un arrêt au milieu de l'échange est rouverte."""
        reopen(self.url)

    def poll(self) -> bool:
        state = load(self.r)
        if state is None:
            return False
        status, rid = state["status"], state["id"]
        if status == "waiting" and not state["source"].get("fetch"):
            self._step(rid, "waiting", self._prepare, state)
        elif status == "apply":
            self._step(rid, "apply", self._apply, state)
        elif status == "revert":
            self._step(rid, "revert", self._revert, state)
        elif status == "cancel" or (status == "ready" and utcnow() - datetime.fromisoformat(state["created_at"]) > timedelta(hours=READY_HOURS)):
            self._clean(state)
            self.r.delete(KEY)
        elif status in ("fetching", "preparing", "applying") and time.time() - state["beat"] > STALE_SECONDS:
            reopen(self.url)
            self._clean(state)
            _failed(self.r, rid, BackupFailed("service arrêté pendant l'opération : recommencez"))
        else:
            return False
        return True

    def _step(self, rid: str, status: str, action, state: dict) -> None:
        try:
            change(self.r, (status,), {"status": "preparing" if status == "waiting" else "applying"}, rid)
            action(state)
        except Exception as exc:
            if not (isinstance(exc, RestoreConflict) and status == "waiting"):
                log.debug("restauration interrompue", exc_info=True)
            self._clean(load(self.r) or state)
            _failed(self.r, rid, exc)

    def _clean(self, state: dict) -> None:
        """Base préparée, compte provisoire et fichier déposé : supprimés. Jamais la base en service ni une ancienne."""
        key = state["source"].get("key")
        if key:
            try:
                self.storage.delete(key)
            except Exception:
                log.warning("fichier de restauration non supprimé du stockage : %s", key, extra={"event": "db_restore_leftover"})
        with _engine(self.url, "postgres").connect() as c:
            names = [n for n in c.execute(text("select datname from pg_database")).scalars() if self.prepared.match(n)]
            roles = c.execute(text("select rolname from pg_roles where rolname like 'theia\\_restore\\_%'")).scalars().all()
        _sql(self.url, "postgres", *(f'drop database if exists "{n}" with (force)' for n in names), *(f'drop role if exists "{n}"' for n in roles))

    # Préparation ----------------------------------------------------------------------------------------------------

    def _say(self, rid: str, status: str, step: str) -> None:
        change(self.r, (status,), {"step": step}, rid)

    def _prepare(self, state: dict) -> None:
        rid, begin = state["id"], time.monotonic()
        beat = _beater(self.r, rid, "preparing")
        self._clean({"source": {}})                                    # restes d'une tentative interrompue
        with tempfile.TemporaryDirectory(prefix=TMP_PREFIX, dir=self.work_root) as work:
            path = os.path.join(work, "theia.dump")
            self._say(rid, "preparing", "lecture complète du fichier")
            self._file(state["source"], path, beat)
            made_at, version = self._read(path, beat)
            head, known = self._versions()
            if version not in known:
                raise BackupFailed(f"cette sauvegarde vient d'une version plus récente de Theia (base {version}, ici {head}) : mettez Theia à jour d'abord")
            with self.session() as db:
                size = db.scalar(text("select pg_database_size(current_database())"))
            if self.work_root and shutil.disk_usage(self.work_root).free < 2 * size + 1024 ** 3:
                raise BackupFailed("pas assez de place sur le serveur de la base pour préparer une seconde base")
            stamp = utcnow().strftime("%Y%m%d%H%M%S")
            new = f"{self.main}_restauration_{stamp}"
            self._say(rid, "preparing", "restauration dans une base à part")
            self._load(path, new, f"theia_restore_{stamp}", version, beat)
        if version != head:
            self._say(rid, "preparing", "mise au niveau de la version installée")
            self._upgrade(new, beat)
        self._say(rid, "preparing", "comparaison avec la base actuelle")
        engine = _engine(self.url, new)
        with engine.begin() as c:
            for s in AFTER_RESTORE:
                c.exec_driver_sql(s)
        _sql(self.url, new, "analyze")
        with self.session() as cur, Session(engine) as db:
            preview = {**compare(cur, db, self._missing), "made_at": made_at, "version": version, "upgraded": version != head}
        change(self.r, ("preparing",), {"status": "ready", "step": None, "preview": preview, "new": new}, rid)
        log.info("restauration de la base prête (%s)", state["source"]["name"], extra={"event": "db_restore_ready", "seconds": round(time.monotonic() - begin, 1)})

    def _missing(self, key: str) -> bool:
        from mam.storage import ObjectNotFound
        try:
            self.storage.size(key)
        except ObjectNotFound:
            return True
        return False

    def _file(self, source: dict, path: str, beat) -> None:
        sha = None
        if source.get("backup_id"):
            with self.session() as db:
                row = db.get(DbBackup, uuid.UUID(source["backup_id"]))
                if row is None or not row.path:
                    raise BackupFailed("sauvegarde introuvable")
                sha, rel = row.sha256, row.path
        with open(path, "wb") as out:
            if source.get("key"):
                self.storage.download(source["key"], out)
            else:
                try:
                    with open(os.path.join(dbbackup.DbBackups._local_dir(), os.path.basename(rel)), "rb") as src:
                        shutil.copyfileobj(dbbackup._Reader(src, beat), out, 4 * 1024 * 1024)
                except FileNotFoundError:
                    raise BackupFailed("le fichier de cette sauvegarde n'est plus sur le serveur") from None
        if sha:
            with open(path, "rb") as fh:
                if hashlib.file_digest(dbbackup._Digestable(fh, beat), "sha256").hexdigest() != sha:
                    raise BackupFailed("fichier modifié ou abîmé depuis la sauvegarde (empreinte différente)")

    def _tool(self, *args: str, env: dict | None = None, beat, what: str) -> str:
        _dsn, base = dbbackup._conninfo(self.url)
        return dbbackup.DbBackups._exec([dbbackup.pg_tool("pg_restore"), *args], {**base, "TZ": "UTC", **(env or {})}, beat, what)

    def _read(self, path: str, beat) -> tuple[str | None, str]:
        """Date du dump et version de la base, après une lecture complète."""
        with open(path, "rb") as fh:
            if fh.read(5) != b"PGDMP":
                raise BackupFailed("ce fichier n'est pas une sauvegarde de Theia (fichier .dump attendu)")
        try:
            listing = self._tool("--list", path, beat=beat, what="lecture")
            self._tool("-f", os.devnull, path, beat=beat, what="lecture")
        except BackupFailed as exc:
            raise BackupFailed(f"fichier abîmé ou illisible : {exc}") from exc
        if " TABLE public alembic_version " not in listing or " TABLE public assets " not in listing:
            raise BackupFailed("ce fichier n'est pas une sauvegarde de Theia")
        data = self._tool("-a", "-t", "alembic_version", "-f", "-", path, beat=beat, what="lecture de la version")
        found = re.search(r"^COPY [^\n]*alembic_version[^\n]*\n([\w-]+)\n", data, re.M)
        if not found:
            raise BackupFailed("version de la base absente du fichier")
        made = re.search(r"Archive created at (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)", listing)
        return (made.group(1).replace(" ", "T") + "+00:00") if made else None, found.group(1)

    @staticmethod
    def _versions() -> tuple[str, set[str]]:
        scripts = _scripts()
        return scripts.get_current_head(), {r.revision for r in scripts.walk_revisions()}

    def _load(self, path: str, new: str, role: str, version: str, beat) -> None:
        password, admin = secrets.token_hex(24), make_url(self.url).username
        _sql(self.url, "postgres", f"create role \"{role}\" login nosuperuser nocreatedb nocreaterole noreplication password '{password}'",
             f'create database "{new}" owner "{role}" template template0', f'revoke connect on database "{new}" from public')
        url = make_url(self.url).set(database=new, username=role).render_as_string(hide_password=False)
        dsn, _env = dbbackup._conninfo(url)
        try:
            self._tool("-d", dsn, "--no-password", "--no-owner", "--no-privileges", "--exit-on-error", "--single-transaction", path,
                       env={"PGPASSWORD": password}, beat=beat, what="restauration")
            with _engine(self.url, new).begin() as c:
                c.exec_driver_sql("set local search_path = pg_catalog, public")
                inspect(c)
                if c.execute(text("select version_num from public.alembic_version")).scalars().all() != [version]:
                    raise BackupFailed("fichier refusé : version de la base incohérente")
                c.exec_driver_sql(f'reassign owned by "{role}" to "{admin}"')
                if c.execute(text("select 1 from pg_proc where proname = :f"), {"f": FUNCTION}).first():
                    c.exec_driver_sql(f"set local search_path = public; {self._function()}")
                c.exec_driver_sql(f'grant connect on database "{new}" to public')
        finally:
            _sql(self.url, "postgres", f'alter role "{role}" nologin')
        # Droits restants du compte provisoire : retirés avec lui.
        _sql(self.url, new, f'drop owned by "{role}"')
        _sql(self.url, "postgres", f'drop role "{role}"')

    @staticmethod
    def _function() -> str:
        return next(r.module.PG_FUNCTION for r in _scripts().walk_revisions() if hasattr(r.module, "PG_FUNCTION")).replace("%", "%%")

    def _upgrade(self, new: str, beat) -> None:
        url = make_url(self.url).set(database=new).render_as_string(hide_password=False)
        env = {**{k: v for k, v in os.environ.items() if k != "DATABASE_URL_FILE"}, "DATABASE_URL": url}
        dbbackup.DbBackups._exec([sys.executable, "-m", "alembic", "upgrade", "head"], env, beat, "mise à niveau de la base")

    # Échange --------------------------------------------------------------------------------------------------------

    def _exchange(self, state: dict, new: str, keep: str, action: str) -> None:
        """Ce qui doit suivre d'une base à l'autre, puis l'échange, puis la recherche."""
        rid = state["id"]
        backups = DbBackup.__table__
        with self.session() as cur:
            rights = cur.scalar(text("select max(version) from rights_version")) or 0
            rows = [dict(m) for m in cur.execute(backups.select()).mappings()]
        with _engine(self.url, new).begin() as c:
            # Droits en cache : numérotés ; un numéro déjà servi ferait appliquer ceux de l'autre base.
            c.execute(text("update rights_version set version = greatest(version, :v) + 1"), {"v": rights})
            # Historique des sauvegardes : il décrit les fichiers présents, pas le contenu de la base.
            c.execute(backups.delete())
            if rows:
                c.execute(backups.insert(), rows)
        swap(self.url, new, keep)
        change(self.r, ("applying",), {"status": "done", "step": "reconstruction de la recherche", "old": keep, "new": None, "action": action,
                                       "finished_at": utcnow().isoformat()}, rid)
        log.warning("base de Theia remplacée (%s) ; l'ancienne est gardée : %s", action, keep, extra={"event": "db_restored"})
        error = None
        try:
            from mam.api.deps import audit_event
            with self.session() as db:
                audit_event(db, "db_restored", user_id=state["by"], target_type="db_backup", target_id=state["source"]["name"][:64], kept=keep, mode=action)
            self.reindex(self.session, self.r)
        except Exception as exc:
            log.exception("base restaurée, mais recherche non reconstruite", extra={"event": "db_restore_reindex_failed", "action": "scripts/swarm.sh reindex"})
            error = f"base restaurée, mais la recherche n'a pas été reconstruite ({type(exc).__name__}) : lancez « reindex » (docs/deployment.md)"
        change(self.r, ("done",), {"step": None, "error": error}, rid)

    def _apply(self, state: dict) -> None:
        if not self.prepared.match(state.get("new") or ""):
            raise BackupFailed("base préparée absente : recommencez")
        self._exchange(state, state["new"], f"{self.main}_avant_{utcnow():%Y%m%d%H%M%S}", "restore")
        self._clean(state)

    def _revert(self, state: dict) -> None:
        if state["old"] not in {p["name"] for p in previous(self.url)}:
            raise BackupFailed("l'ancienne base n'existe plus")
        self._exchange(state, state["old"], f"{self.main}_annulee_{utcnow():%Y%m%d%H%M%S}", "revert")


def _reindex(session, r) -> None:
    from mam.search.index import get_search_index
    from mam.search.reindex import rebuild, run_locked
    index = get_search_index()
    index.ensure()
    if run_locked(r, lambda: rebuild(session, index)) is None:
        raise RuntimeError("reconstruction déjà en cours")


def run_forever(worker, stop, tick: float = 2.0) -> None:
    ready = not hasattr(worker, "start")
    while not stop.is_set():
        try:
            if not ready:
                worker.start()
                ready = True
            worker.poll()
        except Exception:
            log.exception("restauration de la base : erreur (nouvel essai)", extra={"event": "db_restore_error"})
            stop.wait(15)
        stop.wait(tick)
