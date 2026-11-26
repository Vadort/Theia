"""Worker FFmpeg : lit la file « derive » et produit vignette JPEG et proxy vidéo."""
import logging
import os
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from mam.config import get_settings
from mam.db import get_session
from mam.logs import configure_logging
from mam.indexer.probe import ProbeError, run_ffprobe
from mam.models import Asset, Derivative, DerivativeKind, DerivativeStatus
from mam.pivot import get_pivot_settings
from mam.pivot import profile as pivot_profile
from mam.queue import Task, TaskQueue, get_queue
from mam.runner import run_workers
from mam.storage import S3Storage, get_storage
from mam.transcoder.ffmpeg import FFmpegError, Profile, proxy_args, run_ffmpeg, thumbnail_args, web_playback_problem

log = logging.getLogger("mam.transcoder")
QUEUE = "derive"

# type de dérivé -> (format, extension, type MIME, types de média acceptés)
SPECS = {
    DerivativeKind.THUMBNAIL: ("jpeg", "jpg", "image/jpeg", ("video", "image")),
    DerivativeKind.PROXY: ("mp4", "mp4", "video/mp4", ("video",)),
}
# Le format pivot dépend du profil choisi dans les paramètres (mam.pivot) : voir Transcoder.process_pivot.


class PermanentError(Exception):
    """Erreur qui ne se résoudra pas en réessayant : le dérivé passe en échec sans nouvelle tentative."""


def derivative_key(asset_id: uuid.UUID, kind: DerivativeKind, extension: str | None = None) -> str:
    """Clé fixe par (asset, type) : relancer un traitement écrase le même objet."""
    return f"derivatives/{asset_id}/{kind.value}.{extension or SPECS[kind][1]}"


