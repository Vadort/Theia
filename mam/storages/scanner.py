"""Indexation en place et réconciliation des stockages SMB/NFS (fil de fond du service indexer).

Un scan parcourt le montage et compare à PostgreSQL (clé unique stockage + chemin relatif) :
- fichier nouveau et stable → asset créé dans le dossier du stockage, tâche d'indexation (puis vignette et proxy,
  dans la limite des conteneurs FFmpeg). « Stable » : **même taille et même date entre deux observations espacées
  d'au moins STORAGE_STABLE_SECONDS**, et fichier lisible. La date seule ne suffit pas (une copie `cp -p`, robocopy ou
  rsync conserve la date d'origine). Les fichiers en attente (`storage_pending_files`) sont revérifiés entre deux
  scans par un simple `stat` (confirm_pending), sans reparcourir le partage ;
- fichier modifié (taille ou date) → asset mis à jour et réindexé, dérivés régénérés ;
- fichier disparu → asset marqué « absent du stockage » (jamais supprimé automatiquement) ;
- fichier réapparu → marque retirée ;
- fichier écrit par un workflow (« Déposer sur un stockage », vidéo à côté de l'original… : `storage_companion_files`) → ignoré ;
- chemin trop long, lien symbolique, fichier caché (dont les `.xxx.partial` de l'ingest) → ignoré.
Tous les dossiers et sous-dossiers du partage sont parcourus (stockage en lecture seule ou en lecture/écriture),
**sauf les dossiers créés par Theia** :
- dossiers cachés de travail (`.theia-send-*`, fichiers témoins `.theia-access-*`, et tout dossier `.`, `#`, `@`) ;
- dossiers surveillés par le déclencheur « Watch folder » d'un workflow : leurs fichiers sont importés par le workflow,
  jamais indexés ici (un fichier n'est jamais pris deux fois) ;
- dossiers de destination des ingests (SRT, MXL…) sur ce stockage : `storage_subdir` des sources et des enregistrements,
  anciens compris. L'ingest y crée lui-même ses assets (indexés en place) : le scanner n'y entre pas, et les assets
  qui s'y trouvent ne sont jamais marqués absents par un scan. Un ingest écrit à la racine du partage (sans sous-dossier)
  n'exclut rien : ses fichiers, déjà connus (même chemin), ne créent pas de doublon.
Un stockage non monté n'est jamais scanné : un montage perdu ne passe pas pour « tout a été supprimé ».
Les scans automatiques (STORAGE.scan_interval_minutes) détectent les changements faits hors de Theia.

Surveillance (watch folder, `Storage.watch_enabled`) : scan initial à l'activation, puis toutes les
`watch_interval_seconds` (60 s au moins : charge maîtrisée sur SMB/NFS, aucune dépendance aux notifications de
fichiers, qui ne remontent pas les changements faits par d'autres clients du partage), et scan de réconciliation dès
que le stockage est remonté après une coupure (état « mounted » plus récent que le dernier scan).
Theia ne fait que lire : aucun fichier source n'est jamais modifié, déplacé ni supprimé.
Stockages de playout (étiquette `ply`, destinations « Send to ») : jamais planifiés, scannés ni surveillés."""
import logging
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from mam import metrics, tracing
from mam.config import Settings, get_settings
from mam.models import (PLAYOUT_TAG, Asset, AssetStatus, IngestRecording, IngestSource, Storage, StorageCompanionFile,
                        StoragePendingFile, StorageScan)
from mam.mediatypes import mime_for
from mam.storages.files import archived_in_place, external_key, is_mounted, mount_dir

log = logging.getLogger("mam.storages.scanner")
INDEX_QUEUE = "index"
MAX_ERRORS_KEPT = 20
PROGRESS_EVERY_FILES = 1000     # avancement publié et pause vérifiée tous les N fichiers…
PROGRESS_EVERY_SECONDS = 2.0    # … ou toutes les N secondes
WATCH_MIN_INTERVAL_SECONDS = 60


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def readable(path: str) -> str | None:
    """None si le fichier se lit (premier octet) ; sinon la raison (droits du partage, verrou d'écriture…)."""
    try:
        with open(path, "rb") as f:
            f.read(1)
        return None
    except OSError as exc:
        return f"lecture impossible : {exc.strerror or type(exc).__name__}"


