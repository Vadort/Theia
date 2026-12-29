"""« Send to » : livraison d'un média vers un stockage de playout (étiquette `ply`) monté en SMB ou NFS, au profil
PAD CST-RT-040 / EBU R 103 / EBU R 128 (mam.pad), avec contrôle de conformité complet avant publication.

Déroulement d'un envoi (fils dédiés du service transcoder) :
1. vérifications : stockage `ply` actif, en écriture et monté ; nom libre (ou remplacement confirmé) ; dossier
   temporaire caché `.theia-send-<id>` créé sur le stockage et écriture vérifiée (connectivité SMB/NFS, droits) ;
   espace libre suffisant ;
2. l'original est copié dans ce dossier temporaire (rien n'est écrit sur le stockage de Theia, aucun pivot
   intermédiaire) ;
3. analyse de la source : structure (ffprobe), sonie EBU R 128 du mixage principal. Source déjà au profil (MXF
   AS-10, vidéo et audio conformes, sonie dans la tolérance) → contrôle complet de la source elle-même ; s'il
   réussit, elle est publiée telle quelle (**aucun transcodage**) ;
4. sinon, transcodage **directement dans le dossier temporaire du stockage `ply`** par un conteneur FFmpeg dédié
   (vidéo recopiée si elle est déjà conforme, sinon encodée en XDCAM HD422 1080i25 ; 8 pistes PCM, gain linéaire si
   la sonie doit être corrigée et que les crêtes le permettent), puis encapsulation AS-10 par bmx ;
5. contrôle complet du fichier final (structure et métadonnées AS-10, intégrité, timecodes, vidéo, audio, durée,
   niveaux EBU R 103, sonie) : rapport enregistré dans l'envoi ;
6. conforme seulement : renommage atomique vers le nom final (même dossier, même système de fichiers). Le dossier
   temporaire est toujours supprimé ; un fichier partiel ou non conforme n'apparaît jamais sous le nom final.

Subclip (envoi avec `clip_in`/`clip_out`) : après l'étape 2, le segment est extrait de la source copiée par un
conteneur FFmpeg dédié (une place FFmpeg), à l'image près et sans perte (vidéo FFV1 intra, audio PCM 24 bits), puis
les étapes 3 à 6 s'appliquent à ce segment comme à un média entier. Le subclip reste virtuel dans Theia : seul
l'envoi produit un fichier physique, sur le stockage de playout.

File en base (comme les scans de stockage) : un envoi « pending » est réclamé par mise à jour conditionnelle ; un envoi
interrompu (arrêt du service) est repris depuis le début d'après son signe de vie. Chaque conteneur FFmpeg/bmx prend une
place de la limite globale avant de démarrer ; la copie de la source n'en prend pas.
"""
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from mam.config import get_settings
from mam import outage, pad
from mam.models import Asset, SendJob, Storage
from mam.storage import ObjectNotFound, StorageError
from mam.storages.files import is_mounted, mount_dir

log = logging.getLogger("mam.send")
ACTIVE = ("pending", "processing")
MAX_ATTEMPTS = 3
MAX_OUTAGE_ATTEMPTS = 8          # interrompu par la panne d'un service (mam.outage)
_ACTIVE: set = set()                # envois en cours dans ce processus (rendus à l'arrêt : hand_over)
STALE_SECONDS = 120              # « processing » sans signe de vie depuis plus longtemps : service arrêté, repris
PROGRESS_SECONDS = 2.0
NAME_RE = re.compile(r"[\w .,()+@&'-]+")
MAX_NAME = 200
TMP_PREFIX = ".theia-send-"
SPACE_MARGIN = 512 * 1024 ** 2
CLIP_BYTES_PER_SECOND = 25 * 1024 ** 2   # segment intermédiaire FFV1 + PCM (estimation large, HD 4:2:2)


def clip_args(src_in: str, dst_in: str, tc_in: float, tc_out: float, threads: int = 2) -> list[str]:
    """Extraction d'un segment [tc_in, tc_out[ à l'image près et sans perte : recherche avant l'entrée (décodage depuis
    l'image clé précédente, images antérieures écartées), première vidéo en FFV1 intra, toutes les pistes audio en PCM
    24 bits, Matroska. Les points sont des débuts d'image arrondis à la milliseconde supérieure (interface) : la
    recherche commence 1 ms plus tôt pour garder l'image d'entrée (29,97 i/s). Arguments séparés, jamais de shell."""
    return ["-ss", f"{max(0.0, tc_in - 0.001):.3f}", "-i", src_in, "-t", f"{tc_out - tc_in:.3f}", "-map", "0:v:0", "-map", "0:a?",
            "-c:v", "ffv1", "-level", "3", "-g", "1", "-slicecrc", "1", "-c:a", "pcm_s24le", "-threads", str(threads),
            "-f", "matroska", dst_in]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def available_pivot(db: Session, asset: Asset) -> dict | None:
    """Format pivot déjà produit par Theia pour ce média (prêt), ou None. Un pivot « conforme » qui réutilise l'original
    renvoie l'original. Le profil courant est préféré ; à défaut, le dernier pivot prêt (format indiqué)."""
    from mam.models import Derivative, DerivativeKind, DerivativeStatus
    from mam.pivot import get_pivot_settings, profile as pivot_profile
    d = db.scalar(select(Derivative).where(Derivative.asset_id == asset.id, Derivative.kind == DerivativeKind.PIVOT,
                                           Derivative.status == DerivativeStatus.READY))
    if d is None:
        return None
    prof = pivot_profile(d.profile) if d.profile else None
    label = prof.label if prof else (d.format or "pivot").upper()
    current = get_pivot_settings(db)["profile"] == d.profile
    if d.uses_original:
        return {"key": asset.storage_key, "size": asset.size_bytes, "extension": d.format or "mxf",
                "label": f"{label} (original conforme)", "current": current}
    return {"key": d.storage_key, "size": d.size_bytes, "extension": d.format or "mxf", "label": label, "current": current}