class Transcoder:
    def __init__(self, session_factory: Callable[[], Session], storage: S3Storage, queue: TaskQueue,
                 profile: Profile, timeout: int = 600,
                 ffmpeg: Callable[[list[str], int], None] = run_ffmpeg,
                 probe: Callable[[str, int], dict] = run_ffprobe,
                 workspace: Callable | None = None, pivot_timeout: int = 7200,
                 pivot_max_bytes: int = 20 * 1024 ** 3, pivot_min_free_bytes: int = 5 * 1024 ** 3,
                 work_root: str | None = None, free_bytes: Callable[[str], int] | None = None):
        self.session_factory = session_factory
        self.storage = storage
        self.queue = queue
        self.profile = profile
        self.timeout = timeout
        self.ffmpeg = ffmpeg
        self.probe = probe
        # Dossier de travail : temporaire local, ou dossier du job dans le volume partagé (conteneurs dédiés).
        self.workspace = workspace or (lambda: tempfile.TemporaryDirectory(prefix="mam-derive-"))
        self.pivot_timeout = pivot_timeout
        self.pivot_max_bytes = pivot_max_bytes
        self.pivot_min_free_bytes = pivot_min_free_bytes
        self.work_root = work_root or tempfile.gettempdir()
        self.free_bytes = free_bytes or (lambda path: shutil.disk_usage(path).free)

    def handle(self, task: Task) -> None:
        """Traite une tâche et la confirme ou la signale en échec. Ne lève pas d'exception métier."""
        try:
            self.process(task.asset_id, DerivativeKind(task.type))
        except Exception as exc:  # erreur transitoire : stockage, base, délai FFmpeg…
            log.warning("%s de %s en échec (tentative %d) : %s", task.type, task.asset_id, task.attempts + 1, exc)
            requeued = self.queue.fail(task, str(exc))
            if requeued is True:
                self._set_status(task, DerivativeStatus.PENDING, f"nouvelle tentative prévue : {exc}")
            elif requeued is False:
                self._set_status(task, DerivativeStatus.FAILED, f"abandon après {task.attempts + 1} tentatives : {exc}")
            # None : la tâche a déjà été reprise par un autre worker, ne rien écraser.
        else:
            self.queue.ack(task)

    def process(self, asset_id: str, kind: DerivativeKind) -> None:
        if kind is DerivativeKind.PIVOT:
            return self.process_pivot(asset_id)
        fmt, ext, content_type, accepted = SPECS[kind]
        with self.session_factory() as db:
            asset = db.get(Asset, uuid.UUID(asset_id))
            if asset is None:
                log.info("asset %s introuvable, tâche ignorée", asset_id)
                return
            media_kind = (asset.media_metadata or {}).get("detected_kind")
            if media_kind not in accepted:
                # Ne bloque pas la file : rien à produire pour ce type de média.
                log.info("%s non pris en charge pour %s (type %s), tâche ignorée", kind.value, asset_id, media_kind)
                return

            deriv = self._get_or_create(db, asset.id, kind, fmt)
            deriv.status = DerivativeStatus.PROCESSING
            deriv.attempts += 1
            deriv.error = None
            deriv.progress = 0
            db.commit()

            try:
                with self.workspace() as work:
                    src = os.path.join(work, "source")
                    dst = os.path.join(work, f"{kind.value}.{ext}")
                    with open(src, "wb") as f:
                        self.storage.download(asset.storage_key, f)
                    self._render(kind, src, dst, media_kind, asset.duration_seconds, deriv.id)
                    size = os.path.getsize(dst)
                    width, height = self._proxy_dimensions(dst) if kind is DerivativeKind.PROXY else self._dimensions(dst)
                    with open(dst, "rb") as f:
                        self.storage.put(deriv.storage_key, f, content_type)
            except (PermanentError, FFmpegError) as exc:
                deriv.status = DerivativeStatus.FAILED
                deriv.error = str(exc)[:2000]
                db.commit()
                log.info("%s de %s : échec définitif : %s", kind.value, asset_id, exc)
                return

            deriv.status = DerivativeStatus.READY
            deriv.progress = 100
            deriv.size_bytes, deriv.width, deriv.height = size, width, height
            db.commit()
            log.info("%s de %s prêt (%dx%s, %d octets)", kind.value, asset_id, width or 0, height, size)

    def process_pivot(self, asset_id: str) -> None:
        """Format pivot choisi dans les paramètres. Original conservé ; source déjà au format pivot : l'original
        sert de pivot (aucune copie). Espace disque vérifié avant (estimation de taille) : pas de job qui sature."""
        with self.session_factory() as db:
            settings = get_pivot_settings(db)
            prof = pivot_profile(settings["profile"])
            asset = db.get(Asset, uuid.UUID(asset_id))
            if asset is None or prof is None:
                log.info("pivot de %s ignoré (asset absent ou aucun format pivot configuré)", asset_id)
                return
            if (asset.media_metadata or {}).get("detected_kind") != "video":
                log.info("pivot non pris en charge pour %s (pas une vidéo), tâche ignorée", asset_id)
                return
            deriv = self._get_or_create(db, asset.id, DerivativeKind.PIVOT, prof.extension)
            old_key, old_uses_original = deriv.storage_key, deriv.uses_original
            deriv.storage_key = derivative_key(asset.id, DerivativeKind.PIVOT, prof.extension)
            deriv.format, deriv.profile, deriv.uses_original = prof.extension, prof.id, False
            deriv.status, deriv.error, deriv.progress = DerivativeStatus.PROCESSING, None, 0
            deriv.attempts += 1
            db.commit()

            def fail(message: str) -> None:
                deriv.status, deriv.error = DerivativeStatus.FAILED, message[:2000]
                db.commit()
                log.info("pivot de %s : échec définitif : %s", asset_id, message)

            estimate = prof.estimate_bytes(asset.duration_seconds)
            needed = asset.size_bytes + estimate + self.pivot_min_free_bytes
            free = self.free_bytes(self.work_root)
            if free < needed:
                return fail(f"espace disque insuffisant pour le format pivot : environ {needed / 1024 ** 3:.1f} Go "
                            f"nécessaires (dont {self.pivot_min_free_bytes / 1024 ** 3:.0f} Go de réserve), "
                            f"{free / 1024 ** 3:.1f} Go libres ; libérer de l'espace puis relancer")
            if estimate > self.pivot_max_bytes:
                return fail(f"pivot estimé à {estimate / 1024 ** 3:.1f} Go : au-delà de PIVOT_MAX_BYTES "
                            f"({self.pivot_max_bytes / 1024 ** 3:.0f} Go)")
            try:
                with self.workspace() as work:
                    src = os.path.join(work, "source")
                    dst = os.path.join(work, f"pivot.{prof.extension}")
                    with open(src, "wb") as f:
                        self.storage.download(asset.storage_key, f)
                    try:
                        info = self.probe(src, self.timeout)
                    except ProbeError as exc:
                        raise PermanentError(f"source illisible : {exc}") from exc
                    if prof.matches(info):
                        deriv.uses_original, deriv.size_bytes, (deriv.width, deriv.height) = True, asset.size_bytes, (1920, 1080)
                        deriv.status, deriv.progress = DerivativeStatus.READY, 100
                        db.commit()
                        self._drop_old(old_key, old_uses_original, deriv.storage_key, replaced_by_original=True)
                        log.info("pivot de %s : l'original est déjà au format %s", asset_id, prof.id)
                        return
                    video = next((x for x in info.get("streams", []) if x.get("codec_type") == "video"), {})
                    progress = self._progress_writer(deriv.id) if asset.duration_seconds else None
                    self.ffmpeg(prof.args(src, dst, video.get("r_frame_rate"), self.profile.threads, self.pivot_max_bytes),
                                self.pivot_timeout, on_progress=progress, duration=asset.duration_seconds)
                    if not _non_empty(dst):
                        raise PermanentError("FFmpeg n'a produit aucune sortie")
                    size = os.path.getsize(dst)
                    if size >= self.pivot_max_bytes:
                        raise PermanentError(f"pivot tronqué : limite PIVOT_MAX_BYTES ({self.pivot_max_bytes}) atteinte")
                    width, height = self._dimensions(dst)
                    with open(dst, "rb") as f:
                        self.storage.put(deriv.storage_key, f, prof.mime)
            except (PermanentError, FFmpegError) as exc:
                return fail(str(exc))
            deriv.status, deriv.progress = DerivativeStatus.READY, 100
            deriv.size_bytes, deriv.width, deriv.height = size, width, height
            db.commit()
            self._drop_old(old_key, old_uses_original, deriv.storage_key)
            log.info("pivot de %s prêt (%s, %d octets)", asset_id, prof.id, size)

    def _drop_old(self, old_key: str | None, old_uses_original: bool, new_key: str, replaced_by_original: bool = False) -> None:
        """Ancien fichier pivot devenu inutile (autre extension, ou l'original sert désormais de pivot) : supprimé
        après l'enregistrement du nouveau. Jamais un original (clé hors de « derivatives/ »)."""
        if old_key and not old_uses_original and (old_key != new_key or replaced_by_original) and old_key.startswith("derivatives/"):
            try:
                self.storage.delete(old_key)
            except Exception:
                log.warning("ancien fichier pivot non supprimé", extra={"key": old_key})

    def _render(self, kind: DerivativeKind, src: str, dst: str, media_kind: str, duration: float | None,
                deriv_id: uuid.UUID | None = None) -> None:
        if kind is DerivativeKind.PROXY:
            progress = self._progress_writer(deriv_id) if deriv_id and duration else None
            self.ffmpeg(proxy_args(src, dst, self.profile), self.timeout, on_progress=progress, duration=duration)
        else:
            # Frame représentative : 10 % de la durée d'une vidéo ; repli sur la 1re image si rien n'est sorti.
            # Le saut peut échouer (FFmpeg en erreur, ou rien en sortie) : flux sans image clé après le début,
            # fréquent pour un MPEG-TS reçu en direct. La 1re image sert alors de vignette.
            seek = duration * 0.1 if media_kind == "video" and duration else None
            if seek:
                try:
                    self.ffmpeg(thumbnail_args(src, dst, self.profile, seek), self.timeout)
                except FFmpegError as exc:
                    log.info("vignette : saut à %.1f s impossible, repli sur la première image", seek,
                             extra={"error": str(exc)[:200]})
            if not _non_empty(dst):
                self.ffmpeg(thumbnail_args(src, dst, self.profile), self.timeout)
        if not _non_empty(dst):
            raise PermanentError("FFmpeg n'a produit aucune sortie")
        if os.path.getsize(dst) >= self.profile.max_output_bytes:
            raise PermanentError(f"dérivé tronqué : limite MAX_DERIVATIVE_BYTES ({self.profile.max_output_bytes}) atteinte")

    def _progress_writer(self, deriv_id: uuid.UUID) -> Callable[[float], None]:
        """Écrit l'avancement en base au plus tous les 5 % ou toutes les 2 s (UPDATE direct, hors outbox)."""
        last = {"pct": -1, "at": 0.0}

        def write(fraction: float) -> None:
            pct = max(0, min(99, int(fraction * 100)))  # 100 seulement quand le dérivé est enregistré
            now = time.monotonic()
            if pct == last["pct"] or (pct - last["pct"] < 5 and now - last["at"] < 2):
                return
            last.update(pct=pct, at=now)
            with self.session_factory() as db:
                db.execute(update(Derivative).where(Derivative.id == deriv_id,
                                                    Derivative.status == DerivativeStatus.PROCESSING).values(progress=pct))
                db.commit()
        return write

    def _dimensions(self, path: str) -> tuple[int | None, int | None]:
        try:
            streams = self.probe(path, self.timeout).get("streams", [])
        except ProbeError as exc:
            raise PermanentError(f"dérivé illisible : {exc}") from exc
        video = next((s for s in streams if s.get("codec_type") == "video"), {})
        return video.get("width"), video.get("height")

    def _proxy_dimensions(self, path: str) -> tuple[int | None, int | None]:
        """Le proxy n'est déclaré prêt (lisible) que si le fichier et son conteneur le permettent dans un navigateur."""
        try:
            info = self.probe(path, self.timeout)
        except ProbeError as exc:
            raise PermanentError(f"proxy illisible : {exc}") from exc
        problem = web_playback_problem(info, path)
        if problem:
            raise PermanentError(f"proxy non lisible dans un navigateur : {problem}")
        video = next(s for s in info["streams"] if s.get("codec_type") == "video")
        return video.get("width"), video.get("height")

    @staticmethod
    def _get_or_create(db: Session, asset_id: uuid.UUID, kind: DerivativeKind, fmt: str) -> Derivative:
        deriv = db.scalar(select(Derivative).where(Derivative.asset_id == asset_id, Derivative.kind == kind))
        if deriv is None:
            ext = fmt if kind is DerivativeKind.PIVOT else None
            deriv = Derivative(asset_id=asset_id, kind=kind, format=fmt, attempts=0,
                               storage_key=derivative_key(asset_id, kind, ext))
            db.add(deriv)
        return deriv

    def _set_status(self, task: Task, status: DerivativeStatus, error: str) -> None:
        try:
            with self.session_factory() as db:
                deriv = db.scalar(select(Derivative).where(
                    Derivative.asset_id == uuid.UUID(task.asset_id), Derivative.kind == DerivativeKind(task.type)))
                if deriv is not None:
                    deriv.status = status
                    if status is DerivativeStatus.PENDING:
                        deriv.progress = None
                    deriv.error = error[:2000]
                    db.commit()
        except Exception:
            log.exception("impossible de mettre à jour le dérivé %s de %s", task.type, task.asset_id)


