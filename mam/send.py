"""« Send to » : envoi d'un média vers un stockage de playout (étiquette `ply`) monté en SMB ou NFS.

Ce qui est envoyé (`plan_source`) :
- le format pivot de Theia (Paramètres) quand il est prêt pour le format courant ;
- l'original, sans aucun transcodage, quand il est déjà conforme au format pivot (le pivot « utilise l'original ») ;
- l'original tel quel quand aucun format pivot n'est configuré, ou pour un média qui n'est pas une vidéo ;
- sinon l'envoi attend le pivot (demandé à la création de l'envoi) et échoue clairement si le pivot échoue.

Le fichier de destination n'est jamais écrasé par accident : l'API refuse un nom déjà présent sans confirmation
explicite (`overwrite`) et propose un nom libre ; le service le revérifie juste avant d'écrire. L'écriture se fait
sous un nom caché puis par renommage : un fichier incomplet n'apparaît jamais sous le nom final côté playout.

File des envois en base (comme les scans de stockage) : un envoi « pending » est réclamé par mise à jour
conditionnelle (un seul service le traite, même avec plusieurs réplicas) ; un envoi interrompu (arrêt du service) est
repris d'après son signe de vie. La copie n'occupe aucune place FFmpeg (limite des 8 conteneurs inchangée)."""
import logging
import os
import re
import shutil
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from mam.models import Asset, Derivative, DerivativeKind, DerivativeStatus, SendJob, Storage
from mam.pivot import get_pivot_settings, request_pivot
from mam.pivot import profile as pivot_profile
from mam.storage import ObjectNotFound, StorageError
from mam.storages.files import is_mounted, mount_dir

log = logging.getLogger("mam.send")
ACTIVE = ("pending", "processing")
MAX_ATTEMPTS = 3
STALE_SECONDS = 120              # « processing » sans signe de vie depuis plus longtemps : service arrêté, repris
PROGRESS_SECONDS = 2.0
CHUNK = 1024 * 1024
NAME_RE = re.compile(r"[\w .,()+@&'-]+")
MAX_NAME = 200


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --- Source à envoyer --------------------------------------------------------------------------------

@dataclass(frozen=True)
class SourcePlan:
    state: str                   # ready | wait | failed
    source: str | None = None    # pivot | original
    key: str | None = None
    size: int | None = None
    extension: str | None = None
    label: str = ""
    pivot_requestable: bool = False


def _ext(filename: str) -> str | None:
    return filename.rsplit(".", 1)[1].lower() if "." in filename and not filename.endswith(".") else None


def plan_source(db: Session, asset: Asset) -> SourcePlan:
    prof = pivot_profile(get_pivot_settings(db)["profile"])
    if prof is None:
        return SourcePlan("ready", "original", asset.storage_key, asset.size_bytes, _ext(asset.filename),
                          "original tel quel (aucun format pivot configuré)")
    if (asset.media_metadata or {}).get("detected_kind") != "video":
        return SourcePlan("ready", "original", asset.storage_key, asset.size_bytes, _ext(asset.filename),
                          "original tel quel (le format pivot ne concerne que les vidéos)")
    d = db.scalar(select(Derivative).where(Derivative.asset_id == asset.id, Derivative.kind == DerivativeKind.PIVOT))
    current = d is not None and d.profile == prof.id
    if current and d.status is DerivativeStatus.READY:
        if d.uses_original:
            return SourcePlan("ready", "original", asset.storage_key, asset.size_bytes, prof.extension,
                              f"original, déjà conforme au format pivot {prof.label} : envoyé sans transcodage")
        return SourcePlan("ready", "pivot", d.storage_key, d.size_bytes, prof.extension, f"format pivot {prof.label}")
    if current and d.status is DerivativeStatus.FAILED:
        return SourcePlan("failed", "pivot", extension=prof.extension, pivot_requestable=True,
                          label=f"format pivot {prof.label} en échec : {(d.error or 'erreur inconnue')[:300]}")
    in_progress = current and d.status in (DerivativeStatus.PENDING, DerivativeStatus.PROCESSING)
    return SourcePlan("wait", "pivot", extension=prof.extension, pivot_requestable=not in_progress,
                      label=f"format pivot {prof.label} {'en cours de production' if in_progress else 'à produire'}")