def pivot_plan(db: Session, asset: Asset, clip: bool = False) -> dict:
    """« Envoyer quand même » : ce que livrera l'envoi « format pivot ».
    - copy : pivot du format courant (Paramètres) déjà prêt, copié tel quel ;
    - produce : pivot à produire pendant l'envoi (original conforme : livré tel quel, sinon transcodage) ;
    - original : aucun format pivot configuré, ou média qui n'est pas une vidéo : original tel quel.
    Subclip (`clip`) : le pivot entier ne convient pas, le segment est toujours produit pendant l'envoi."""
    from mam.pivot import get_pivot_settings, profile as pivot_profile
    prof = pivot_profile(get_pivot_settings(db)["profile"])
    ext = asset.filename.rsplit(".", 1)[1].lower() if "." in asset.filename else "bin"
    if prof is None or (asset.media_metadata or {}).get("detected_kind") != "video":
        why = "aucun format pivot configuré" if prof is None else "le format pivot ne concerne que les vidéos"
        return {"mode": "original", "key": asset.storage_key, "size": asset.size_bytes, "extension": ext,
                "label": f"original tel quel ({why})", "profile": None}
    ready = None if clip else available_pivot(db, asset)
    if ready and ready["current"]:
        return {"mode": "copy", **ready, "label": f"format pivot {ready['label']} (déjà produit)", "profile": prof.id}
    return {"mode": "produce", "key": asset.storage_key, "size": asset.size_bytes, "extension": prof.extension,
            "label": f"format pivot {prof.label} (produit pendant l'envoi)", "profile": prof.id}


def file_plan(f: dict) -> dict:
    """Fichier produit par un workflow, envoyé sans PAD : tel quel, il est déjà au format voulu."""
    return {"mode": "original", "key": f["key"], "size": f.get("size") or 0, "extension": f.get("ext") or "bin",
            "label": "fichier produit par le workflow, tel quel", "profile": None}


def describe_delivery() -> dict:
    """Ce que produit un envoi (affiché avant l'envoi ; la conformité réelle est vérifiée pendant l'envoi)."""
    return {"profile": pad.PROFILE_ID, "label": pad.PROFILE_LABEL, "extension": "mxf",
            "text": "Copie sans transcodage si le média est déjà conforme ; sinon transcodage direct vers le stockage de "
                    "playout. Contrôle complet (structure AS-10, vidéo, 8 pistes audio, timecode 10:00:00:00, niveaux "
                    "EBU R 103, sonie EBU R 128) avant publication du fichier."}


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


# --- Exécution des outils (FFmpeg, raw2bmx, mxf2raw) ---------------------------------------------------

class ToolError(Exception):
    """Un outil a échoué (code de sortie non nul ou délai dépassé)."""


def _tool_message(tool: str, code, stderr: str, work_dir: str) -> str:
    """Message d'erreur lisible : fin de la sortie d'erreur, ou erreurs du journal bmx s'il existe."""
    text = " ".join((stderr or "").split())[-400:]
    if tool != "ffmpeg":
        for name in ("bmx.log", "mxf2raw.log"):
            p = os.path.join(work_dir, name)
            if os.path.exists(p):
                errs = [ln for ln in open(p, errors="replace").read().splitlines() if "ERROR" in ln or "Warning" in ln]
                if errs:
                    text = " ".join(errs[-3:])[-400:]
    return f"{tool} : {text or f'code {code}'}"


class LocalTools:
    """Outils exécutés dans ce processus (FFMPEG_RUNNER=local, tests, démonstration). Chemins réels."""

    def __init__(self, bmx_dir: str = ""):
        self.bmx_dir = bmx_dir

    def prefix(self, work_dir: str) -> str:
        return work_dir

    def run(self, tool: str, args: list[str], work_dir: str, timeout: int, on_progress=None, duration=None,
            idle_timeout=None, gpu: str | None = None) -> None:
        if tool == "ffmpeg":
            from mam.transcoder.ffmpeg import FFmpegError, FFmpegTimeout, run_ffmpeg
            try:
                run_ffmpeg(args, timeout, on_progress=on_progress, duration=duration, idle_timeout=idle_timeout)
            except (FFmpegError, FFmpegTimeout) as exc:
                raise ToolError(f"ffmpeg : {exc}") from exc
            return
        exe = os.path.join(self.bmx_dir, tool) if self.bmx_dir else tool
        env = None
        lib = os.path.join(os.path.dirname(self.bmx_dir.rstrip("/")), "lib") if self.bmx_dir else ""
        if lib and os.path.isdir(lib):          # bmx compilé hors de l'image (développement) : bibliothèques à côté
            env = {**os.environ, "LD_LIBRARY_PATH": f"{lib}:{os.environ.get('LD_LIBRARY_PATH', '')}".rstrip(":")}
        try:
            proc = subprocess.run([exe, *args], capture_output=True, timeout=timeout, check=False, env=env)
        except subprocess.TimeoutExpired as exc:
            raise ToolError(f"{tool} a dépassé {timeout} s") from exc
        except FileNotFoundError as exc:
            raise ToolError(f"{tool} introuvable (outils MXF bmx non installés)") from exc
        if proc.returncode != 0:
            raise ToolError(_tool_message(tool, proc.returncode, proc.stderr.decode(errors="replace"), work_dir))