def theia_dirs(db, storage_id) -> set[str]:
    """Dossiers (chemins relatifs) réservés par Theia sur ce stockage (ingests, watch folders des workflows, sauvegardes de la base) : exclus
    du scan."""
    dirs = set(db.scalars(select(IngestSource.storage_subdir).where(IngestSource.storage_id == storage_id)))
    dirs |= set(db.scalars(select(IngestRecording.storage_subdir).where(IngestRecording.storage_id == storage_id)))
    # Dossiers des déclencheurs « Watch folder » des workflows : leurs fichiers sont importés par le workflow, jamais
    # indexés par le stockage (sinon chaque fichier serait pris deux fois).
    from mam.workflows.triggers import watch_dirs
    dirs |= watch_dirs(db, storage_id)
    from mam.dbbackup import backup_dirs
    dirs |= backup_dirs(db, storage_id)
    return {d.strip("/") for d in dirs if d and d.strip("/")}


def excluded(rel: str, dirs: set[str]) -> bool:
    """Vrai si le chemin relatif est dans (ou est) un dossier exclu."""
    return any(rel == d or rel.startswith(d + "/") for d in dirs)


def is_companion(db, storage_id, path: str) -> bool:
    """Vrai si ce fichier a été écrit par un workflow (jamais indexé), sauf s'il a remplacé un média déjà connu."""
    if db.scalar(select(Asset.id).where(Asset.storage_id == storage_id, Asset.location_path == path)) is not None:
        return False
    return db.scalar(select(StorageCompanionFile.id).where(StorageCompanionFile.storage_id == storage_id,
                                                           StorageCompanionFile.path == path)) is not None


def title_for(name: str) -> str:
    base = name.rsplit(".", 1)[0] if "." in name else name
    return " ".join(base.replace("_", " ").split())[:255] or name[:255]