def ensure_pivot(db: Session, queue, asset: Asset) -> None:
    """Demande le pivot s'il manque, est périmé (autre format) ou en échec. Un pivot en cours n'est pas relancé."""
    prof = pivot_profile(get_pivot_settings(db)["profile"])
    if prof is not None:
        request_pivot(db, queue, asset.id, prof)


# --- Noms et chemins ---------------------------------------------------------------------------------

def default_filename(title: str, extension: str | None) -> str:
    base = unicodedata.normalize("NFKC", title or "media").replace("—", "-").replace("–", "-")
    base = "".join(c if NAME_RE.fullmatch(c) else "_" for c in base).strip(" ._") or "media"
    base = re.sub(r"_+", "_", base)[: MAX_NAME - 8]
    return f"{base}.{extension}" if extension else base


def validate_filename(name: str) -> str:
    """Nom de fichier simple (aucun dossier) ; ValueError avec un message clair sinon."""
    name = unicodedata.normalize("NFC", (name or "").strip())
    if not name:
        raise ValueError("nom de fichier obligatoire")
    if len(name) > MAX_NAME:
        raise ValueError(f"nom de fichier de {MAX_NAME} caractères au plus")
    if name.startswith(".") or name in (".", ".."):
        raise ValueError("le nom ne peut pas commencer par un point (fichier caché)")
    if not NAME_RE.fullmatch(name):
        raise ValueError("caractères autorisés : lettres, chiffres, espaces et _ . , - ( ) + @ & '")
    return name


def destination(mount_root: str, storage_id, subdir: str | None, filename: str, require_mount: bool = True) -> str:
    """Chemin absolu de destination, vérifié : stockage monté, aucun échappement hors du montage."""
    if not is_mounted(mount_root, storage_id, require_mount):
        raise FileNotFoundError("stockage non monté")
    base = os.path.realpath(mount_dir(mount_root, storage_id))
    path = os.path.realpath(os.path.join(base, subdir or "", filename))
    if os.path.commonpath([base, path]) != base or path == base:
        raise ValueError("chemin de destination hors du stockage")
    return path


def suggest_name(directory: str, filename: str) -> str:
    """Premier nom libre : « nom (2).ext », « nom (3).ext »…"""
    stem, dot, ext = filename.rpartition(".")
    if not dot or not stem:
        stem, ext = filename, ""
    for n in range(2, 1000):
        candidate = f"{stem} ({n}){'.' + ext if ext else ''}"
        if not os.path.exists(os.path.join(directory, candidate)):
            return candidate
    return f"{stem} ({uuid.uuid4().hex[:6]}){'.' + ext if ext else ''}"


# --- Service d'envoi (fil du transcoder) --------------------------------------------------------------

class _Counting:
    def __init__(self, fh, on_progress):
        self.fh, self.on_progress, self.done = fh, on_progress, 0

    def write(self, data) -> int:
        n = self.fh.write(data)
        self.done += len(data)
        self.on_progress(self.done)
        return n


class Retry(Exception):
    """Erreur passagère : nouvel essai automatique (MAX_ATTEMPTS au plus)."""


class Fail(Exception):
    """Erreur définitive : l'envoi passe en échec (relance possible par l'utilisateur)."""