class LauncherTools:
    """Conteneurs dédiés via ffmpeg-launcher : le dossier temporaire de l'envoi est monté sur /output."""

    def __init__(self, runner, mount_root: str):
        self.runner = runner
        self.mount_root = os.path.realpath(mount_root)

    def prefix(self, work_dir: str) -> str:
        return "/output"

    def run(self, tool: str, args: list[str], work_dir: str, timeout: int, on_progress=None, duration=None,
            idle_timeout=None, gpu: str | None = None) -> None:
        from mam.transcoder.ffmpeg import FFmpegError, FFmpegTimeout
        rel = os.path.relpath(os.path.realpath(work_dir), self.mount_root)
        storage_id, _, path = rel.partition("/")
        from mam.transcoder.remote import LauncherError
        try:
            self.runner.run_tool(tool, args, timeout, output_dir={"storage_id": storage_id, "path": path},
                                 on_progress=on_progress, duration=duration, idle_timeout=idle_timeout, gpu=gpu)
        except (FFmpegError, FFmpegTimeout) as exc:
            raise ToolError(_tool_message(tool, None, str(exc), work_dir)) from exc
        except LauncherError as exc:                 # lanceur injoignable ou saturé : passager
            raise Retry(f"lanceur de conteneurs : {exc}") from exc


# --- Service d'envoi -----------------------------------------------------------------------------------

class Retry(Exception):
    """Erreur passagère : nouvel essai automatique (MAX_ATTEMPTS au plus)."""


class Fail(Exception):
    """Erreur définitive : l'envoi passe en échec (relance possible par l'utilisateur)."""


class _Writer:
    def __init__(self, fh, on_progress):
        self.fh, self.on_progress, self.done = fh, on_progress, 0

    def write(self, data) -> int:
        n = self.fh.write(data)
        self.done += len(data)
        self.on_progress(self.done)
        return n


def _probe(path: str, timeout: int = 120) -> dict:
    from mam.indexer.probe import run_ffprobe
    return run_ffprobe(path, timeout)


def _read(work: str, name: str) -> str:
    try:
        with open(os.path.join(work, name), errors="replace") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


def hand_over(session_factory) -> int:
    """Arrêt du service : ses envois en cours sont rendus et recommencés aussitôt par le nouveau, au lieu d'attendre
    STALE_SECONDS. À appeler juste avant la fin du processus."""
    n = 0
    with session_factory() as db:
        for job_id in list(_ACTIVE):
            n += db.execute(update(SendJob).where(SendJob.id == job_id, SendJob.status == "processing")
                            .values(status="pending", detail="repris après le redémarrage du service (envoi recommencé)")
                            .execution_options(synchronize_session=False)).rowcount
        db.commit()
    return n