def _non_empty(path: str) -> bool:
    return os.path.exists(path) and os.path.getsize(path) > 0


def main() -> None:
    configure_logging("transcoder")
    s = get_settings()
    profile = Profile(
        threads=s.ffmpeg_threads, thumbnail_width=s.thumbnail_width, proxy_max_height=s.proxy_max_height,
        proxy_video_codec=s.proxy_video_codec, proxy_crf=s.proxy_crf, proxy_preset=s.proxy_preset,
        proxy_audio_bitrate=s.proxy_audio_bitrate, max_output_bytes=s.max_derivative_bytes,
    )
    queue = get_queue()
    if s.ffmpeg_runner == "docker":
        transcoder, slots, threads = _docker_mode(s, queue, profile)
    else:
        transcoder = Transcoder(get_session, get_storage(), queue, profile, timeout=s.ffmpeg_timeout_seconds, **_pivot_kwargs(s))
        slots, threads = None, s.ffmpeg_concurrency
    run_workers(queue, QUEUE, transcoder.handle, concurrency=threads, slots=slots)


def _pivot_kwargs(s) -> dict:
    return {"pivot_timeout": s.pivot_timeout_seconds, "pivot_max_bytes": s.pivot_max_bytes,
            "pivot_min_free_bytes": s.pivot_min_free_bytes}