class Sender:
    def __init__(self, session_factory, storage, queue, mount_root: str, require_mount: bool = True,
                 free_bytes=None, clock=time.monotonic):
        self.session = session_factory
        self.storage = storage
        self.queue = queue
        self.mount_root = mount_root
        self.require_mount = require_mount
        self.free_bytes = free_bytes or (lambda path: shutil.disk_usage(path).free)
        self.clock = clock

    # Boucle -----------------------------------------------------------------------------------------
    def run_forever(self, stop: threading.Event, idle: float = 3.0) -> None:
        log.info("service d'envoi « Send to » démarré", extra={"event": "send_service_started"})
        while not stop.is_set():
            try:
                self.recover_stale()
                worked = self.run_once()
            except Exception:
                log.exception("envois « Send to » : boucle interrompue (PostgreSQL injoignable ?), nouvel essai",
                              extra={"event": "send_loop_failed", "action": "si le message se répète : vérifier PostgreSQL"})
                worked = False
            if not worked:
                stop.wait(idle)

    def recover_stale(self) -> int:
        limit = utcnow() - timedelta(seconds=STALE_SECONDS)
        with self.session() as db:
            n = db.execute(update(SendJob).where(SendJob.status == "processing", SendJob.heartbeat_at < limit)
                           .values(status="pending", detail="repris après l'arrêt du service d'envoi")).rowcount
            db.commit()
        return n

    def run_once(self) -> bool:
        """Traite au plus un envoi prêt ; met à jour l'étape des envois en attente. True si un envoi a été traité."""
        with self.session() as db:
            jobs = list(db.scalars(select(SendJob).where(SendJob.status == "pending").order_by(SendJob.created_at).limit(50)))
            for job in jobs:
                asset = db.get(Asset, job.asset_id)
                if asset is None:
                    continue
                plan = plan_source(db, asset)
                if plan.state == "wait":
                    self._detail(db, job, f"en attente : {plan.label}")
                    continue
                if plan.state == "failed":
                    self._finish(db, job, "failed", f"{plan.label} ; relancez le format pivot depuis la fiche, puis l'envoi")
                    continue
                storage = db.get(Storage, job.storage_id)
                if storage is not None and storage.is_playout and storage.enabled and not storage.read_only and (
                        storage.state != "mounted" or not is_mounted(self.mount_root, storage.id, self.require_mount)):
                    self._detail(db, job, f"en attente : stockage « {storage.name} » non monté")
                    continue
                claimed = db.execute(update(SendJob).where(SendJob.id == job.id, SendJob.status == "pending").values(
                    status="processing", attempts=SendJob.attempts + 1, started_at=utcnow(), heartbeat_at=utcnow(),
                    detail="copie en cours", error=None, bytes_done=0, source=plan.source, source_label=plan.label,
                    bytes_total=plan.size).execution_options(synchronize_session=False)).rowcount
                db.commit()
                if claimed:
                    self.process(job.id, plan)
                    return True
        return False

    @staticmethod
    def _detail(db: Session, job: SendJob, detail: str) -> None:
        if job.detail != detail:
            job.detail = detail
            db.commit()

    @staticmethod
    def _finish(db: Session, job: SendJob, status: str, message: str | None) -> None:
        job.status, job.finished_at = status, utcnow()
        if status == "failed":
            job.error, job.detail = (message or "")[:2000], "échec"
        else:
            job.error, job.detail = None, message
        db.commit()

    # Envoi ------------------------------------------------------------------------------------------
    def process(self, job_id: uuid.UUID, plan: SourcePlan) -> None:
        with self.session() as db:
            job = db.get(SendJob, job_id)
            if job is None:
                return
            ctx = {"send_id": str(job.id), "asset_id": str(job.asset_id), "storage_id": str(job.storage_id)}
            try:
                self._copy(db, job, plan)
            except Retry as exc:
                job = db.get(SendJob, job_id)
                if job.attempts >= MAX_ATTEMPTS:
                    self._finish(db, job, "failed", f"{exc} (après {job.attempts} tentatives)")
                    log.error("envoi « Send to » en échec après plusieurs tentatives",
                              extra={"event": "send_failed", "error": str(exc)[:300],
                                     "action": "vérifier le stockage de playout, puis relancer l'envoi depuis la fiche", **ctx})
                else:
                    job.status, job.error = "pending", str(exc)[:2000]
                    job.detail = f"nouvel essai automatique ({job.attempts}/{MAX_ATTEMPTS})"
                    db.commit()
                    log.warning("envoi « Send to » interrompu : nouvel essai automatique",
                                extra={"event": "send_retry", "error": str(exc)[:300], **ctx})
                return
            except Fail as exc:
                self._finish(db, db.get(SendJob, job_id), "failed", str(exc))
                log.error("envoi « Send to » en échec", extra={"event": "send_failed", "error": str(exc)[:300],
                                                                "action": "consulter l'erreur sur la fiche du média, corriger puis relancer", **ctx})
                return
            job = db.get(SendJob, job_id)
            self._finish(db, job, "done", "terminé")
            log.info("média envoyé vers le stockage de playout", extra={"event": "send_done", "bytes": job.bytes_done, **ctx})

    def _copy(self, db: Session, job: SendJob, plan: SourcePlan) -> str:
        storage = db.get(Storage, job.storage_id)
        if storage is None:
            raise Fail("stockage de destination supprimé")
        if not storage.is_playout:
            raise Fail(f"« {storage.name} » n'est plus un stockage de playout (étiquette ply retirée)")
        if storage.read_only or not storage.enabled:
            raise Fail(f"« {storage.name} » est désactivé ou en lecture seule : écriture impossible")
        try:
            dest = destination(self.mount_root, storage.id, job.storage_subdir, job.filename, self.require_mount)
        except FileNotFoundError:
            raise Retry(f"stockage « {storage.name} » non monté") from None
        except ValueError as exc:
            raise Fail(str(exc)) from None
        directory = os.path.dirname(dest)
        if os.path.lexists(dest) and not job.overwrite:
            raise Fail(f"« {job.filename} » existe déjà sur la destination : relancez avec un autre nom ou en confirmant "
                       "le remplacement (le fichier existant n'a pas été modifié)")
        try:
            os.makedirs(directory, exist_ok=True)
            if plan.size and self.free_bytes(directory) < plan.size:
                raise Fail(f"espace insuffisant sur « {storage.name} » : {plan.size / 1024 ** 3:.2f} Go nécessaires, "
                           f"{self.free_bytes(directory) / 1024 ** 3:.2f} Go libres")
        except OSError as exc:
            raise Retry(f"écriture impossible sur « {storage.name} » : {exc.strerror or exc}") from None
        tmp = os.path.join(directory, f".{job.filename}.{str(job.id)[:8]}.partial")
        last = [self.clock()]

        def progress(done: int) -> None:
            if self.clock() - last[0] >= PROGRESS_SECONDS:
                last[0] = self.clock()
                with self.session() as s2:
                    s2.execute(update(SendJob).where(SendJob.id == job.id).values(bytes_done=done, heartbeat_at=utcnow()))
                    s2.commit()
        try:
            with open(tmp, "wb") as out:
                counter = _Counting(out, progress)
                self.storage.download(plan.key, counter)
                out.flush()
                os.fsync(out.fileno())
            written = os.path.getsize(tmp)
            if plan.size and written != plan.size:
                raise Retry(f"copie incomplète : {written} octets écrits sur {plan.size}")
            if os.path.lexists(dest) and not job.overwrite:      # apparu pendant la copie : jamais écrasé
                raise Fail(f"« {job.filename} » est apparu sur la destination pendant l'envoi : fichier existant conservé, "
                           "relancez avec un autre nom")
            os.replace(tmp, dest)
        except ObjectNotFound:
            raise Fail("fichier source introuvable dans Theia (supprimé ou régénéré) : relancez l'envoi") from None
        except StorageError as exc:
            raise Retry(f"lecture de la source impossible : {exc}") from None
        except OSError as exc:
            raise Retry(f"écriture impossible sur « {storage.name} » : {exc.strerror or exc}") from None
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        job.bytes_done, job.bytes_total = written, plan.size or written
        db.commit()
        return dest
