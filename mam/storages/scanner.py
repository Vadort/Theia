"""Indexation en place et réconciliation des stockages SMB/NFS (fil de fond du service indexer).

Un scan parcourt le montage et compare à PostgreSQL (clé unique stockage + chemin relatif) :
- fichier nouveau et stable (non modifié depuis STORAGE_STABLE_SECONDS) → asset créé dans le dossier du
  stockage, tâche d'indexation (puis vignette et proxy, dans la limite des 8 conteneurs FFmpeg) ;
- fichier modifié (taille ou date) → asset mis à jour et réindexé, dérivés régénérés ;
- fichier disparu → asset marqué « absent du stockage » (jamais supprimé automatiquement) ;
- fichier réapparu → marque retirée ;
- fichier en cours d'écriture, chemin trop long, lien symbolique, fichier caché → ignoré (compté).
Un stockage non monté n'est jamais scanné : un montage perdu ne passe pas pour « tout a été supprimé ».
Les scans automatiques (STORAGE.scan_interval_minutes) détectent les changements faits hors du MAM."""
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from mam import metrics, tracing
from mam.config import Settings, get_settings
from mam.models import Asset, AssetStatus, Storage, StorageScan
from mam.mediatypes import mime_for
from mam.storages.files import external_key, is_mounted, mount_dir

log = logging.getLogger("mam.storages.scanner")
INDEX_QUEUE = "index"
MAX_ERRORS_KEPT = 20
PROGRESS_EVERY_FILES = 100      # avancement publié et pause vérifiée tous les N fichiers…
PROGRESS_EVERY_SECONDS = 2.0    # … ou toutes les N secondes



def utcnow() -> datetime:
    return datetime.now(timezone.utc)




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

    # Planification ---------------------------------------------------------------------------------
    def schedule_due(self) -> int:
        """Crée les scans automatiques échus (stockages montés, intervalle > 0, aucun scan en attente)."""
        created = 0
        now = utcnow()
        with self.session() as db:
            for s in db.scalars(select(Storage).where(Storage.enabled.is_(True), Storage.state == "mounted",
                                                      Storage.scan_interval_minutes > 0, Storage.scan_paused.is_(False))):
                last = s.last_scan_at.replace(tzinfo=timezone.utc) if s.last_scan_at and not s.last_scan_at.tzinfo else s.last_scan_at
                if last and now - last < timedelta(minutes=s.scan_interval_minutes):
                    continue
                busy = db.scalar(select(StorageScan.id).where(StorageScan.storage_id == s.id,
                                                              StorageScan.status.in_(("pending", "running"))).limit(1))
                if busy is None:
                    db.add(StorageScan(storage_id=s.id, status="pending", trigger="schedule"))
                    created += 1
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
            sid, folder_id, paused = storage.id, storage.folder_id, storage.scan_paused
            ok = storage.enabled and storage.state == "mounted" and \
                is_mounted(self.settings.storage_mount_root, sid, self.require_mount)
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
            log.exception("scan du stockage en échec", extra={"storage_id": str(sid)})
            self._end(scan_id, "failed", error=f"scan interrompu : {type(exc).__name__}: {str(exc)[:300]}")
        finally:
            metrics.SCAN_DURATION.observe(time.monotonic() - started)

    def _walk(self, root: str, stats: dict, errors: list):
        """Fichiers candidats (chemin relatif, taille, mtime), sans suivre les liens ni les fichiers cachés."""
        def onerror(exc):
            stats["skipped"] += 1
            if len(errors) < MAX_ERRORS_KEPT:
                errors.append(f"{os.path.relpath(getattr(exc, 'filename', root) or root, root)} : {exc.strerror}")
        for dirpath, dirnames, filenames in os.walk(root, onerror=onerror, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith((".", "#", "@")))
            for name in sorted(filenames):
                if name.startswith(".") or name.rsplit(".", 1)[-1].lower() not in self.extensions or "." not in name:
                    continue
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, root)
                try:
                    st = os.lstat(full)
                except OSError as exc:
                    onerror(exc)
                    continue
                if not os.path.isfile(full) or os.path.islink(full):
                    continue
                if len(rel) > 400 or "\x00" in rel:
                    stats["skipped"] += 1
                    if len(errors) < MAX_ERRORS_KEPT:
                        errors.append(f"{rel[:120]}… : chemin trop long (400 caractères au plus)")
                    continue
                yield rel, st.st_size, st.st_mtime

    def _scan(self, scan_id, sid, folder_id) -> None:
        root = mount_dir(self.settings.storage_mount_root, sid)
        stats = {"files_seen": 0, "added": 0, "updated": 0, "missing": 0, "restored": 0, "skipped": 0}
        errors: list[str] = []
        seen: set[str] = set()
        to_index: list[str] = []
        now = self.clock()
        cancelled = False
        checkpoint = time.monotonic()
        with self.session() as db:
            known = {a.location_path: a for a in db.scalars(select(Asset).where(Asset.storage_id == sid))}
            for rel, size, mtime in self._walk(root, stats, errors):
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
                asset = known.get(rel)
                if now - mtime < self.settings.storage_stable_seconds:
                    stats["skipped"] += 1                     # en cours d'écriture : repris au prochain scan
                    continue
                if asset is None:
                    asset = Asset(id=uuid.uuid4(), title=title_for(os.path.basename(rel)),
                                  filename=os.path.basename(rel)[:255], mime_type=mime_for(rel), size_bytes=size,
                                  storage_key=external_key(sid, rel), folder_id=folder_id, storage_id=sid,
                                  location_path=rel, location_mtime=mtime, status=AssetStatus.PENDING)
                    db.add(asset)
                    stats["added"] += 1
                    to_index.append(str(asset.id))
                else:
                    if asset.missing_since is not None:
                        asset.missing_since = None
                        stats["restored"] += 1
                    if asset.size_bytes != size or asset.location_mtime != mtime:
                        asset.size_bytes, asset.location_mtime = size, mtime
                        asset.status, asset.error = AssetStatus.PENDING, None
                        stats["updated"] += 1
                        to_index.append(str(asset.id))
                if len(to_index) and len(to_index) % 200 == 0:
                    db.commit()
            partial = cancelled or any("scan partiel" in e for e in errors)
            if not partial and is_mounted(self.settings.storage_mount_root, sid, self.require_mount):
                for rel, asset in known.items():
                    if rel not in seen and asset.missing_since is None:
                        asset.missing_since = utcnow()
                        stats["missing"] += 1
            db.commit()
        for asset_id in to_index:
            try:
                self.queue.enqueue(INDEX_QUEUE, "index", asset_id)
            except Exception:
                log.exception("tâche d'indexation non créée (le rattrapage la reprendra)")
        if cancelled:
            self._end(scan_id, "cancelled", stats=stats, errors=errors,
                      error="indexation mise en pause : médias déjà trouvés conservés, aucun marqué absent")
            log.info("scan du stockage mis en pause", extra={"storage_id": str(sid), **stats})
            return
        self._end(scan_id, "completed", stats=stats, errors=errors)
        log.info("scan du stockage terminé", extra={"storage_id": str(sid), **stats})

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
                storage.last_scan_at = utcnow()
            db.commit()

    def run_forever(self, stop: threading.Event, interval: float = 5.0) -> None:
        self.recover()
        while not stop.is_set():
            try:
                self.schedule_due()
                self.run_pending()
            except Exception:
                log.exception("planification des scans impossible (nouvel essai)")
            stop.wait(interval)