def _docker_mode(s, queue, profile):
    """Un conteneur FFmpeg dédié par job, via le lanceur ; limite globale partagée dans Redis."""
    from mam.ffmpeg_slots import SlotPool
    from mam.transcoder.remote import LauncherRunner
    runner = LauncherRunner(s.launcher_url, s.launcher_token, s.ffmpeg_work_root)
    while True:  # le lanceur calcule la limite effective (configuration, 8 au plus, ressources du serveur)
        try:
            capacity = runner.capacity()
            break
        except Exception as exc:
            log.warning("lanceur FFmpeg indisponible, nouvel essai dans 5 s : %s", exc)
            time.sleep(5)
    limit = int(capacity["effective_limit"])
    log.info("jobs FFmpeg en conteneurs dédiés", extra={"event": "ffmpeg_runner_docker", "effective_limit": limit,
                                                        "capacity": capacity})
    transcoder = Transcoder(get_session, get_storage(), queue, profile, timeout=s.ffmpeg_timeout_seconds,
                            ffmpeg=runner, workspace=runner.workspace, work_root=s.ffmpeg_work_root, **_pivot_kwargs(s))
    # Autant de fils que de places : chacun attend une place avant de prendre une tâche.
    return transcoder, SlotPool(queue.r, limit), limit


if __name__ == "__main__":
    main()