class Sender:
    def __init__(self, session_factory, storage, queue, mount_root: str, require_mount: bool = True,
                 free_bytes=None, clock=time.monotonic, tools=None, slots=None, probe=None, qc_fps: float = 1.0,
                 timeout: int = 86400, idle_timeout: int = 300, pivot_threads: int = 2, pivot_max_bytes: int = 20 * 1024 ** 3,
                 opencl=None, qc_threads: int | None = None):
        self.session = session_factory
        self.storage = storage
        self.queue = queue
        self.mount_root = mount_root
        self.require_mount = require_mount
        self.free_bytes = free_bytes or (lambda path: shutil.disk_usage(path).free)
        self.clock = clock
        self.tools = tools or LocalTools(os.environ.get("BMX_BIN_DIR", ""))
        self.slots = slots
        self.probe = probe or _probe
        self.qc_fps = qc_fps
        self.timeout = timeout
        self.idle_timeout = idle_timeout
        self.pivot_threads = pivot_threads
        self.pivot_max_bytes = pivot_max_bytes
        # Analyse EBU R 103 : GPU OpenCL si réellement utilisable (NvencDetector de mam.transcoder.opencl), sinon CPU ;
        # fils de décodage et de filtrage du contrôle (CPU attribués à un conteneur FFmpeg).
        self.opencl = opencl
        self.qc_threads = qc_threads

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
                           .values(status="pending", detail="repris après l'arrêt du service d'envoi (fichier temporaire "
                                                            "abandonné, envoi recommencé)")).rowcount
            db.commit()
        return n

    def run_once(self) -> bool:
        """Traite au plus un envoi ; met à jour l'étape des envois en attente. True si un envoi a été traité."""
        with self.session() as db:
            jobs = list(db.scalars(select(SendJob).where(SendJob.status == "pending", or_(SendJob.retry_at.is_(None), SendJob.retry_at <= utcnow())).order_by(SendJob.priority.desc(), SendJob.created_at).limit(50)))
            for job in jobs:
                if db.get(Asset, job.asset_id) is None:
                    continue
                storage = db.get(Storage, job.storage_id)
                if storage is not None and storage.is_playout and storage.enabled and not storage.read_only and (
                        storage.state != "mounted" or not is_mounted(self.mount_root, storage.id, self.require_mount)):
                    self._detail(db, job, f"en attente : stockage « {storage.name} » non monté ou injoignable")
                    continue
                if job.retry_at is not None and not outage.services_up(getattr(self.slots, "r", None), self.storage):
                    job.retry_at = utcnow() + outage.RECHECK     # toujours en panne : attendre sans user un essai
                    db.commit()
                    continue
                claimed = db.execute(update(SendJob).where(SendJob.id == job.id, SendJob.status == "pending").values(
                    retry_at=None,
                    status="processing", attempts=SendJob.attempts + 1, started_at=utcnow(), heartbeat_at=utcnow(),
                    node=get_settings().mam_node or "local",
                    detail="préparation", error=None, bytes_done=0, progress=0, qc=None, mode=None, source="original",
                    source_label=pad.PROFILE_LABEL).execution_options(synchronize_session=False)).rowcount
                db.commit()
                if claimed:
                    _ACTIVE.add(job.id)
                    try:
                        self.process(job.id)
                    finally:
                        _ACTIVE.discard(job.id)
                    return True
        return False

    @staticmethod
    def _detail(db: Session, job: SendJob, detail: str) -> None:
        if job.detail != detail:
            job.detail = detail
            db.commit()

    def _step(self, job_id: uuid.UUID, detail: str | None = None, progress: float | None = None, **values) -> None:
        """Étape et avancement visibles dans l'interface, avec signe de vie (session séparée)."""
        if detail is not None:
            values["detail"] = detail
            log.info("envoi « Send to » : %s", detail, extra={"event": "send_step", "send_id": str(job_id),
                                                              "progress": None if progress is None else int(progress)})
        if progress is not None:
            values["progress"] = max(0, min(100, int(progress)))
        values["heartbeat_at"] = utcnow()
        with self.session() as s:
            s.execute(update(SendJob).where(SendJob.id == job_id).values(**values))
            s.commit()

    @contextmanager
    def _slot(self, job_id: uuid.UUID, label: str):
        """Une place de la limite globale des conteneurs FFmpeg pendant le job."""
        if self.slots is None:
            yield
            return
        token = self.slots.try_acquire()
        waited = False
        while token is None:
            if not waited:
                self._step(job_id, f"en attente d'une place FFmpeg : {label}")
                waited = True
            time.sleep(0.5)
            self._step(job_id)
            token = self.slots.try_acquire()
        with self.slots.hold(token):
            yield

    def _run(self, job_id, tool, args, work, label, lo=None, hi=None, duration=None, gpu: str | None = None) -> None:
        on_progress = None
        if lo is not None and hi is not None and duration:
            last = [0.0]

            def on_progress(frac: float) -> None:
                if self.clock() - last[0] >= PROGRESS_SECONDS:
                    last[0] = self.clock()
                    self._step(job_id, progress=lo + (hi - lo) * frac)
        with self._slot(job_id, label):
            self._step(job_id, label, lo)
            kwargs = {"gpu": gpu} if gpu else {}             # outils de test sans ce paramètre : inchangés
            self.tools.run(tool, args, work, self.timeout, on_progress=on_progress, duration=duration,
                           idle_timeout=self.idle_timeout if tool == "ffmpeg" and duration else None, **kwargs)

    # Traitement d'un envoi ---------------------------------------------------------------------------
    def process(self, job_id: uuid.UUID) -> None:
        with self.session() as db:
            job = db.get(SendJob, job_id)
            if job is None:
                return
            ctx = {"send_id": str(job.id), "asset_id": str(job.asset_id), "storage_id": str(job.storage_id)}
        try:
            try:
                published = self._deliver(job_id)
            except (Retry, Fail):
                raise
            except Exception as exc:
                if outage.is_outage(exc):                # Redis, MinIO ou base arrêté pendant l'envoi : passager
                    raise Retry(f"service injoignable : {exc}") from exc
                raise
        except Retry as exc:
            down = outage.is_outage(exc)
            limit = MAX_OUTAGE_ATTEMPTS if down else MAX_ATTEMPTS
            with self.session() as db:
                job = db.get(SendJob, job_id)
                if job.attempts >= limit:
                    self._finish(db, job, "failed", f"{exc} (après {job.attempts} tentatives)")
                    log.error("envoi « Send to » en échec après plusieurs tentatives", extra={"event": "send_failed",
                              "error": str(exc)[:300], "action": "vérifier le stockage de playout, puis relancer l'envoi", **ctx})
                else:
                    job.status, job.error, job.progress = "pending", str(exc)[:2000], 0
                    job.retry_at = utcnow() + outage.delay(job.attempts)
                    job.detail = outage.WAITING if down else f"nouvel essai automatique ({job.attempts}/{MAX_ATTEMPTS})"
                    db.commit()
                    log.warning("envoi « Send to » interrompu : nouvel essai automatique",
                                extra={"event": "send_retry", "error": str(exc)[:300], **ctx})
            return
        except Fail as exc:
            with self.session() as db:
                self._finish(db, db.get(SendJob, job_id), "failed", str(exc))
            log.error("envoi « Send to » en échec", extra={"event": "send_failed", "error": str(exc)[:300],
                                                            "action": "consulter le rapport sur la fiche du média, corriger puis relancer", **ctx})
            return
        except Exception as exc:            # jamais de fil mort ni d'envoi bloqué « en cours »
            with self.session() as db:
                self._finish(db, db.get(SendJob, job_id), "failed", f"erreur interne : {type(exc).__name__}: {str(exc)[:300]}")
            log.exception("envoi « Send to » : erreur inattendue", extra={"event": "send_failed", **ctx})
            return
        size = published["bytes"]
        with self.session() as db:
            job = db.get(SendJob, job_id)
            job.progress, job.bytes_done = 100, size
            what = "" if job.kind != "pivot" else "fichier du workflow livré, " if job.source_file else "format pivot livré, "
            self._finish(db, job, "done", f"terminé : {what}fichier présent sur « {published['storage']} » › {published['path']} "
                                          f"({size / 1024 ** 2:.1f} Mo, vérifié)")
        log.info("média livré au playout : fichier conforme présent à destination", extra={
            "event": "send_done", "mode": job.mode, "path": published["path"], "size_bytes": size, **ctx})

    @staticmethod
    def _finish(db: Session, job: SendJob, status: str, message: str | None) -> None:
        job.status, job.finished_at = status, utcnow()
        if status == "failed":
            job.error, job.detail = (message or "")[:2000], "échec"
        else:
            job.error, job.detail = None, message
        db.commit()

    def _deliver(self, job_id: uuid.UUID) -> dict:
        with self.session() as db:
            job = db.get(SendJob, job_id)
            asset = db.get(Asset, job.asset_id)
            storage = db.get(Storage, job.storage_id)
            if asset is None:
                raise Fail("média supprimé")
            if storage is None:
                raise Fail("stockage de destination supprimé")
            if not storage.is_playout:
                raise Fail(f"« {storage.name} » n'est plus un stockage de playout (étiquette ply retirée)")
            if storage.read_only or not storage.enabled:
                raise Fail(f"« {storage.name} » est désactivé ou en lecture seule : écriture impossible")
            name, overwrite, subdir, filename = storage.name, job.overwrite, job.storage_subdir, job.filename
            key, size, src_name, duration = asset.storage_key, asset.size_bytes, asset.filename, asset.duration_seconds or 0
            storage_id, kind = storage.id, job.kind or "pad"
            clip = (job.clip_in, job.clip_out) if job.clip_in is not None and job.clip_out is not None else None
            made = job.source_file                                 # déjà le segment seul si le workflow porte sur un subclip
            if made:
                key, size, src_name, clip = made["key"], made.get("size") or 0, made.get("name") or asset.filename, None
                duration = made.get("duration") or duration
            pivot = (file_plan(made) if made else pivot_plan(db, asset, clip=clip is not None)) if kind == "pivot" else None
            if pivot is not None and pivot["mode"] == "copy":
                key, size = pivot["key"], pivot["size"]
            if clip and pivot is not None and pivot["mode"] == "original":
                raise Fail("subclip : aucun format pivot configuré (ou média non vidéo), le segment ne peut être livré "
                           "qu'au profil PAD (jamais l'original entier)")
        try:
            dest = destination(self.mount_root, storage_id, subdir, filename, self.require_mount)
        except FileNotFoundError:
            raise Retry(f"stockage « {name} » non monté") from None
        except ValueError as exc:
            raise Fail(str(exc)) from None
        directory = os.path.dirname(dest)
        if os.path.lexists(dest) and not overwrite:
            raise Fail(f"« {filename} » existe déjà sur la destination : relancez avec un autre nom ou en confirmant "
                       "le remplacement (le fichier existant n'a pas été modifié)")
        work = os.path.join(directory, f"{TMP_PREFIX}{job_id}")
        try:
            # 1. Dossier temporaire sur le stockage ply, écriture vérifiée (connectivité, droits), espace libre.
            try:
                os.makedirs(directory, exist_ok=True)
                if os.path.isdir(work):
                    shutil.rmtree(work)                     # reste d'un essai interrompu : on recommence proprement
                os.makedirs(work)
                probe_file = os.path.join(work, ".write-test")
                with open(probe_file, "wb") as fh:
                    fh.write(b"theia")
                    fh.flush()
                    os.fsync(fh.fileno())
                os.remove(probe_file)
                free = self.free_bytes(work)
            except PermissionError:
                raise Fail(f"écriture refusée sur « {name} » (droits du partage pour l'utilisateur 10001)") from None
            except OSError as exc:
                raise Retry(f"stockage « {name} » injoignable ou en erreur : {exc.strerror or exc}") from None
            if kind != "pivot":
                need = size + 2 * pad.estimate_final_bytes(duration) + SPACE_MARGIN
            elif pivot["mode"] == "produce":
                from mam.pivot import profile as pivot_profile
                need = size + pivot_profile(pivot["profile"]).estimate_bytes(duration) + SPACE_MARGIN
            else:
                need = size + SPACE_MARGIN
            if clip:
                need += int((clip[1] - clip[0]) * CLIP_BYTES_PER_SECOND)
            if free < need:
                raise Fail(f"espace insuffisant sur « {name} » : environ {need / 1024 ** 3:.1f} Go nécessaires pendant "
                           f"l'envoi (source, flux intermédiaires et fichier final), {free / 1024 ** 3:.1f} Go libres")
            try:
                if made and not self._available(key):
                    raise Fail("le fichier produit par le workflow n'est plus dans Theia (job supprimé ou trop ancien) : relancez le workflow")
                if kind != "pivot":
                    candidate = self._produce(job_id, work, key, size, src_name, clip)
                elif pivot["mode"] == "produce":
                    candidate = self._produce_pivot(job_id, work, key, size, src_name, pivot, clip)
                else:
                    candidate = self._copy_pivot(job_id, work, key, size, pivot)
                # 6. Publication : nom revérifié (jamais d'écrasement non confirmé), renommage atomique.
                if os.path.lexists(dest) and not overwrite:
                    raise Fail(f"« {filename} » est apparu sur la destination pendant l'envoi : fichier existant "
                               "conservé, relancez avec un autre nom")
                self._step(job_id, "publication du fichier conforme", 98)
                expected = os.path.getsize(candidate)
                os.replace(candidate, dest)
                # « Terminé » seulement si le fichier est bien présent à destination, à la taille attendue (relu sur le
                # partage, pas déduit du renommage).
                self._step(job_id, "vérification du fichier à destination", 99)
                try:
                    got = os.stat(dest).st_size
                except FileNotFoundError:
                    raise Retry(f"fichier absent de la destination après publication : {subdir + '/' if subdir else ''}{filename}") from None
                if got != expected:
                    raise Fail(f"fichier publié incomplet sur « {name} » : {got} octets au lieu de {expected}")
                published = {"storage": name, "path": f"{subdir}/{filename}" if subdir else filename, "bytes": got,
                             "absolute": dest}
            except OSError as exc:
                raise Retry(f"écriture impossible sur « {name} » : {exc.strerror or exc}") from None
        finally:
            shutil.rmtree(work, ignore_errors=True)        # jamais de fichier temporaire laissé sur le stockage
        return published

    def _available(self, key: str) -> bool:
        try:
            self.storage.size(key)
        except ObjectNotFound:
            return False
        except StorageError as exc:
            raise Retry(f"lecture du fichier produit impossible : {exc}") from None
        return True

    def _copy_pivot(self, job_id: uuid.UUID, work: str, key: str, size: int, pivot: dict) -> str:
        """« Envoyer quand même » : copie du format pivot déjà produit, ou de l'original quand aucun pivot ne s'applique."""
        target = os.path.join(work, f"pivot.{pivot['extension']}")
        self._step(job_id, f"copie vers le stockage : {pivot['label']}", 1, bytes_total=size,
                   mode="pivot", source="pivot", source_label=pivot["label"])
        last = [self.clock()]

        def progress(done: int) -> None:
            if self.clock() - last[0] >= PROGRESS_SECONDS:
                last[0] = self.clock()
                self._step(job_id, progress=1 + 95 * done / max(size, 1), bytes_done=done)
        try:
            with open(target, "wb") as fh:
                self.storage.download(key, _Writer(fh, progress))
                fh.flush()
                os.fsync(fh.fileno())
        except ObjectNotFound:
            raise Fail("fichier du format pivot introuvable dans Theia (supprimé ou régénéré) : regénérez le pivot") from None
        except StorageError as exc:
            raise Retry(f"lecture du format pivot impossible : {exc}") from None
        if size and os.path.getsize(target) != size:
            raise Retry(f"copie incomplète : {os.path.getsize(target)} octets sur {size}")
        self._step(job_id, bytes_done=os.path.getsize(target))
        return target

    def _cut(self, job_id: uuid.UUID, work: str, src: str, clip: tuple[float, float] | None) -> str:
        """Subclip : extrait le segment de la source copiée (conteneur FFmpeg dédié), vérifie qu'il est lisible, supprime
        la source entière (place libérée). Sans subclip : la source telle quelle."""
        if clip is None:
            return src
        out = self.tools.prefix(work)
        target = os.path.join(work, "clip.mkv")
        from mam.clip_source import prepare
        tc_in, tc_out = prepare(src, clip, lambda args: self._run(job_id, "ffmpeg", args, work, "lecture du subclip", 14, 15), self.probe,
                                seen=lambda path: f"{out}/{os.path.basename(path)}")
        try:
            self._run(job_id, "ffmpeg", clip_args(f"{out}/{os.path.basename(src)}", f"{out}/clip.mkv", tc_in, tc_out,
                                                  self.pivot_threads),
                      work, f"extraction du subclip ({tc_in:.3f} s → {tc_out:.3f} s)", 15, 15, tc_out - tc_in)
        except ToolError as exc:
            raise Fail(f"extraction du subclip impossible : {exc}") from None
        if not os.path.exists(target) or os.path.getsize(target) == 0:
            raise Fail("extraction du subclip : aucun fichier produit (segment hors du média ?)")
        try:
            info = self.probe(target)
        except Exception as exc:
            raise Fail(f"segment extrait illisible : {exc}") from None
        got = pad.duration_of(info)
        if got and got < (tc_out - tc_in) - 0.5:
            raise Fail(f"segment extrait incomplet : {got:.2f} s au lieu de {tc_out - tc_in:.2f} s (média plus court ?)")
        os.remove(src)
        return target

    def _produce_pivot(self, job_id: uuid.UUID, work: str, key: str, size: int, src_name: str, pivot: dict,
                       clip: tuple[float, float] | None = None) -> str:
        """« Envoyer quand même » sans pivot prêt : le format pivot des Paramètres est produit dans le dossier temporaire
        du stockage (conteneur FFmpeg dédié, une place FFmpeg), puis livré. Original déjà conforme : livré tel quel."""
        from mam.pivot import profile as pivot_profile
        prof = pivot_profile(pivot["profile"])
        out = self.tools.prefix(work)
        ext = re.sub(r"[^a-z0-9]", "", src_name.rsplit(".", 1)[1].lower())[:8] if "." in src_name else ""
        src = os.path.join(work, f"source.{ext or 'bin'}")
        self._step(job_id, "copie de la source vers le stockage de playout", 1, bytes_total=size, mode="pivot",
                   source="pivot", source_label=pivot["label"])
        last = [self.clock()]

        def progress(done: int) -> None:
            if self.clock() - last[0] >= PROGRESS_SECONDS:
                last[0] = self.clock()
                self._step(job_id, progress=1 + 14 * done / max(size, 1), bytes_done=done)
        try:
            with open(src, "wb") as fh:
                self.storage.download(key, _Writer(fh, progress))
                fh.flush()
                os.fsync(fh.fileno())
        except ObjectNotFound:
            raise Fail("fichier original introuvable dans Theia") from None
        except StorageError as exc:
            raise Retry(f"lecture de l'original impossible : {exc}") from None
        if os.path.getsize(src) != size:
            raise Retry(f"copie incomplète : {os.path.getsize(src)} octets sur {size}")
        src = self._cut(job_id, work, src, clip)
        self._step(job_id, "analyse de la source", 15, bytes_done=size)
        try:
            info = self.probe(src)
        except Exception as exc:
            raise Fail(f"source illisible : {exc}") from None
        check = prof.conformance(info)
        if check.conform:                                  # original déjà au format pivot : aucun transcodage
            self._step(job_id, f"original déjà au format pivot {prof.label} : livré sans transcodage", 90)
            return src
        video = pad.video_stream(info) or {}
        duration = pad.duration_of(info)
        target = os.path.join(work, f"pivot.{prof.extension}")
        try:
            self._run(job_id, "ffmpeg", prof.args(f"{out}/{os.path.basename(src)}", f"{out}/pivot.{prof.extension}",
                                                  video.get("r_frame_rate"), self.pivot_threads, self.pivot_max_bytes,
                                                  interlaced=check.interlaced),
                      work, f"production du format pivot ({prof.label}) vers le stockage de playout", 15, 95, duration)
        except ToolError as exc:
            raise Fail(f"production du format pivot impossible : {exc}") from None
        if not os.path.exists(target) or os.path.getsize(target) == 0:
            raise Fail("production du format pivot : aucun fichier produit")
        if os.path.getsize(target) >= self.pivot_max_bytes:
            raise Fail(f"format pivot tronqué : limite PIVOT_MAX_BYTES ({self.pivot_max_bytes}) atteinte")
        try:
            self.probe(target)                             # fichier produit lisible (pas de fichier partiel livré)
        except Exception as exc:
            raise Fail(f"format pivot produit illisible : {exc}") from None
        os.remove(src)
        return target

    def _produce(self, job_id: uuid.UUID, work: str, key: str, size: int, src_name: str,
                 clip: tuple[float, float] | None = None) -> str:
        """Copie la source, analyse, transcode si nécessaire, contrôle le fichier final. Retourne le fichier conforme
        (dans le dossier temporaire) ; Fail avec le rapport enregistré s'il n'est pas conforme."""
        out = self.tools.prefix(work)
        ext = re.sub(r"[^a-z0-9]", "", src_name.rsplit(".", 1)[1].lower())[:8] if "." in src_name else ""
        src = os.path.join(work, f"source.{ext or 'bin'}")
        # 2. Copie de l'original dans le dossier temporaire du stockage ply.
        self._step(job_id, "copie de la source vers le stockage de playout", 1, bytes_total=size)
        last = [self.clock()]

        def progress(done: int) -> None:
            if self.clock() - last[0] >= PROGRESS_SECONDS:
                last[0] = self.clock()
                self._step(job_id, progress=1 + 14 * done / max(size, 1), bytes_done=done)
        try:
            with open(src, "wb") as fh:
                self.storage.download(key, _Writer(fh, progress))
                fh.flush()
                os.fsync(fh.fileno())
        except ObjectNotFound:
            raise Fail("fichier original introuvable dans Theia") from None
        except StorageError as exc:
            raise Retry(f"lecture de l'original impossible : {exc}") from None
        if os.path.getsize(src) != size:
            raise Retry(f"copie incomplète : {os.path.getsize(src)} octets sur {size}")
        src = self._cut(job_id, work, src, clip)            # subclip : la suite porte sur le segment extrait
        src_in = f"{out}/{os.path.basename(src)}"
        self._step(job_id, "analyse de la source", 15, bytes_done=size)
        try:
            info = self.probe(src)
        except Exception as exc:
            raise Fail(f"source illisible : {exc}") from None
        duration = pad.duration_of(info)
        v = pad.video_stream(info)
        if v is None:
            raise Fail("aucune piste vidéo : le profil PAD concerne les programmes vidéo")
        if not pad.audio_streams(info):
            raise Fail("aucune piste audio : le profil PAD exige un mixage principal sur les pistes 1-2")
        # 3. Sonie de la source (mixage principal) : gain linéaire nécessaire, ou refus (correction impossible).
        try:
            self._run(job_id, "ffmpeg", pad.loudness_args(src_in, out, info, "src_r128"), work,
                      "mesure du niveau sonore de la source (EBU R 128)", 15, 20, duration)
        except ToolError as exc:
            raise Fail(f"mesure du niveau sonore impossible : {exc}") from None
        loud_src = pad.parse_r128(_read(work, "src_r128.txt"))
        gain, refusal = pad.loudness_gain(loud_src, duration)
        if refusal:
            self._save_report(job_id, pad.report([pad._check("loudness_src", "Sonie de la source", "correctible par un gain linéaire",
                                                             refusal, False, "CST §2.2.2")], "refus", [], []))
            raise Fail(f"non conforme : {refusal}")
        video_issues = pad.video_conform(v)
        a = pad.audio_streams(info)
        structural = (info.get("format") or {}).get("format_name") == "mxf" and not video_issues and len(a) == pad.TRACKS and all(
            s.get("codec_name") == "pcm_s24le" and int(s.get("sample_rate") or 0) == pad.RATE and int(s.get("channels") or 0) == 1 for s in a)
        notes: list[str] = []
        corrections: list[str] = []
        if structural and gain == 0:
            # Source déjà au profil : contrôle complet de la source elle-même ; conforme → publiée sans transcodage.
            checks, analysis = self._qc(job_id, work, out, src, src_in, duration, 20, 90)
            levels = next((c for c in checks if c["key"] == "levels"), None)
            if all(c["ok"] for c in checks):
                self._save_report(job_id, pad.report(checks, "copie", ["source déjà conforme : copiée sans transcodage"], [],
                                                     analysis),
                                  mode="copy")
                return src
            if levels is not None and not levels["ok"]:
                self._save_report(job_id, pad.report(checks, "refus", ["niveaux vidéo hors tolérance : Theia ne corrige pas "
                                                                        "l'image (EBU R 103 déconseille les correcteurs automatiques)"], [],
                                                     analysis))
                raise Fail("non conforme : niveaux vidéo hors tolérance EBU R 103 (voir le rapport)")
            notes.append("source proche du profil : réencapsulée (" + ", ".join(c["label"] for c in checks if not c["ok"]) + ")")
        # 4. Transcodage direct dans le dossier temporaire du stockage ply, puis encapsulation AS-10.
        if gain:
            tp = loud_src.get("true_peak")
            corrections.append(f"sonie corrigée par un gain linéaire de {gain:+.1f} dB (source : {loud_src['integrated']:.1f} LUFS"
                               + (f", crêtes vraies {tp:.1f} → {tp + gain:.1f} dBTP)" if tp is not None else ")"))
        copy_video = not video_issues
        target = os.path.join(work, "pad.mxf")
        keep = {os.path.basename(src), "src_r128.txt"}
        tnotes: list[str] = []
        for attempt in (1, 2):
            args, tnotes = pad.transcode_args(src_in, out, info, gain, copy_video)
            try:
                self._run(job_id, "ffmpeg", args, work, "transcodage vers le stockage de playout"
                          + (" (vidéo recopiée)" if copy_video else " (XDCAM HD422 1080i25)"), 20, 70, duration)
                self._run(job_id, "raw2bmx", pad.wrap_args(out, f"{out}/pad.mxf"), work, "encapsulation MXF AS-10 (bmx)", 70, 74)
                break
            except ToolError as exc:
                if copy_video and attempt == 1:     # flux copié refusé par bmx (GOP ouvert, etc.) : réencodage
                    notes.append(f"vidéo source refusée par le contrôle AS-10 de bmx ({str(exc)[:160]}) : réencodée")
                    copy_video = False
                    for f in os.listdir(work):
                        if f not in keep:
                            os.remove(os.path.join(work, f))
                    continue
                raise Fail(f"transcodage impossible : {exc}") from None
        notes += tnotes
        for f in ["v.m2v", *[f"a{t}.wav" for t in range(1, pad.TRACKS + 1)], os.path.basename(src)]:   # place libérée
            try:
                os.remove(os.path.join(work, f))
            except FileNotFoundError:
                pass
        # 5. Contrôle complet du fichier final.
        checks, analysis = self._qc(job_id, work, out, target, f"{out}/pad.mxf", duration, 75, 97)
        conform = all(c["ok"] for c in checks)
        self._save_report(job_id, pad.report(checks, "transcodage" if conform else "refus", notes, corrections, analysis),
                          mode="transcode")
        if not conform:
            failed = ", ".join(c["label"] for c in checks if not c["ok"])
            raise Fail(f"non conforme après transcodage : {failed} (voir le rapport ; fichier non publié)")
        return target

    def _qc(self, job_id, work, out, path, path_in, duration, lo, hi) -> tuple[list[dict], dict]:
        """Structure, AS-10, intégrité, timecodes (mxf2raw), propriétés (ffprobe), niveaux et sonie (FFmpeg).
        Renvoie les contrôles et le moteur de l'analyse R 103 (pad.analysis_info)."""
        mxf_error = None
        try:
            self._run(job_id, "mxf2raw", pad.inspect_args(out, path_in), work, "contrôle de la structure MXF / AS-10", lo, lo + 2)
            mxf = pad.parse_mxf_info(_read(work, "qc_info.txt"))
            system_tc = pad.first_system_tc(_read(work, "qc_tc.txt"))
        except ToolError as exc:
            mxf_error = str(exc)
            mxf = {"op1a": False, "frame_wrapped": False, "shim": None, "material_tc": None, "file_source_tc": None,
                   "pictures": 0, "sounds": 0, "others": 0, "essence": None}
            system_tc = None
        try:
            probe = self.probe(path)
        except Exception as exc:
            raise Fail(f"fichier produit illisible : {exc}") from None
        with self.session() as db:
            settings = pad.get_qc_settings(db, self.qc_fps)
        sample = pad.sample_rate(settings, duration)
        engine, reason = self._engine(settings)
        fallback = None
        try:
            self._levels_and_loudness(job_id, work, out, path_in, probe, sample, engine, lo, hi, duration)
        except (ToolError, Retry) as exc:
            if engine != "opencl":
                if isinstance(exc, Retry):
                    raise
                raise Fail(f"contrôle de conformité impossible : {exc}") from None
            # Échec du GPU (démarrage, noyau, mémoire, GPU retiré) : mesures seulement, aucun fichier livré → analyse
            # refaite entièrement sur CPU ; OpenCL écarté jusqu'à la prochaine vérification.
            message = str(exc)[:300]
            log.warning("analyse EBU R 103 sur GPU (OpenCL) en échec : refaite sur CPU",
                        extra={"event": "opencl_fallback", "send_id": str(job_id), "error": message})
            if self.opencl is not None:
                self.opencl.invalidate(message)
            fallback = f"analyse GPU OpenCL en échec ({message[:200]}) : refaite entièrement sur CPU"
            engine = "cpu"
            for name in ("qc_gamut.txt", "qc_r128.txt"):
                try:
                    os.remove(os.path.join(work, name))
                except FileNotFoundError:
                    pass
            try:
                self._levels_and_loudness(job_id, work, out, path_in, probe, sample, engine, lo, hi, duration)
            except ToolError as exc2:
                raise Fail(f"contrôle de conformité impossible : {exc2}") from None
        gamut = pad.parse_gamut(_read(work, "qc_gamut.txt"), sample)
        loud = pad.parse_r128(_read(work, "qc_r128.txt"))
        checks = pad.evaluate(probe, mxf, system_tc, gamut, loud, duration)
        if mxf_error:
            checks.insert(0, pad._check("integrity", "Intégrité MXF", "fichier complet et lisible", mxf_error[:200], False, "mxf2raw"))
        return checks, pad.analysis_info(engine, reason, fallback)

    def _engine(self, settings: dict) -> tuple[str, str]:
        """Moteur de l'analyse R 103 de cet envoi, et la raison du choix (affichée dans le rapport)."""
        if settings["engine"] == "cpu":
            return "cpu", "CPU imposé dans les Paramètres (Contrôle PAD)"
        if self.opencl is None:
            return "cpu", "accélération GPU non configurée pour ce service"
        status = self.opencl.status()
        return ("opencl" if status.available else "cpu"), status.reason

    def _levels_and_loudness(self, job_id, work, out, path_in, probe, sample, engine, lo, hi, duration) -> None:
        args = pad.qc_args(path_in, out, probe, sample, engine, self.qc_threads)
        self._run(job_id, "ffmpeg", args, work,
                  f"contrôle des niveaux vidéo (EBU R 103, {pad.ENGINE_LABELS[engine]}) et du niveau sonore (EBU R 128)",
                  lo + 2, hi, duration, gpu="opencl" if engine == "opencl" else None)

    def _save_report(self, job_id: uuid.UUID, rep: dict, mode: str | None = None) -> None:
        values = {"qc": rep}
        if mode:
            values["mode"] = mode
        self._step(job_id, **values)