class Scanner:
    def __init__(self, session_factory, queue, settings: Settings | None = None, require_mount: bool = True,
                 clock=time.time):
        self.session = session_factory
        self.queue = queue
        self.settings = settings or get_settings()
        self.require_mount = require_mount
        self.clock = clock
        self.extensions = {e.strip().lower().lstrip(".") for e in self.settings.storage_media_extensions.split(",") if e.strip()}

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), timezone.utc)

    # Planification ---------------------------------------------------------------------------------
    def schedule_due(self) -> int:
        """Crée les scans automatiques échus (stockages montés, non en pause, aucun scan en attente) :
        - surveillés : toutes les `watch_interval_seconds`, et tout de suite après une remontée (réconciliation) ;
        - autres : toutes les `scan_interval_minutes` (0 : manuel)."""
        created = 0
        now = self._now()
        with self.session() as db:
            for s in db.scalars(select(Storage).where(Storage.enabled.is_(True), Storage.state == "mounted",
                                                      Storage.scan_paused.is_(False))):
                if s.is_playout:                  # stockage de playout : jamais indexé ni surveillé
                    continue
                last, mounted_at = _aware(s.last_scan_at), _aware(s.state_at)
                if s.watch_enabled:
                    interval = timedelta(seconds=max(WATCH_MIN_INTERVAL_SECONDS, s.watch_interval_seconds or 0))
                    if last is None or (mounted_at and mounted_at > last):
                        trigger = "reconnect" if last is not None else "watch_start"
                    elif now - last >= interval:
                        trigger = "watch"
                    else:
                        continue
                else:
                    if s.scan_interval_minutes <= 0 or (last and now - last < timedelta(minutes=s.scan_interval_minutes)):
                        continue
                    trigger = "schedule"
                busy = db.scalar(select(StorageScan.id).where(StorageScan.storage_id == s.id,
                                                              StorageScan.status.in_(("pending", "running"))).limit(1))
                if busy is None:
                    db.add(StorageScan(storage_id=s.id, status="pending", trigger=trigger))
                    created += 1
                    if trigger == "reconnect":
                        log.info("stockage remonté : réconciliation des changements manqués",
                                 extra={"event": "storage_watch_reconnect", "storage_id": str(s.id)})
            db.commit()
        return created

    def run_pending(self) -> int:
        with self.session() as db:
            ids = list(db.scalars(select(StorageScan.id).where(StorageScan.status == "pending")
                                  .order_by(StorageScan.created_at)))
        for scan_id in ids:
            self.run(scan_id)
        return len(ids)

    def recover(self) -> None:
        """Au démarrage : un scan « running » a été interrompu ; il est relancé depuis le début."""
        with self.session() as db:
            db.execute(update(StorageScan).where(StorageScan.status == "running").values(status="pending"))
            db.commit()

    # Scan ------------------------------------------------------------------------------------------
    def run(self, scan_id: uuid.UUID) -> None:
        with self.session() as db:
            scan = db.get(StorageScan, scan_id)
            if scan is None or scan.status != "pending":
                return
            storage = db.get(Storage, scan.storage_id)
            scan.status, scan.started_at = "running", utcnow()
            db.commit()
            sid, folder_id, paused, playout = storage.id, storage.folder_id, storage.scan_paused, storage.is_playout
            ok = storage.enabled and storage.state == "mounted" and \
                is_mounted(self.settings.storage_mount_root, sid, self.require_mount)
        if playout:
            self._end(scan_id, "cancelled", error="stockage de playout (ply) : jamais indexé")
            return
        if paused:
            self._end(scan_id, "cancelled", error="indexation en pause : scan non lancé")
            return
        if not ok:
            self._end(scan_id, "failed", error="stockage non monté : scan impossible (aucun média marqué absent)")
            return
        started = time.monotonic()
        try:
            with tracing.span("storage scan", **{"mam.storage_id": str(sid)}):
                self._scan(scan_id, sid, folder_id)
        except Exception as exc:
            log.exception("scan du stockage interrompu par une erreur : aucun média marqué absent, nouvel essai au prochain scan", extra={"event": "storage_scan_failed", "action": "consulter « error » ; vérifier l'accès au partage si l'erreur se répète", "storage_id": str(sid)})
            self._end(scan_id, "failed", error=f"scan interrompu : {type(exc).__name__}: {str(exc)[:300]}")
        finally:
            metrics.SCAN_DURATION.observe(time.monotonic() - started)

    def _list_dir(self, root: str, rel_dir: str, skip_dirs) -> tuple[list[str], list[tuple], list[OSError]]:
        """Lit un dossier (fil du pool de parcours) : sous-dossiers à parcourir, fichiers candidats (chemin relatif,
        taille, mtime) et erreurs, triés. Un seul `stat` par média : le type (dossier, fichier, lien) vient de la
        lecture du dossier elle-même (d_type), sans aller-retour de plus vers le partage."""
        path = root if rel_dir == "." else os.path.join(root, rel_dir)
        subdirs: list[str] = []
        files: list[tuple] = []
        errs: list[OSError] = []
        try:
            with os.scandir(path) as it:
                entries = list(it)
        except OSError as exc:
            return subdirs, files, [exc]
        for entry in entries:
            name = entry.name
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            try:
                if entry.is_dir(follow_symlinks=False):
                    if not name.startswith((".", "#", "@")) and not excluded(rel, skip_dirs):
                        subdirs.append(rel)
                    continue
                if not entry.is_file(follow_symlinks=False):      # lien symbolique, socket…
                    continue
            except OSError as exc:
                errs.append(exc)
                continue
            if name.startswith(".") or "." not in name or name.rsplit(".", 1)[-1].lower() not in self.extensions:
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                errs.append(exc)
                continue
            files.append((rel, st.st_size, st.st_mtime))
        subdirs.sort()
        files.sort()
        return subdirs, files, errs

    def _walk(self, root: str, stats: dict, errors: list, skip_dirs: frozenset | set = frozenset(),
              unreadable: set | None = None):
        """Fichiers candidats (chemin relatif, taille, mtime) de tous les sous-dossiers, sans suivre les liens, sans
        fichiers ni dossiers cachés, et sans entrer dans les dossiers créés par Theia (`skip_dirs`, relatifs).
        `unreadable` reçoit les chemins relatifs (dossiers ou fichiers) illisibles pendant ce parcours.
        Les dossiers sont lus en parallèle (STORAGE_SCAN_WORKERS fils : la latence SMB/NFS se cumule sinon d'un
        dossier à l'autre), mais rendus dans le même ordre qu'un parcours séquentiel (profondeur d'abord, trié)."""
        def onerror(exc):
            if unreadable is not None:
                unreadable.add(os.path.relpath(getattr(exc, "filename", None) or root, root))
            stats["skipped"] += 1
            if len(errors) < MAX_ERRORS_KEPT:
                errors.append(f"{os.path.relpath(getattr(exc, 'filename', root) or root, root)} : {exc.strerror}")
        pool = ThreadPoolExecutor(max_workers=max(1, self.settings.storage_scan_workers),
                                  thread_name_prefix="storage-walk")
        try:
            stack = [pool.submit(self._list_dir, root, ".", skip_dirs)]
            while stack:
                subdirs, files, errs = stack.pop().result()
                # Sous-dossiers demandés avant de rendre les fichiers : leur lecture avance pendant le traitement.
                stack.extend(reversed([pool.submit(self._list_dir, root, d, skip_dirs) for d in subdirs]))
                for exc in errs:
                    onerror(exc)
                for rel, size, mtime in files:
                    if len(rel) > 400 or "\x00" in rel:
                        stats["skipped"] += 1
                        if len(errors) < MAX_ERRORS_KEPT:
                            errors.append(f"{rel[:120]}… : chemin trop long (400 caractères au plus)")
                        continue
                    yield rel, size, mtime
        finally:
            pool.shutdown(wait=False, cancel_futures=True)   # scan arrêté (pause, limite) : lectures restantes annulées

    def _scan(self, scan_id, sid, folder_id) -> None:
        root = mount_dir(self.settings.storage_mount_root, sid)
        stats = {"files_seen": 0, "added": 0, "updated": 0, "missing": 0, "restored": 0, "skipped": 0, "pending": 0}
        errors: list[str] = []
        seen: set[str] = set()
        to_index: list[str] = []
        cancelled = False
        checkpoint = time.monotonic()
        with self.session() as db:
            # Assets connus : quelques colonnes seulement (pas d'objets ORM complets ni de colonnes JSON pour un
            # partage de 100 000 fichiers). L'objet complet n'est chargé que pour un fichier ajouté ou modifié
            # (_accept) ; restaurés et absents sont mis à jour en masse par identifiant.
            rows = {r.location_path: r for r in db.execute(
                select(Asset.id, Asset.location_path, Asset.size_bytes, Asset.location_mtime, Asset.missing_since)
                .where(Asset.storage_id == sid))}
            known: dict = {}
            restored: list = []
            pending = {p.path: p for p in db.scalars(select(StoragePendingFile).where(StoragePendingFile.storage_id == sid))}
            skip = theia_dirs(db, sid)
            companions = set(db.scalars(select(StorageCompanionFile.path).where(StorageCompanionFile.storage_id == sid)))
            # Dossiers ou fichiers illisibles pendant ce scan (partage qui se reconnecte : « Host is down ») : leur
            # contenu n'a pas été vu, il n'est donc jamais marqué absent (constaté en production après un remontage).
            unreadable: set[str] = set()
            for rel, size, mtime in self._walk(root, stats, errors, skip, unreadable):
                if stats["files_seen"] >= self.settings.storage_scan_max_files:
                    errors.append(f"limite de {self.settings.storage_scan_max_files} fichiers atteinte : scan partiel")
                    break
                if stats["files_seen"] % PROGRESS_EVERY_FILES == 0 or time.monotonic() - checkpoint >= PROGRESS_EVERY_SECONDS:
                    # Point de contrôle : avancement visible dans l'interface, et arrêt si l'indexation est mise en pause
                    # (les médias déjà trouvés sont conservés et indexés ; rien n'est marqué absent).
                    checkpoint = time.monotonic()
                    db.execute(update(StorageScan).where(StorageScan.id == scan_id).values(**stats))
                    paused = db.scalar(select(Storage.scan_paused).where(Storage.id == sid))
                    db.commit()
                    if paused:
                        cancelled = True
                        break
                stats["files_seen"] += 1
                seen.add(rel)
                row = rows.get(rel)
                if row is None and rel in companions:         # fichier annexe écrit par un workflow : jamais un média
                    if rel in pending:
                        db.delete(pending.pop(rel))
                    continue
                if row is not None and row.missing_since is not None:
                    restored.append(row.id)
                    stats["restored"] += 1
                if row is not None and row.size_bytes == size and row.location_mtime == mtime:
                    if rel in pending:                        # revenu à l'état indexé : plus rien à attendre
                        db.delete(pending.pop(rel))
                    continue
                outcome = self._observe(db, sid, folder_id, root, rel, size, mtime, pending, known)
                if outcome in ("added", "updated"):
                    stats[outcome] += 1
                    to_index.append(str(known[rel].id))
                elif outcome == "pending":
                    stats["pending"] += 1
                if len(to_index) and len(to_index) % 200 == 0:
                    db.commit()
            db.flush()
            self._set_missing(db, restored, None)
            partial = cancelled or any("scan partiel" in e for e in errors)
            if not partial and is_mounted(self.settings.storage_mount_root, sid, self.require_mount):
                # Fichiers annexes effacés du stockage : oubliés (un futur fichier de ce nom sera indexé). Les lignes
                # récentes sont gardées : le fichier est peut-être en cours d'écriture ; celles d'un type jamais parcouru
                # (srt, xml…) aussi : le scan ne sait pas si le fichier existe encore.
                lost = [rel for rel in companions
                        if rel not in seen and rel.rsplit(".", 1)[-1].lower() in self.extensions
                        and not excluded(rel, skip) and "." not in unreadable and not excluded(rel, unreadable)]
                for i in range(0, len(lost), 500):
                    db.execute(delete(StorageCompanionFile).where(
                        StorageCompanionFile.storage_id == sid, StorageCompanionFile.path.in_(lost[i:i + 500]),
                        StorageCompanionFile.written_at < self._now() - timedelta(hours=1)))
                gone = [row.id for rel, row in rows.items()
                        if rel not in seen and row.missing_since is None and not excluded(rel, skip)
                        and "." not in unreadable and not excluded(rel, unreadable)]
                self._set_missing(db, gone, utcnow())
                stats["missing"] += len(gone)
                for rel, p in pending.items():               # disparu avant la fin de sa copie (ou dossier exclu)
                    if rel not in seen and "." not in unreadable and not excluded(rel, unreadable):
                        db.delete(p)
            db.commit()
        for asset_id in to_index:
            try:
                self.queue.enqueue(INDEX_QUEUE, "index", asset_id)
            except Exception:
                log.exception("média trouvé sur le stockage mais tâche d'indexation non créée (Redis injoignable) : le rattrapage la créera", extra={"event": "storage_index_task_not_queued", "action": "si le message se répète : vérifier le service Redis"})
        if cancelled:
            self._end(scan_id, "cancelled", stats=stats, errors=errors,
                      error="indexation mise en pause : médias déjà trouvés conservés, aucun marqué absent")
            log.info("scan du stockage mis en pause", extra={"storage_id": str(sid), **stats})
            return
        self._end(scan_id, "completed", stats=stats, errors=errors)
        log.info("scan du stockage terminé : %d fichier(s) vu(s), %d ajouté(s), %d modifié(s), %d absent(s)",
                 stats.get("files_seen", 0), stats.get("added", 0), stats.get("updated", 0), stats.get("missing", 0),
                 extra={"event": "storage_scan_completed", "storage_id": str(sid), **stats})

    @staticmethod
    def _set_missing(db, ids: list, value) -> None:
        """missing_since en masse (par lots : nombre de paramètres limité côté PostgreSQL)."""
        for i in range(0, len(ids), 5000):
            db.execute(update(Asset).where(Asset.id.in_(ids[i:i + 5000])).values(missing_since=value)
                       .execution_options(synchronize_session=False))

    # Stabilité et création des assets ---------------------------------------------------------------
    def _observe(self, db, sid, folder_id, root, rel, size, mtime, pending: dict, known: dict) -> str:
        """Fichier nouveau ou modifié. Indexé seulement s'il garde la même taille et la même date depuis au moins
        STORAGE_STABLE_SECONDS et qu'il est lisible ; sinon noté en attente (« pending »)."""
        now = self._now()
        p = pending.get(rel)
        if p is None or p.size != size or p.mtime != mtime:
            if p is None:
                p = StoragePendingFile(storage_id=sid, path=rel)
                db.add(p)
                pending[rel] = p
            p.size, p.mtime, p.observed_at, p.note = size, mtime, now, None
            return "pending"
        if now - _aware(p.observed_at) < timedelta(seconds=self.settings.storage_stable_seconds):
            return "pending"
        problem = readable(os.path.join(root, rel))
        if problem:
            p.note = problem                                 # droits du partage, verrou : rien n'est forcé
            return "pending"
        db.delete(pending.pop(rel))
        return self._accept(db, sid, folder_id, rel, size, mtime, known)

    def _accept(self, db, sid, folder_id, rel, size, mtime, known: dict) -> str:
        """Crée ou met à jour l'asset du fichier stable. Sans doublon : l'asset a pu être créé entre-temps par
        l'ingest (même clé stockage + chemin) ; il est alors repris tel quel."""
        asset = known.get(rel) or db.scalar(select(Asset).where(Asset.storage_id == sid, Asset.location_path == rel))
        if asset is None:
            asset = Asset(id=uuid.uuid4(), title=title_for(os.path.basename(rel)), filename=os.path.basename(rel)[:255],
                          mime_type=mime_for(rel), size_bytes=size, storage_key=external_key(sid, rel),
                          folder_id=folder_id, storage_id=sid, location_path=rel, location_mtime=mtime,
                          status=AssetStatus.PENDING, archive=archived_in_place(db.get(Storage, sid), rel, size))
            try:
                with db.begin_nested():
                    db.add(asset)
            except IntegrityError:                           # créé au même instant par l'ingest
                asset = db.scalar(select(Asset).where(Asset.storage_id == sid, Asset.location_path == rel))
                known[rel] = asset
                return "duplicate"
            known[rel] = asset
            return "added"
        known[rel] = asset
        asset.missing_since = None
        if asset.size_bytes == size and asset.location_mtime == mtime:
            return "duplicate"                               # déjà indexé (ex. par l'ingest) : aucune tâche de plus
        asset.size_bytes, asset.location_mtime = size, mtime
        if asset.archive:
            asset.archive = {**asset.archive, "size": size}
        asset.status, asset.error = AssetStatus.PENDING, None
        return "updated"

    def confirm_pending(self) -> int:
        """Entre deux scans : revérifie (stat seulement) les fichiers en attente dont la période de stabilité est
        écoulée, sur les stockages montés et non en pause. Retourne le nombre d'assets créés ou mis à jour."""
        limit = self._now() - timedelta(seconds=self.settings.storage_stable_seconds)
        to_index: list[str] = []
        with self.session() as db:
            rows = db.execute(select(StoragePendingFile, Storage.folder_id, Storage.tags).join(Storage, Storage.id == StoragePendingFile.storage_id)
                              .where(Storage.enabled.is_(True), Storage.state == "mounted", Storage.scan_paused.is_(False),
                                     StoragePendingFile.observed_at <= limit).limit(500)).all()
            mounted: dict = {}
            reserved: dict = {}
            for p, folder_id, tags in rows:
                if PLAYOUT_TAG in (tags or []):           # stockage de playout : jamais indexé
                    continue
                sid = p.storage_id
                if sid not in reserved:
                    reserved[sid] = theia_dirs(db, sid)
                if excluded(p.path, reserved[sid]) or is_companion(db, sid, p.path):   # dossier réservé, fichier annexe
                    db.delete(p)
                    continue
                if sid not in mounted:
                    mounted[sid] = is_mounted(self.settings.storage_mount_root, sid, self.require_mount)
                if not mounted[sid]:
                    continue                                  # montage perdu : rien n'est conclu
                root = mount_dir(self.settings.storage_mount_root, sid)
                try:
                    st = os.lstat(os.path.join(root, p.path))
                except FileNotFoundError:
                    db.delete(p)                              # supprimé ou renommé avant la fin de la copie
                    continue
                except OSError as exc:
                    p.note = f"lecture impossible : {exc.strerror}"
                    continue
                busy = db.scalar(select(StorageScan.id).where(StorageScan.storage_id == sid,
                                                              StorageScan.status == "running").limit(1))
                if busy is not None:
                    continue                                  # le scan en cours s'en charge
                known: dict = {}
                outcome = self._observe(db, sid, folder_id, root, p.path, st.st_size, st.st_mtime, {p.path: p}, known)
                if outcome in ("added", "updated"):
                    to_index.append(str(known[p.path].id))
            db.commit()
        for asset_id in to_index:
            try:
                self.queue.enqueue(INDEX_QUEUE, "index", asset_id)
            except Exception:
                log.exception("média trouvé sur le stockage mais tâche d'indexation non créée (Redis injoignable) : le rattrapage la créera", extra={"event": "storage_index_task_not_queued", "action": "si le message se répète : vérifier le service Redis"})
        if to_index:
            log.info("fichiers stabilisés indexés", extra={"event": "storage_pending_confirmed", "count": len(to_index)})
        return len(to_index)

    def _end(self, scan_id, status: str, stats: dict | None = None, errors: list | None = None, error: str | None = None):
        metrics.SCANS.labels(status).inc()
        for key, value in (stats or {}).items():
            metrics.SCAN_FILES.labels("seen" if key == "files_seen" else key).inc(value)
        with self.session() as db:
            scan = db.get(StorageScan, scan_id)
            scan.status, scan.ended_at, scan.error = status, utcnow(), error
            for k, v in (stats or {}).items():
                setattr(scan, k, v)
            scan.errors = errors or None
            storage = db.get(Storage, scan.storage_id)
            if storage is not None:
                storage.last_scan_at = self._now()
            db.commit()

    def run_forever(self, stop: threading.Event, interval: float = 5.0) -> None:
        # Reprise des scans interrompus dans la boucle : en Swarm (pas d'ordre de démarrage), PostgreSQL peut être
        # injoignable au lancement ; hors de la boucle, l'exception tuait ce fil et plus aucun scan ne partait.
        recovered = False
        while not stop.is_set():
            try:
                if not recovered:
                    self.recover()
                    recovered = True
                self.schedule_due()
                self.run_pending()
                self.confirm_pending()
            except Exception:
                log.exception("planification des scans de stockage impossible (PostgreSQL injoignable ?) : nouvel essai dans quelques secondes", extra={"event": "storage_schedule_failed", "action": "si le message se répète : vérifier le service PostgreSQL"})
            stop.wait(interval)
