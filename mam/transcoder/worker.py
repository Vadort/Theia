"""Worker FFmpeg : lit la file « derive » et produit vignette JPEG, proxy vidéo, format pivot et proxy en
direct des ingests (tâche « live », voir mam.live)."""
import io
import json
import logging
import math
import os
import shutil
import tempfile
import threading
import time
import uuid
from contextlib import nullcontext
from functools import partial
from dataclasses import replace
from collections.abc import Callable

from sqlalchemy import select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from mam.config import get_settings
from mam.db import get_session
from mam.logs import configure_logging
from mam.indexer.probe import ProbeError, run_ffprobe
from mam import live, metrics, tams, tracing
from mam.models import Asset, Derivative, DerivativeKind, DerivativeStatus, IngestRecording
from mam.outage import database_up, is_outage, services_up
from mam.pivot import get_pivot_settings
from mam.pivot import profile as pivot_profile
from mam.queue import Task, TaskQueue, get_queue
from mam.runner import run_workers
from mam.storage import S3Storage, get_storage
from mam.subclips import clip_range, parent_proxy, waiting_children
from mam.subclips import enqueue as subclips_enqueue
from mam.transcoder import accel
from mam.transcoder.nvenc import NvencDetector, NvencStatus, detect_local, encoder_info
from mam.transcoder.remote import LauncherError
from mam.transcoder.ffmpeg import (WAVEFORM_FLOOR_DB, FFmpegError, FFmpegTimeout, Profile, parse_waveform, proxy_args,
                                   run_ffmpeg, thumbnail_args, waveform_args, waveform_bucket, web_playback_problem)

log = logging.getLogger("mam.transcoder")
QUEUE = "derive"

# type de dérivé -> (format, extension, type MIME, types de média acceptés)
SPECS = {
    DerivativeKind.THUMBNAIL: ("jpeg", "jpg", "image/jpeg", ("video", "image")),
    DerivativeKind.PROXY: ("mp4", "mp4", "video/mp4", ("video",)),
    # Forme d'onde du lecteur : calculée depuis le proxy prêt (le son entendu), relancée après chaque proxy.
    DerivativeKind.WAVEFORM: ("json", "json", "application/json", ("video",)),
}
# Le format pivot dépend du profil choisi dans les paramètres (mam.pivot) : voir Transcoder.process_pivot.


class PermanentError(Exception):
    """Erreur qui ne se résoudra pas en réessayant : le dérivé passe en échec sans nouvelle tentative."""


class ProxyDiskFull(PermanentError):
    """Proxy arrêté au plafond d'espace disque : ni bascule NVENC → mode actuel (même résultat), ni nouvel essai."""


def derivative_key(asset_id: uuid.UUID, kind: DerivativeKind, extension: str | None = None) -> str:
    """Clé fixe par (asset, type) : relancer un traitement écrase le même objet."""
    return f"derivatives/{asset_id}/{kind.value}.{extension or SPECS[kind][1]}"


class Transcoder:
    def __init__(self, session_factory: Callable[[], Session], storage: S3Storage, queue: TaskQueue,
                 profile: Profile, timeout: int = 600,
                 ffmpeg: Callable[[list[str], int], None] = run_ffmpeg,
                 probe: Callable[[str, int], dict] = run_ffprobe,
                 workspace: Callable | None = None, long_timeout: int = 86400, idle_timeout: int | None = 300,
                 pivot_max_bytes: int = 20 * 1024 ** 3, pivot_min_free_bytes: int = 5 * 1024 ** 3,
                 work_root: str | None = None, free_bytes: Callable[[str], int] | None = None,
                 proxy_min_free_bytes: int = 1024 ** 3,
                 live_timeout: int = 4 * 3600 + 600, live_idle_seconds: int = 20, live_poll_seconds: float = 1.0,
                 nvenc: NvencDetector | None = None):
        self.session_factory = session_factory
        self.storage = storage
        self.queue = queue
        self.profile = profile
        self.timeout = timeout
        self.ffmpeg = ffmpeg
        self.probe = probe
        # Dossier de travail : temporaire local, ou dossier du job dans le volume partagé (conteneurs dédiés).
        self.workspace = workspace or (lambda: tempfile.TemporaryDirectory(prefix="mam-derive-"))
        # Jobs longs (proxy, pivot) : plafond de sécurité + arrêt seulement si FFmpeg ne progresse plus ;
        # `timeout` (FFMPEG_TIMEOUT_SECONDS) ne s'applique plus qu'aux jobs courts (vignettes) et à ffprobe.
        self.long_timeout = long_timeout
        self.idle_timeout = idle_timeout
        # Encodage NVIDIA (NVENC) des proxys si réellement disponible ; sinon mode actuel (mam.transcoder.nvenc).
        self.nvenc = nvenc or NvencDetector(lambda: NvencStatus(False, "détection NVENC non configurée pour ce worker", time.time()))
        self.pivot_max_bytes = pivot_max_bytes
        self.pivot_min_free_bytes = pivot_min_free_bytes
        self.proxy_min_free_bytes = proxy_min_free_bytes
        self.work_root = work_root or tempfile.gettempdir()
        self.free_bytes = free_bytes or (lambda path: shutil.disk_usage(path).free)
        self.live_timeout = live_timeout
        self.live_idle_seconds = live_idle_seconds
        self.live_poll_seconds = live_poll_seconds
        self.live_start_timeout = max(60, 3 * live_idle_seconds)   # attente des premières données reçues
        # Fin d'ingest : le job du proxy en direct s'arrête après live_idle_seconds sans donnée ; le proxy définitif
        # l'attend au plus ce délai pour pouvoir le réutiliser (sinon : calcul habituel).
        self.live_reuse_wait = 2 * live_idle_seconds + 30
        # Lanceur FFmpeg plein (429 : places prises par les travaux des workflows, une transcription…) : attente d'une
        # place jusqu'à busy_wait_seconds, sans compter de tentative (sinon 3 refus en 1 s abandonnaient la tâche).
        self.busy_wait_seconds = 3600
        self.sleep = time.sleep
        self.slots = None                    # places FFmpeg partagées : rendue pendant l'attente du lanceur
        self.source_cache = None             # copies partagées avec les briques des workflows (mam.workflows.source_cache)
        self._job = threading.local()        # dérivé traité par ce fil : attente d'une place affichée, priorité relue

    def _copy_source(self, key: str, dst: str) -> None:
        """Original en lecture seule dans le dossier du job : une seule copie pour la vignette, le proxy, le pivot et les
        briques des workflows."""
        self._job.source = None
        version = getattr(self.storage, "version", None)
        if self.source_cache is None or version is None:
            with open(dst, "wb") as f:
                self.storage.download(key, f)
            return
        tag, size = version(key)
        self._job.source = (key, tag)
        self.source_cache.fetch(key, tag, size, dst, lambda f: self.storage.download(key, f))

    def handle(self, task: Task) -> None:
        """Traite une tâche et la confirme ou la signale en échec. Ne lève pas d'exception métier."""
        if task.type == "live":            # proxy en direct : jamais retenté (le direct est passé), voir process_live
            try:
                self.process_live(task.asset_id)
            except Exception:
                log.exception("proxy en direct du média %s arrêté sur une erreur : l'enregistrement continue, le proxy définitif sera produit à la fin", task.asset_id, extra={"event": "live_proxy_failed"})
                self._live_state(task.asset_id, "failed", "erreur interne du proxy en direct")
            self.queue.ack(task)
            return
        try:
            self.process(task.asset_id, DerivativeKind(task.type))
        except Exception as exc:  # erreur transitoire : stockage, base, délai FFmpeg…
            if self._asset_deleted(task.asset_id):       # supprimé pendant le traitement : rien à refaire, pas un échec
                log.info("tâche de dérivé ignorée : média supprimé entre-temps",
                         extra={"event": "derivative_task_skipped", "asset_id": task.asset_id, "kind": task.type})
                self.queue.ack(task)
                return
            requeued = self.queue.fail(task, str(exc), outage=is_outage(exc))
            fields = {"asset_id": task.asset_id, "kind": task.type, "attempt": task.attempts + 1,
                      "error": f"{type(exc).__name__}: {exc}"[:500]}
            if requeued is True:
                log.warning("%s du média en échec (tentative %d) : nouvel essai automatique", task.type, task.attempts + 1,
                            extra={"event": "derivative_attempt_failed", **fields})
                self._set_status(task, DerivativeStatus.PENDING, f"nouvelle tentative prévue : {exc}")
            elif requeued is False:
                log.error("%s du média abandonné après %d tentatives", task.type, task.attempts + 1,
                          extra={"event": "derivative_abandoned", **fields,
                                 "action": "relancer le job depuis la page Jobs ou la fiche du média après avoir corrigé la cause"})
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
                log.info("tâche de dérivé ignorée : média supprimé entre-temps", extra={"event": "derivative_task_skipped", "asset_id": asset_id})
                return
            media_kind = (asset.media_metadata or {}).get("detected_kind")
            if media_kind not in accepted:
                # Ne bloque pas la file : rien à produire pour ce type de média.
                log.info("%s non pris en charge pour %s (type %s), tâche ignorée", kind.value, asset_id, media_kind)
                return
            proxy = None
            if kind is DerivativeKind.WAVEFORM:
                proxy = db.scalar(select(Derivative).where(Derivative.asset_id == asset.id, Derivative.kind == DerivativeKind.PROXY))
                if proxy is None or proxy.status is not DerivativeStatus.READY:
                    # Pas de ligne créée : la fin du proxy relancera la forme d'onde (et la réconciliation aussi).
                    log.info("forme d'onde différée : proxy pas encore prêt", extra={"event": "derivative_task_skipped", "asset_id": asset_id, "kind": kind.value})
                    return

            cut_from = None                              # subclip : proxy du média d'origine, où le segment est découpé
            if asset.subclip_id is not None and kind in (DerivativeKind.PROXY, DerivativeKind.THUMBNAIL):
                state, cut_from = parent_proxy(db, asset)
                known = db.scalar(select(Derivative.id).where(Derivative.asset_id == asset.id, Derivative.kind == kind))
                if state == "pending" and known is None:
                    # Pas de ligne créée : la fin du proxy du média d'origine relancera la tâche (et la réconciliation aussi).
                    log.info("%s d'un subclip différé : proxy du média d'origine pas encore prêt", kind.value,
                             extra={"event": "derivative_task_skipped", "asset_id": asset_id, "kind": kind.value})
                    return

            deriv = self._get_or_create(db, asset.id, kind, fmt)
            if deriv.removed_at is not None:             # job supprimé (annulé) depuis la page Jobs : tâche ignorée
                log.info("tâche de dérivé ignorée : job supprimé de la page Jobs", extra={"event": "derivative_task_skipped", "asset_id": asset_id, "kind": kind.value})
                return
            deriv.status = DerivativeStatus.PROCESSING
            deriv.node = get_settings().mam_node or "local"
            deriv.attempts += 1
            deriv.error = None
            deriv.progress = 0
            deriv.waiting = False
            db.commit()
            self._job.deriv_id = deriv.id
            # Média déposé : avant les briques. Un subclip se lit déjà dans son média d'origine, et ils sont nombreux :
            # les faire passer devant retardait les workflows (test de charge du 25/12/2026).
            self._job.first = asset.subclip_id is None
            self._job.loudness = self._job.source = None
            peaks = self._job.peaks = None               # crêtes audio relevées pendant l'encodage du proxy
            self._job.clip = clip_range(db, asset)       # subclip : seul le segment de l'original du parent est lu

            try:
                with self.workspace() as work:
                    src = os.path.join(work, "source")
                    dst = os.path.join(work, f"{kind.value}.{ext}")
                    # Ingest en direct : le proxy produit pendant la réception (mêmes réglages H.264 / AAC) est
                    # réassemblé sans réencodage et validé ; sinon (ou s'il est invalide), calcul habituel.
                    reused = kind is DerivativeKind.PROXY and not self._job.clip and self._reuse_live_proxy(asset, deriv.id, dst, work)
                    expected = asset.duration_seconds
                    if kind is DerivativeKind.PROXY and not reused:
                        self._job.peaks = (os.path.join(work, "peaks.txt"), waveform_bucket(expected))
                    if proxy is not None:
                        self._render_waveform(asset, proxy.storage_key, work, dst)
                    elif not reused and not (cut_from and self._cut_from_proxy(cut_from, kind, src, dst, expected, deriv.id)):
                        self._copy_source(asset.storage_key, src)
                        if self._job.clip:
                            from mam.clip_source import prepare
                            self._job.clip = prepare(src, self._job.clip, lambda args: self._ff("clip", args, self.timeout),
                                                     lambda path: self.probe(path, self.timeout))
                        if kind is DerivativeKind.PROXY:
                            # Durée du fichier réellement encodé : celle de la fiche peut être périmée (fichier remplacé
                            # par un workflow, par un extrait, avant la réindexation), et un proxy complet était
                            # alors refusé comme « incomplet » par tous les encodeurs.
                            expected = expected if self._job.clip else self._source_duration(src) or expected
                        self._render(kind, src, dst, media_kind, expected, deriv.id)
                    size = os.path.getsize(dst)
                    width, height = (self._proxy_dimensions(dst, expected) if kind is DerivativeKind.PROXY
                                     else (None, None) if kind is DerivativeKind.WAVEFORM else self._dimensions(dst))
                    with open(dst, "rb") as f:
                        self.storage.put(deriv.storage_key, f, content_type)
                    peaks = self._read_peaks(asset.duration_seconds)
                    self._share_loudness()
            except (PermanentError, FFmpegError) as exc:
                deriv.status = DerivativeStatus.FAILED
                deriv.error = str(exc)[:2000]
                db.commit()
                log.error("%s du média en échec définitif (fichier illisible ou non pris en charge, pas de nouvel essai)", kind.value,
                          extra={"event": "derivative_failed", "asset_id": asset_id, "kind": kind.value, "error": str(exc)[:500],
                                 "action": "vérifier le fichier source ; relancer depuis la page Jobs si la cause est corrigée"})
                return

            # Média supprimé pendant le calcul : sa suppression n'a pas pu retirer ce fichier, écrit après. Il est
            # retiré ici (sinon fichier orphelin dans le stockage objet) et la tâche s'arrête sans nouvel essai.
            key = deriv.storage_key                      # lue avant : illisible une fois la transaction annulée
            if db.scalar(select(Asset.id).where(Asset.id == asset.id)) is None:
                return self._drop_orphan(db, key, asset_id, kind)
            deriv.status = DerivativeStatus.READY
            deriv.progress = 100
            deriv.size_bytes, deriv.width, deriv.height = size, width, height
            try:
                db.commit()
            except StaleDataError:                       # supprimé entre la vérification et l'enregistrement
                return self._drop_orphan(db, key, asset_id, kind)
            metrics.DERIVATIVE_BYTES.labels(kind.value).inc(size)
            log.info("%s du média prêt (%sx%s, %d octets)", kind.value, width or 0, height, size,
                     extra={"event": "derivative_ready", "asset_id": asset_id, "kind": kind.value, "size_bytes": size})
            if kind is DerivativeKind.PROXY:
                self._drop_live_proxy(db, asset.id)
                subclips_enqueue(self.queue, waiting_children(db, asset))     # subclips qui attendaient ce proxy
                # Nouveau proxy : forme d'onde (re)calculée sur ce son (même clé : remplacée, sans doublon), sauf si elle a
                # été relevée pendant l'encodage (ni conteneur ni lecture du proxy en plus).
                if peaks and self._store_waveform(db, asset.id, peaks):
                    return
                try:
                    self.queue.enqueue(QUEUE, DerivativeKind.WAVEFORM.value, asset_id, low=asset.subclip_id is not None)
                except Exception:
                    log.warning("forme d'onde non demandée (file injoignable) : la réconciliation la relancera",
                                exc_info=True, extra={"event": "waveform_enqueue_failed", "asset_id": asset_id})

    def _read_peaks(self, duration: float | None) -> dict | None:
        """Crêtes relevées pendant l'encodage du proxy, ou None : la forme d'onde est alors calculée depuis le proxy."""
        spec = getattr(self._job, "peaks", None)
        if not spec or not _non_empty(spec[0]):
            return None
        with open(spec[0], encoding="utf-8", errors="replace") as f:
            data = parse_waveform(f.read(), spec[1], duration)
        return data if data["channels"] else None

    def _share_loudness(self) -> None:
        """Sonie relevée pendant l'encodage du proxy, gardée pour les briques « Analyser » et « Correction de sonie »."""
        path, source = getattr(self._job, "loudness", None), getattr(self._job, "source", None)
        if not path or not source or not _non_empty(path):
            return
        from mam.pad import parse_r128
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                self.source_cache.remember(*source, "stereo", parse_r128(f.read()))
        except OSError:
            log.info("sonie relevée avec le proxy illisible : les briques la mesureront", exc_info=True)

    def _store_waveform(self, db: Session, asset_id: uuid.UUID, data: dict) -> bool:
        """Enregistre la forme d'onde relevée avec le proxy. False : non faite, le calcul habituel est demandé."""
        fmt, _, content_type, _ = SPECS[DerivativeKind.WAVEFORM]
        body = json.dumps(data, separators=(",", ":")).encode()
        try:
            deriv = self._get_or_create(db, asset_id, DerivativeKind.WAVEFORM, fmt)
            if deriv.removed_at is not None:
                return True                              # job supprimé de la page Jobs : rien à refaire
            key = deriv.storage_key
            self.storage.put(key, io.BytesIO(body), content_type)
            if db.scalar(select(Asset.id).where(Asset.id == asset_id)) is None:
                self._drop_orphan(db, key, str(asset_id), DerivativeKind.WAVEFORM)
                return True
            deriv.status, deriv.error, deriv.progress, deriv.waiting = DerivativeStatus.READY, None, 100, False
            deriv.node = get_settings().mam_node or "local"
            deriv.size_bytes = len(body)
            db.commit()
        except Exception:
            db.rollback()
            log.info("forme d'onde relevée avec le proxy non enregistrée : calcul habituel demandé", exc_info=True,
                     extra={"event": "waveform_with_proxy_failed", "asset_id": str(asset_id)})
            return False
        metrics.DERIVATIVE_BYTES.labels("waveform").inc(len(body))
        log.info("forme d'onde du média prête, relevée avec le proxy", extra={
            "event": "derivative_ready", "asset_id": str(asset_id), "kind": "waveform", "size_bytes": len(body)})
        return True

    def _peaks_for(self, src: str) -> tuple[str, float] | None:
        """Crêtes à relever avec ce proxy : seulement si la source a du son (sinon FFmpeg refuserait la sortie)."""
        spec = getattr(self._job, "peaks", None)
        if not spec:
            return None
        try:
            streams = (self.probe(src, self.timeout) or {}).get("streams") or []
        except Exception:
            return None
        # Sonie : seulement si elle servira telle quelle aux deux briques (1re piste stéréo à 48 kHz), et pour un média entier.
        from mam.workflows.source_cache import loudness_name
        if getattr(self._job, "source", None) and not getattr(self._job, "clip", None) and loudness_name({"streams": streams}, "") == "stereo":
            self._job.loudness = os.path.join(os.path.dirname(spec[0]), "r128.txt")
        return spec if any(st.get("codec_type") == "audio" for st in streams) else None

    def _cut_from_proxy(self, key: str, kind: DerivativeKind, src: str, dst: str, duration: float | None, deriv_id: uuid.UUID) -> bool:
        """Proxy ou vignette d'un subclip découpé dans le proxy du média d'origine : ni copie, ni décodage de l'original.
        Proxy illisible, remplacé ou trop court : False, le calcul habituel (depuis l'original) a lieu."""
        try:
            self._copy_source(key, src)
            self._render(kind, src, dst, "video", duration, deriv_id)
            if kind is DerivativeKind.PROXY:
                self._proxy_dimensions(dst, duration)
            return True
        except LauncherError:
            raise                                        # lanceur injoignable : passager
        except Exception as exc:
            log.info("subclip : découpe dans le proxy du média d'origine impossible, original utilisé", extra={
                "event": "subclip_from_original", "kind": kind.value, "error": " ".join(str(exc).split())[:300]})
            for path in (src, dst):
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
            return False

    def _drop_orphan(self, db: Session, key: str, asset_id: str, kind: DerivativeKind) -> None:
        db.rollback()
        try:
            self.storage.delete(key)
        except Exception:
            log.warning("fichier d'un dérivé de média supprimé non retiré du stockage", exc_info=True,
                        extra={"event": "derivative_orphan_left", "asset_id": asset_id, "kind": kind.value, "key": key})
            return
        log.info("média supprimé pendant le calcul : %s retiré du stockage", kind.value,
                 extra={"event": "derivative_task_skipped", "asset_id": asset_id, "kind": kind.value})

    def process_pivot(self, asset_id: str) -> None:
        """Format pivot choisi dans les paramètres. Original conservé. Les caractéristiques réelles de la source
        (ffprobe, lue sur place) sont comparées au profil : conforme → l'original sert de pivot, sans transcodage ni
        copie ; sinon transcodage. La décision et ses critères sont enregistrés dans le job (`decision`).
        Espace disque vérifié avant (estimation de taille) : pas de job qui sature."""
        with self.session_factory() as db:
            child = db.scalar(select(Asset.subclip_id).where(Asset.id == uuid.UUID(asset_id)))
            if child is not None:                        # le pivot d'un subclip est produit à l'envoi, jamais l'original entier
                log.info("pivot ignoré : subclip", extra={"event": "derivative_task_skipped", "asset_id": asset_id, "kind": "pivot"})
                return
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
            if deriv.removed_at is not None:             # job supprimé (annulé) depuis la page Jobs
                log.info("pivot ignoré : job supprimé de la page Jobs", extra={"event": "derivative_task_skipped", "asset_id": asset_id, "kind": "pivot"})
                return
            old_key, old_uses_original = deriv.storage_key, deriv.uses_original
            deriv.storage_key = derivative_key(asset.id, DerivativeKind.PIVOT, prof.extension)
            deriv.format, deriv.profile, deriv.uses_original = prof.extension, prof.id, False
            deriv.decision, deriv.encoder = None, None
            deriv.status, deriv.error, deriv.progress = DerivativeStatus.PROCESSING, None, 0
            deriv.node = get_settings().mam_node or "local"
            deriv.attempts += 1
            deriv.waiting = False
            db.commit()
            self._job.deriv_id = deriv.id

            def fail(message: str) -> None:
                deriv.status, deriv.error = DerivativeStatus.FAILED, message[:2000]
                db.commit()
                log.error("format pivot du média en échec définitif (pas de nouvel essai)",
                          extra={"event": "pivot_failed", "asset_id": asset_id, "error": str(message)[:500],
                                 "action": "consulter l'erreur sur la fiche du média ; relancer le pivot après correction"})

            try:
                with self.workspace() as work:
                    src = os.path.join(work, "source")
                    dst = os.path.join(work, f"pivot.{prof.extension}")
                    # 1. Caractéristiques réelles de l'original, lues sur place (quelques Ko, sans copie) ; repli sur
                    #    la copie complète si la lecture directe est impossible.
                    info = self._probe_original(asset.storage_key)
                    copied = info is None
                    if copied:
                        self._copy_source(asset.storage_key, src)
                        try:
                            info = self.probe(src, self.timeout)
                        except ProbeError as exc:
                            raise PermanentError(f"source illisible : {exc}") from exc
                    # 2. Décision visible dans le job : conforme (aucun transcodage) ou conversion nécessaire.
                    check = prof.conformance(info)
                    decision = {"outcome": "conform" if check.conform else "convert", "summary": check.summary(),
                                "profile": prof.id, "criteria": [c.as_dict() for c in check.criteria]}
                    if check.conform:
                        decision["copy"] = "aucune : l'original, conservé tel quel, sert de média pivot"
                        deriv.decision = decision
                        deriv.encoder = {"mode": "none", "label": "aucun encodage (original conforme)"}
                        deriv.uses_original, deriv.size_bytes, (deriv.width, deriv.height) = True, asset.size_bytes, (1920, 1080)
                        deriv.status, deriv.progress = DerivativeStatus.READY, 100
                        db.commit()
                        self._drop_old(old_key, old_uses_original, deriv.storage_key, replaced_by_original=True)
                        log.info("pivot de %s : conforme au format %s, transcodage ignoré", asset_id, prof.id)
                        return
                    decision["copy"] = ("copie de l'original dans le dossier de travail du job (le conteneur FFmpeg, sans "
                                        "réseau, ne lit que ce dossier), effacée à la fin ; ce n'est pas un transcodage")
                    deriv.decision = decision
                    # NVENC n'encode que le H.264, le HEVC et l'AV1 : les codecs pivot restent en mode actuel.
                    deriv.encoder = encoder_info("cpu", f"{prof.codec_label or prof.video_codec} : codec non pris en charge "
                                                        "par NVENC (H.264, HEVC et AV1 seulement)")
                    db.commit()
                    log.info("pivot de %s : %s", asset_id, check.summary())
                    # Place pour la copie et le pivot vérifiée seulement quand une conversion est nécessaire.
                    estimate = prof.estimate_bytes(asset.duration_seconds)
                    needed = (0 if copied else asset.size_bytes) + estimate + self.pivot_min_free_bytes
                    free = self.free_bytes(self.work_root)
                    if free < needed and self.source_cache is not None:
                        free = self.source_cache.release(needed)
                    if free < needed:
                        raise PermanentError(f"espace disque insuffisant pour le format pivot : environ {needed / 1024 ** 3:.1f} Go "
                                             f"nécessaires (dont {self.pivot_min_free_bytes / 1024 ** 3:.0f} Go de réserve), "
                                             f"{free / 1024 ** 3:.1f} Go libres ; libérer de l'espace puis relancer")
                    if estimate > self.pivot_max_bytes:
                        raise PermanentError(f"pivot estimé à {estimate / 1024 ** 3:.1f} Go : au-delà de PIVOT_MAX_BYTES "
                                             f"({self.pivot_max_bytes / 1024 ** 3:.0f} Go)")

                    if not copied:
                        self._copy_source(asset.storage_key, src)
                    video = next((x for x in info.get("streams", []) if x.get("codec_type") == "video"), {})
                    progress = self._progress_writer(deriv.id) if asset.duration_seconds else None
                    self._ff("pivot", prof.args(src, dst, video.get("r_frame_rate"), self.profile.threads, self.pivot_max_bytes,
                                                interlaced=check.interlaced),
                             self.long_timeout, on_progress=progress, duration=asset.duration_seconds, idle_timeout=self.idle_timeout)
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
            key = deriv.storage_key
            try:
                db.commit()
            except StaleDataError:                       # média supprimé pendant la conversion : fichier retiré
                return self._drop_orphan(db, key, asset_id, DerivativeKind.PIVOT)
            metrics.DERIVATIVE_BYTES.labels("pivot").inc(size)
            self._drop_old(old_key, old_uses_original, deriv.storage_key)
            log.info("pivot de %s prêt (%s, %d octets)", asset_id, prof.id, size)

    def _probe_original(self, key: str) -> dict | None:
        """ffprobe directement sur l'original (stockage réseau monté, ou URL signée du stockage objet) ; None si
        impossible (l'appelant copie alors le fichier et l'analyse localement)."""
        source_for = getattr(self.storage, "probe_source", None)
        if source_for is None:
            return None
        try:
            return self.probe(source_for(key), self.timeout)
        except Exception as exc:
            log.info("analyse sur place impossible, copie complète", extra={"error": type(exc).__name__})
            return None

    def _ff(self, kind: str, args: list[str], timeout: int, **kw) -> None:
        """Lance un job FFmpeg (local ou conteneur dédié) ; lanceur plein : attente d'une place (voir busy_wait_seconds)."""
        from mam.transcoder.remote import LIVE_PRIORITY, LauncherBusy, LauncherUnavailable, Turn
        deadline = time.monotonic() + self.busy_wait_seconds
        deriv_id = None if kind == "live" else getattr(self._job, "deriv_id", None)
        if kind == "proxy" and getattr(self._job, "clip", None):
            from mam.workflows.media import clip_inputs
            args = clip_inputs(args, list(self._job.clip))
        waited = False
        turn = Turn(LIVE_PRIORITY if kind == "live" else self._priority(deriv_id),
                    on_start=lambda: waited and self._waiting(deriv_id, False), first=getattr(self._job, "first", False) and kind in ("proxy", "thumbnail", "waveform"))
        while True:
            try:
                with turn:
                    return self._ff_once(kind, args, timeout, **kw)
            except LauncherBusy as exc:
                if time.monotonic() >= deadline:
                    raise
                if not waited:
                    waited = True
                    self._waiting(deriv_id, True)
                    if isinstance(exc, LauncherUnavailable):        # redémarrage du lanceur : attente, pas un échec
                        log.info("lanceur FFmpeg injoignable : %s en attente", kind,
                                 extra={"event": "derivative_launcher_down", "kind": kind})
                    else:
                        log.info("lanceur FFmpeg plein : %s en attente d'une place", kind,
                                 extra={"event": "derivative_launcher_busy", "kind": kind})
                with self.slots.pause("live" if kind == "live" else "default") if self.slots else nullcontext():
                    self.sleep(turn.delay(exc))
                if not exc.next_in_line:
                    turn.priority = LIVE_PRIORITY if kind == "live" else self._priority(deriv_id)   # modifiable pendant l'attente

    def _priority(self, deriv_id: uuid.UUID | None) -> int:
        if deriv_id is None:
            return 0
        with self.session_factory() as db:
            return db.scalar(select(Derivative.priority).where(Derivative.id == deriv_id)) or 0

    def _waiting(self, deriv_id: uuid.UUID | None, waiting: bool) -> None:
        """« En attente d'une place » dans la page Jobs (affichage seulement : ne fait jamais échouer le traitement)."""
        if deriv_id is None:
            return
        try:
            with self.session_factory() as db:
                db.execute(update(Derivative).where(Derivative.id == deriv_id).values(waiting=waiting))
                db.commit()
        except Exception:
            log.warning("attente d'une place non affichée (base injoignable)", exc_info=True,
                        extra={"event": "derivative_waiting_not_saved"})

    def _ff_once(self, kind: str, args: list[str], timeout: int, **kw) -> None:
        """Un job FFmpeg (local ou conteneur dédié) : durée, issue et span de trace par type de dérivé."""
        from mam.transcoder.remote import LauncherBusy
        started = time.monotonic()
        outcome = "error"
        metrics.FFMPEG_RUNNING.labels(kind).inc()
        try:
            with tracing.span(f"ffmpeg {kind}", **{"mam.derivative.kind": kind}):
                self.ffmpeg(args, timeout, **kw)
            outcome = "success"
        except LauncherBusy:                             # pas de place : rien n'a tourné, ni erreur ni durée
            outcome = None
            raise
        except FFmpegTimeout:
            outcome = "timeout"
            raise
        except FFmpegError:
            outcome = "failed"
            raise
        finally:
            metrics.FFMPEG_RUNNING.labels(kind).dec()
            if outcome:
                metrics.FFMPEG_JOBS.labels(kind, outcome).inc()
                metrics.FFMPEG_DURATION.labels(kind).observe(time.monotonic() - started)

    def _reuse_live_proxy(self, asset: Asset, deriv_id: uuid.UUID, dst: str, work: str) -> bool:
        """Réutilise le proxy en cours de création d'un ingest en direct comme proxy définitif, sans réencodage.

        Le proxy en direct est produit avec les réglages du proxy définitif (H.264 High 4:2:0, CRF, preset,
        hauteur, AAC stéréo : mam.live.live_args) ; seul le conteneur diffère (HLS à segments fMP4). Ses segments
        publiés sont réassemblés en un MP4 « faststart » (FFmpeg, copie des flux, conteneur dédié comme tout job),
        puis validés comme un proxy calculé (lisible dans un navigateur, durée de la source). Renvoie False — et
        le calcul habituel a lieu — s'il n'y a pas de proxy en direct terminé, ou s'il est invalide. Rien n'est
        supprimé ici : les segments ne le sont qu'une fois le proxy définitif enregistré (prêt)."""
        with self.session_factory() as db:
            rec = db.scalars(select(IngestRecording).where(IngestRecording.asset_id == asset.id)
                             .order_by(IngestRecording.started_at.desc()).limit(1)).first()
        if rec is None or rec.live_status is None:
            return False                                       # pas un ingest avec proxy en direct
        rid = rec.id
        deadline = time.monotonic() + self.live_reuse_wait
        while rec.live_status in live.ACTIVE and time.monotonic() < deadline:   # job live en train de finir
            time.sleep(min(1.0, self.live_poll_seconds))
            with self.session_factory() as db:
                rec = db.get(IngestRecording, rid)
            if rec is None:
                return False

        def recompute(reason: str) -> bool:
            log.info("proxy recalculé depuis le média final : %s", reason,
                     extra={"event": "proxy_recomputed", "asset_id": str(asset.id), "recording_id": str(rid), "reason": reason})
            for path in (dst, os.path.join(work, "live.mp4")):
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
            return False

        segments = list(rec.live_segments or [])
        if rec.live_status != "complete":
            return recompute(f"proxy en direct {rec.live_status or 'absent'}" + (f" ({rec.live_error})" if rec.live_error else ""))
        if not segments:
            return recompute("proxy en direct sans segment")
        joined = os.path.join(work, "live.mp4")
        try:
            # init + segments = MP4 fragmenté. Chaque objet est téléchargé dans son propre fichier puis ajouté :
            # le téléchargement S3 (s3transfer) écrit à la position de chaque morceau DANS L'OBJET (seek), il ne
            # peut donc pas écrire plusieurs objets à la suite dans un même fichier (constaté en production).
            part = os.path.join(work, "live.part")
            with open(joined, "wb") as f:
                for key in [live.init_key(rid), *[live.segment_key(rid, i) for i in range(len(segments))]]:
                    with open(part, "wb") as p:
                        self.storage.download(key, p)
                    with open(part, "rb") as p:
                        shutil.copyfileobj(p, f)
            os.remove(part)
            self._ff("proxy_reuse", ["-i", joined, "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                                     "-movflags", "+faststart", "-write_tmcd", "0", "-f", "mp4", dst], self.timeout)
            if not _non_empty(dst):
                raise PermanentError("réassemblage vide")
            self._proxy_dimensions(dst, asset.duration_seconds)       # lisible, complet (durée de la source)
        except (PermanentError, FFmpegError, FFmpegTimeout, LauncherError, OSError) as exc:
            return recompute(f"proxy en direct inutilisable : {' '.join(str(exc).split())[:300]}")
        except Exception as exc:                               # stockage objet injoignable…
            return recompute(f"segments du proxy en direct illisibles : {type(exc).__name__}")
        finally:
            try:
                os.remove(joined)
            except FileNotFoundError:
                pass
        total = sum(segments)
        self._set_encoder(deriv_id, {"mode": "live", "label": "proxy en direct réutilisé (sans réencodage)",
                                     "reason": f"{len(segments)} segments, {total:.1f} s, validés (lisible, durée de la source)"})
        log.info("proxy en direct réutilisé : aucun second encodage",
                 extra={"event": "proxy_reused_from_live", "asset_id": str(asset.id), "recording_id": str(rid),
                        "segments": len(segments), "duration_seconds": round(total, 1)})
        metrics.FFMPEG_JOBS.labels("proxy_reuse", "reused").inc()
        return True

    # --- Proxy en cours de création (ingest en direct) -----------------------------------------------
    def process_live(self, recording_id: str) -> None:
        """Suit l'enregistrement pendant la réception et publie les segments HLS au fur et à mesure.
        Démarré après la fin de la réception (file saturée) : abandonné, le proxy définitif suffit."""
        rid = uuid.UUID(recording_id)
        with self.session_factory() as db:
            r = db.get(IngestRecording, rid)
            if r is None or r.live_status not in live.ACTIVE:
                return
            if r.status != "receiving":
                resumed = r.live_status == "live"
                r.live_status = "failed" if resumed else "skipped"
                r.live_error = ("proxy en direct interrompu (redémarrage du service)" if resumed else
                                "réception terminée avant qu'une place FFmpeg se libère : le proxy sera disponible "
                                "après l'enregistrement")
                db.commit()
                return
            local_path = r.local_path
            restarted = r.live_status == "live" or bool(r.live_segments)
            r.live_status, r.live_error, r.live_segments = "live", None, []
            db.commit()
        if restarted:                    # relance après un arrêt du service : segments de l'essai précédent retirés
            live.clear_objects(self.storage, rid)
        # L'enregistreur analyse le flux avant d'écrire ses premiers octets : FFmpeg ne démarre qu'une fois des
        # données reçues (sinon il échouerait sur un fichier vide). Compteur lu en base : valable aussi quand
        # le fichier n'est visible que du conteneur du job.
        if not self._wait_first_bytes(rid):
            return
        if getattr(self.ffmpeg, "input_root", None):          # conteneur dédié : enregistrement monté sur /input
            src, extra = f"{self.ffmpeg.input_root}/{os.path.basename(local_path)}", {"input_dir": str(rid)}
        else:
            src, extra = local_path, {}
        published: dict = {"init": False, "durations": []}
        error = None
        with self.workspace() as work:
            done = threading.Event()

            def publisher() -> None:
                while not done.wait(self.live_poll_seconds):
                    try:
                        self._publish_live(rid, work, published)
                    except Exception:
                        log.warning("segments du proxy en direct non publiés (stockage objet injoignable) : nouvel essai", exc_info=True, extra={"event": "live_segments_not_published"})
            thread = threading.Thread(target=publisher, name=f"live-{rid}", daemon=True)
            thread.start()
            try:
                self._run_live(rid, src, work, published, extra)
            except Exception as exc:                          # FFmpeg, lanceur, délai : ce qui est publié reste lisible
                error = str(exc)[:500] or type(exc).__name__
            finally:
                done.set()
                thread.join(30)
            try:
                self._publish_live(rid, work, published)
            except Exception as exc:
                error = error or f"publication des derniers segments impossible : {exc}"
        if error is None and not published["durations"]:
            error = "aucun segment produit (flux sans vidéo lisible ?)"
        if error is None:
            with self.session_factory() as db:
                r = db.get(IngestRecording, rid)
                if r is not None and r.status == "receiving":   # FFmpeg arrêté sur silence, réception toujours ouverte
                    error = (f"aucune donnée reçue pendant {self.live_idle_seconds} s : proxy en direct arrêté "
                             "(l'enregistrement continue, le proxy définitif suivra)")
        self._live_state(rid, "failed" if error else "complete", error)
        log.info("proxy en direct de %s terminé (%d segments)", rid, len(published["durations"]),
                 extra={"recording_id": str(rid), "error": error})

    def _run_live(self, rid: uuid.UUID, src: str, work: str, published: dict, extra: dict) -> None:
        """Job FFmpeg du proxy en direct : NVENC si le GPU NVIDIA est réellement utilisable (le CPU du nœud de l'ingest
        reste aux vignettes, proxys et formes d'onde), sinon mode actuel (libx264). Tout sur la carte d'abord, puis le
        décodage par le processeur si elle ne lit pas ce flux. Un échec de NVENC AVANT le premier
        segment (GPU refusé au démarrage) est consigné et le job relancé aussitôt en mode actuel ; après, les segments
        publiés restent lisibles et le proxy définitif est calculé à la fin de l'enregistrement, comme d'habitude."""
        status = self.nvenc.status()
        if not status.available:
            self._ff("live", live.live_args(src, work, self.profile, self.live_idle_seconds), self.live_timeout, **extra)
            return
        for cuda in (True, False):
            try:
                self._ff("live", live.live_args(src, work, self.profile, self.live_idle_seconds, nvenc=True, cuda=cuda),
                         self.live_timeout, gpu=True, **extra)
                return
            except FFmpegError as exc:
                if published["durations"] or os.path.exists(os.path.join(work, live.PLAYLIST)):
                    raise                                      # segments déjà produits : pas de second départ
                message = " ".join(str(exc).split())[:400]
            for name in os.listdir(work):                      # rien de partiel ne reste de l'essai précédent
                path = os.path.join(work, name)
                if os.path.isfile(path):
                    os.remove(path)
            if cuda:                                           # flux que la carte ne décode pas (4:2:2…) : NVENC reste utilisable
                log.info("proxy en direct : flux non décodé par la carte, décodage par le processeur",
                         extra={"event": "nvdec_fallback", "recording_id": str(rid), "error": message})
                metrics.FFMPEG_JOBS.labels("live_nvdec_fallback", "fallback").inc()
        log.warning("NVENC en échec au démarrage du proxy en direct, relance en mode actuel (sans NVIDIA)",
                    extra={"event": "nvenc_fallback", "recording_id": str(rid), "error": message})
        self.nvenc.invalidate(message)
        metrics.FFMPEG_JOBS.labels("live_nvenc_fallback", "fallback").inc()
        self._ff("live", live.live_args(src, work, self.profile, self.live_idle_seconds), self.live_timeout, **extra)

    def _wait_first_bytes(self, rid: uuid.UUID) -> bool:
        deadline = time.monotonic() + self.live_start_timeout
        while True:
            with self.session_factory() as db:
                r = db.get(IngestRecording, rid)
                if r is None:
                    return False
                if r.bytes_received >= live.MIN_START_BYTES:
                    return True
                if r.status != "receiving" or time.monotonic() > deadline:
                    r.live_status = "skipped" if r.status != "receiving" else "failed"
                    r.live_error = ("réception terminée avant les premières données" if r.status != "receiving"
                                    else "aucune donnée reçue : proxy en direct abandonné")
                    db.commit()
                    return False
            time.sleep(min(0.5, self.live_poll_seconds))

    def _publish_live(self, rid: uuid.UUID, work: str, published: dict) -> None:
        """Envoie au stockage objet les segments terminés pas encore publiés, dans l'ordre, puis enregistre
        leurs durées (la liste servie au navigateur ne contient que des segments complets et envoyés)."""
        playlist = os.path.join(work, live.PLAYLIST)
        if not os.path.exists(playlist):
            return
        with open(playlist, encoding="utf-8", errors="replace") as f:
            ready = live.parse_ffmpeg_playlist(f.read())
        new = ready[len(published["durations"]):]
        if not new:
            return
        if not published["init"]:
            with open(os.path.join(work, live.INIT), "rb") as f:
                self.storage.put(live.init_key(rid), f, "video/mp4")
            published["init"] = True
        for index, duration in new:
            path = os.path.join(work, f"seg_{index:05d}.m4s")
            with open(path, "rb") as f:
                self.storage.put(live.segment_key(rid, index), f, "video/iso.segment")
            published["durations"].append(round(duration, 3))
            metrics.LIVE_SEGMENTS.inc()
            try:
                os.remove(path)                               # disque du job borné : segment envoyé
            except OSError:
                pass
        with self.session_factory() as db:
            db.execute(update(IngestRecording).where(IngestRecording.id == rid)
                       .values(live_segments=list(published["durations"])))
            db.commit()

    def _live_state(self, rid, status: str, error: str | None) -> None:
        try:
            with self.session_factory() as db:
                r = db.get(IngestRecording, uuid.UUID(str(rid)))
                if r is None and status in ("complete", "failed"):       # enregistrement supprimé pendant le direct : rien à garder
                    live.clear_objects(self.storage, uuid.UUID(str(rid)))
                if r is not None and r.live_status != "replaced":
                    r.live_status, r.live_error = status, error
                    # Enregistrement court : le proxy définitif peut être prêt avant la fin du job live.
                    if status in ("complete", "failed") and r.asset_id and db.scalar(
                            select(Derivative.id).where(Derivative.asset_id == r.asset_id,
                                                        Derivative.kind == DerivativeKind.PROXY,
                                                        Derivative.status == DerivativeStatus.READY)):
                        tams.release_live(db, self.storage, r)
                    db.commit()
        except Exception:
            log.exception("état du proxy en direct non enregistré (PostgreSQL injoignable)", extra={"event": "live_state_not_saved", "action": "si le message se répète : vérifier le service PostgreSQL"})

    def _drop_live_proxy(self, db: Session, asset_id: uuid.UUID) -> None:
        """Proxy définitif prêt : les segments provisoires de l'ingest en direct sont supprimés."""
        try:
            for r in db.scalars(select(IngestRecording).where(IngestRecording.asset_id == asset_id,
                                                              IngestRecording.live_status.in_(("complete", "failed")))):
                tams.release_live(db, self.storage, r)
            db.commit()
        except Exception:
            log.warning("segments du proxy en direct non supprimés du stockage objet (orphelins)", exc_info=True, extra={"event": "live_segments_orphan"})

    def _drop_old(self, old_key: str | None, old_uses_original: bool, new_key: str, replaced_by_original: bool = False) -> None:
        """Ancien fichier pivot devenu inutile (autre extension, ou l'original sert désormais de pivot) : supprimé
        après l'enregistrement du nouveau. Jamais un original (clé hors de « derivatives/ »)."""
        if old_key and not old_uses_original and (old_key != new_key or replaced_by_original) and old_key.startswith("derivatives/"):
            try:
                self.storage.delete(old_key)
            except Exception:
                log.warning("ancien fichier pivot non supprimé du stockage objet (orphelin)", extra={"event": "pivot_file_orphan", "action": "supprimer l'objet indiqué dans « key » du stockage objet si l'espace est nécessaire", "key": old_key})

    def _render(self, kind: DerivativeKind, src: str, dst: str, media_kind: str, duration: float | None,
                deriv_id: uuid.UUID | None = None) -> None:
        if kind is DerivativeKind.PROXY:
            self._render_proxy(src, dst, duration, deriv_id)
        else:
            clip = getattr(self._job, "clip", None)
            # Frame représentative : 10 % de la durée d'une vidéo ; repli sur la 1re image si rien n'est sorti.
            # Le saut peut échouer (FFmpeg en erreur, ou rien en sortie) : flux sans image clé après le début,
            # fréquent pour un MPEG-TS reçu en direct. La 1re image sert alors de vignette.
            seek = duration * 0.1 if media_kind == "video" and duration else None
            if clip and seek is not None:
                seek += clip[0]
            if seek:
                try:
                    self._ff("thumbnail", thumbnail_args(src, dst, self.profile, seek), self.timeout)
                except FFmpegError as exc:
                    log.info("vignette : saut à %.1f s impossible, repli sur la première image", seek,
                             extra={"error": str(exc)[:200]})
            if not _non_empty(dst):
                self._ff("thumbnail", thumbnail_args(src, dst, self.profile, clip[0] if clip else None), self.timeout)
        if not _non_empty(dst):
            raise PermanentError("FFmpeg n'a produit aucune sortie")
        if kind is not DerivativeKind.PROXY and os.path.getsize(dst) >= self.profile.max_output_bytes:
            raise PermanentError(f"vignette tronquée : limite MAX_DERIVATIVE_BYTES ({self.profile.max_output_bytes}) atteinte")

    def _render_waveform(self, asset: Asset, proxy_key: str, work: str, dst: str) -> None:
        """Crêtes audio du proxy (JSON). Sans piste son : forme d'onde vide (0 canal), prête, jamais réessayée."""
        streams = (asset.media_metadata or {}).get("streams") or []
        duration = asset.duration_seconds
        bucket = waveform_bucket(duration)
        data = {"v": 1, "bucket": bucket, "duration": duration, "channels": 0, "floor_db": WAVEFORM_FLOOR_DB, "peaks": []}
        if any(st.get("codec_type") == "audio" for st in streams):
            src = os.path.join(work, "proxy.mp4")
            with open(src, "wb") as f:
                self.storage.download(proxy_key, f)
            out = os.path.join(work, "peaks.txt")
            self._ff("waveform", waveform_args(src, out, bucket), self.long_timeout, idle_timeout=self.idle_timeout)
            if not _non_empty(out):
                raise PermanentError("FFmpeg n'a mesuré aucune crête audio")
            with open(out, encoding="utf-8", errors="replace") as f:
                data = parse_waveform(f.read(), bucket, duration)
        with open(dst, "w", encoding="utf-8") as f:
            json.dump(data, f, separators=(",", ":"))

    def _proxy_profile(self, dst: str) -> Profile:
        """Pas de taille fixe pour un proxy (une vidéo longue donne un gros proxy) : seul plafond, l'espace libre du
        dossier de travail moins PROXY_MIN_FREE_BYTES, pour ne jamais remplir le disque du serveur."""
        free = self.free_bytes(os.path.dirname(dst) or ".")
        room = free - self.proxy_min_free_bytes
        if room <= 0 and self.source_cache is not None:
            room = self.source_cache.release(2 * self.proxy_min_free_bytes) - self.proxy_min_free_bytes
        if room <= 0:
            raise PermanentError(f"espace disque insuffisant pour produire le proxy : {free / 1024 ** 3:.1f} Go libres, "
                                 f"réserve de {self.proxy_min_free_bytes / 1024 ** 3:.1f} Go (PROXY_MIN_FREE_BYTES) ; "
                                 "libérer de l'espace sur le serveur puis relancer le job")
        return replace(self.profile, proxy_max_bytes=room)

    def _render_proxy(self, src: str, dst: str, duration: float | None, deriv_id: uuid.UUID | None) -> dict:
        """Proxy H.264 : NVENC si le GPU NVIDIA est réellement utilisable, sinon mode actuel (libx264). Un échec de
        NVENC (démarrage, traitement, sortie invalide) est consigné, le fichier partiel supprimé et le proxy refait
        entièrement en mode actuel, puis vérifié comme d'habitude. Mode enregistré dans le job (`encoder`)."""
        profile = self._proxy_profile(dst)
        peaks = self._peaks_for(src)
        loud = getattr(self._job, "loudness", None)
        status = self.nvenc.status()
        fallback = None
        if status.available:
            info = encoder_info("nvenc", status.reason)
            self._set_encoder(deriv_id, info)
            # Décodage sur GPU (NVDEC, et filtres CUDA pour une source 8 bits 4:2:0) si la source s'y prête ; un échec
            # est repris avec NVENC et le décodage CPU (mode précédent), sans désactiver le GPU.
            mode = self._gpu_decode_mode(src)
            if mode:
                try:
                    progress = self._progress_writer(deriv_id) if deriv_id and duration else None
                    self._ff("proxy", proxy_args(src, dst, profile, nvenc=True, gpu=mode, peaks=peaks, loudness=loud), self.long_timeout,
                             on_progress=progress, duration=duration, idle_timeout=self.idle_timeout, gpu=True)
                    if not _non_empty(dst):
                        raise PermanentError("décodage GPU : aucune sortie")
                    self._check_proxy_room(dst, profile)
                    self._proxy_dimensions(dst, duration)
                    from mam.transcoder import gpu
                    info = {**info, "label": gpu.LABELS[mode]}
                    self._set_encoder(deriv_id, info)
                    return info
                except (ProxyDiskFull, LauncherError):
                    raise
                except (FFmpegError, FFmpegTimeout, PermanentError) as exc:
                    log.warning("décodage GPU en échec pour un proxy : nouvel essai avec décodage CPU et NVENC",
                                extra={"event": "nvdec_fallback", "mode": mode, "error": " ".join(str(exc).split())[:400]})
                    metrics.FFMPEG_JOBS.labels("proxy_nvdec_fallback", "fallback").inc()
                    try:
                        os.remove(dst)
                    except FileNotFoundError:
                        pass
            try:
                progress = self._progress_writer(deriv_id) if deriv_id and duration else None
                self._ff("proxy", proxy_args(src, dst, profile, nvenc=True, peaks=peaks, loudness=loud), self.long_timeout, on_progress=progress,
                         duration=duration, idle_timeout=self.idle_timeout, gpu=True)
                if not _non_empty(dst):
                    raise PermanentError("NVENC n'a produit aucune sortie")
                self._check_proxy_room(dst, profile)
                self._proxy_dimensions(dst, duration)                  # sortie complète et lisible, sinon bascule
                return info
            except (ProxyDiskFull, LauncherError):
                # Lanceur injoignable ou saturé : passager, sans rapport avec NVENC (constaté : « Connection reset by
                # peer » prise pour un échec NVENC, qui désactivait le GPU). La tâche est retentée telle quelle.
                raise
            except (FFmpegError, FFmpegTimeout, PermanentError) as exc:
                message = " ".join(str(exc).split())[:400]
                log.warning("NVENC en échec, bascule vers le mode actuel (sans NVIDIA)",
                            extra={"event": "nvenc_fallback", "error": message})
                self.nvenc.invalidate(message)
                metrics.FFMPEG_JOBS.labels("proxy_nvenc_fallback", "fallback").inc()
                try:
                    os.remove(dst)                                     # jamais de fichier partiel conservé
                except FileNotFoundError:
                    pass
                fallback = f"NVENC a échoué ({message}) : proxy refait entièrement en mode actuel, puis vérifié"
        info = encoder_info("cpu", status.reason, fallback)
        self._set_encoder(deriv_id, info)
        progress = self._progress_writer(deriv_id) if deriv_id and duration else None
        self._ff("proxy", proxy_args(src, dst, profile, peaks=peaks, loudness=loud), self.long_timeout, on_progress=progress, duration=duration,
                 idle_timeout=self.idle_timeout)
        self._check_proxy_room(dst, profile)
        return info

    def _source_duration(self, src: str) -> float | None:
        """Durée (s) du fichier source d'après ffprobe ; None si illisible ou inconnue."""
        try:
            d = float(((self.probe(src, self.timeout) or {}).get("format") or {}).get("duration") or 0)
        except Exception:
            return None
        return d if d > 0 else None

    def _gpu_decode_mode(self, src: str) -> str | None:
        """« full », « decode » ou None (mam.transcoder.gpu) d'après ffprobe de la source ; None si illisible."""
        from mam.transcoder import gpu
        try:
            info = self.probe(src, self.timeout)
        except Exception:
            return None
        return gpu.nvdec_mode(info) if gpu.worth_it(info) else None

    def _check_proxy_room(self, dst: str, profile: Profile) -> None:
        """FFmpeg s'arrête sans erreur au plafond -fs : un proxy qui l'atteint est tronqué faute d'espace disque."""
        if profile.proxy_max_bytes and _non_empty(dst) and os.path.getsize(dst) >= profile.proxy_max_bytes:
            try:
                os.remove(dst)
            except FileNotFoundError:
                pass
            raise ProxyDiskFull(f"proxy interrompu : espace disque du serveur presque plein ({profile.proxy_max_bytes / 1024 ** 3:.1f} Go "
                                f"utilisables, réserve de {self.proxy_min_free_bytes / 1024 ** 3:.1f} Go) ; libérer de l'espace "
                                "puis relancer le job")

    def _set_encoder(self, deriv_id: uuid.UUID | None, info: dict | None) -> None:
        """Mode d'encodage visible dans le job dès le début (UPDATE direct : conservé même si le job échoue)."""
        if deriv_id is None:
            return
        with self.session_factory() as db:
            db.execute(update(Derivative).where(Derivative.id == deriv_id).values(encoder=info))
            db.commit()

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

    def _proxy_dimensions(self, path: str, expected_duration: float | None = None) -> tuple[int | None, int | None]:
        """Le proxy n'est déclaré prêt (lisible) que si le fichier et son conteneur le permettent dans un navigateur,
        et qu'il couvre toute la durée de la source (intégrité : pas de fichier tronqué)."""
        try:
            info = self.probe(path, self.timeout)
        except ProbeError as exc:
            raise PermanentError(f"proxy illisible : {exc}") from exc
        problem = web_playback_problem(info, path)
        if problem:
            raise PermanentError(f"proxy non lisible dans un navigateur : {problem}")
        try:
            got = float((info.get("format") or {}).get("duration") or 0)
        except ValueError:
            got = 0
        if expected_duration and got and abs(got - expected_duration) > max(1.0, expected_duration * 0.02):
            raise PermanentError(f"proxy incomplet : {got:.1f} s au lieu de {expected_duration:.1f} s")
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

    def _asset_deleted(self, asset_id: str) -> bool:
        """Vrai seulement si la base répond que le média n'existe plus (base injoignable : on ne sait pas, donc faux)."""
        try:
            with self.session_factory() as db:
                return db.scalar(select(Asset.id).where(Asset.id == uuid.UUID(asset_id))) is None
        except Exception:
            return False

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
        except StaleDataError:                           # média supprimé à l'instant : plus de statut à enregistrer
            log.info("statut du dérivé non enregistré : média supprimé entre-temps",
                     extra={"event": "derivative_task_skipped", "asset_id": task.asset_id, "kind": task.type})
        except Exception:
            log.exception("statut du dérivé %s du média %s non enregistré (erreur de base de données) : le rattrapage le reprendra", task.type, task.asset_id, extra={"event": "derivative_status_not_saved", "action": "si le message se répète : vérifier le service PostgreSQL"})


def _non_empty(path: str) -> bool:
    return os.path.exists(path) and os.path.getsize(path) > 0


def main() -> None:
    configure_logging("transcoder")
    metrics.start_metrics_server("transcoder")
    tracing.setup_tracing("transcoder", engine=_engine())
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
        transcoder, slots, threads = _local_mode(s, queue, profile)
    transcoder.slots = slots
    stop = threading.Event()                              # commun : à l'arrêt, plus aucun travail n'est pris
    threading.Thread(target=_exit_in_time, args=(stop, slots), name="shutdown", daemon=True).start()
    if transcoder.nvenc is not None:
        transcoder.nvenc.check_at_startup()
    send_gpu = _start_senders(s, queue, slots, stop)
    ffmpeg, docker = transcoder.ffmpeg, s.ffmpeg_runner == "docker"
    accel.start_refresh(queue.r, [
        partial(send_gpu.refresh, partial(ffmpeg.opencl_status, refresh=True) if docker else None),
        *([partial(transcoder.nvenc.refresh, partial(ffmpeg.nvenc_status, refresh=True) if docker else None)]
          if transcoder.nvenc is not None else [])], stop)
    if docker and os.environ.get("METRICS_PORT"):         # usage de la carte, pour Grafana
        threading.Thread(target=accel.watch_gpu, args=(ffmpeg.gpu_usage, s.mam_node or "local", stop), name="gpu-usage", daemon=True).start()
    _start_workflow_media(s, transcoder, slots, stop)
    # Proxys en direct : seulement là où l'enregistrement en cours est lisible (nœud de l'ingest) ; ailleurs, la file
    # « derive-live » n'est jamais lue (sinon un job prendrait un enregistrement absent de ce nœud).
    run_workers(queue, QUEUE, transcoder.handle, concurrency=threads, slots=slots, stop=stop,
                live_queue=live.LIVE_QUEUE if s.transcoder_live else None,
                healthy=lambda: database_up(get_session) and services_up(None, get_storage()))
    hand_over(slots)


SHUTDOWN_SECONDS = 105            # sous le délai d'arrêt des conteneurs (stop_grace_period : 120 s), avant SIGKILL


def hand_over(slots=None) -> None:
    """Fin du service : travaux des workflows, envois et places FFmpeg rendus, repris aussitôt par le prochain."""
    from mam import send
    from mam.workflows import media
    for what, give_back in (("travaux des workflows", lambda: media.hand_over(get_session)),
                            ("envois", lambda: send.hand_over(get_session)),
                            ("places FFmpeg", slots.release_all if slots is not None else lambda: 0)):
        try:
            give_back()
        except Exception:                                # base ou Redis injoignable : reprise par les délais habituels
            log.warning("arrêt : %s non rendus, repris dans 3 min au plus", what, exc_info=True,
                        extra={"event": "hand_over_failed"})


def _exit_in_time(stop: threading.Event, slots, delay: float = SHUTDOWN_SECONDS, leave=os._exit) -> None:
    """Un long proxy en cours retient l'arrêt jusqu'à SIGKILL : tout est rendu juste avant, puis le service se termine
    (la tâche coupée est reprise par la file, comme après SIGKILL)."""
    stop.wait()
    time.sleep(delay)
    hand_over(slots)
    leave(0)


def _start_senders(s, queue, slots, stop) -> NvencDetector:
    """Envois « Send to » au profil PAD vers les stockages de playout : fils dédiés (SEND_CONCURRENCY). Chaque job
    FFmpeg/bmx d'un envoi prend une place de la même limite globale ; la copie de la source n'en prend pas.
    Conteneurs dédiés (FFMPEG_RUNNER=docker) : le dossier temporaire de l'envoi sur le stockage est monté sur /output."""
    from mam.send import LauncherTools, LocalTools, Sender
    from mam.transcoder import opencl
    off = "analyse GPU désactivée (FFMPEG_OPENCL=off) : CPU"
    if s.ffmpeg_runner == "docker":
        from mam.transcoder.remote import LauncherRunner
        runner = LauncherRunner(s.launcher_url, s.launcher_token, s.ffmpeg_work_root)
        tools = LauncherTools(runner, s.storage_mount_root)
        # Essai OpenCL réel dans un conteneur de job muni du GPU (le transcoder n'y a pas accès).
        gpu = NvencDetector(runner.opencl_status, ttl=s.ffmpeg_opencl_check_seconds, mode=s.ffmpeg_opencl,
                            name="OpenCL", off_reason=off, on_status=accel.publisher(queue.r, "opencl"))
        try:
            threads = qc_threads(runner.capacity().get("container_cpus"), s.ffmpeg_threads)
        except Exception:
            threads = s.ffmpeg_threads
    else:
        tools = LocalTools(s.bmx_bin_dir)
        gpu = NvencDetector(opencl.detect_local, ttl=s.ffmpeg_opencl_check_seconds, mode=s.ffmpeg_opencl,
                            name="OpenCL", off_reason=off, on_status=accel.publisher(queue.r, "opencl"))
        threads = s.ffmpeg_threads
    # Première vérification au démarrage (affichée dans l'interface), sans retarder le service.
    gpu.check_at_startup()
    for i in range(max(1, s.send_concurrency)):
        sender = Sender(get_session, get_storage(), queue, s.storage_mount_root, tools=tools, slots=slots,
                        qc_fps=s.pad_qc_fps, timeout=s.ffmpeg_max_job_seconds, idle_timeout=s.ffmpeg_idle_timeout_seconds,
                        pivot_threads=s.ffmpeg_threads, pivot_max_bytes=s.pivot_max_bytes, opencl=gpu, qc_threads=threads)
        threading.Thread(target=sender.run_forever, args=(stop,), name=f"send-{i}", daemon=True).start()
    return gpu


def _start_workflow_media(s, transcoder, slots, stop) -> None:
    """Travaux média des workflows (mam.workflows.media) : mêmes FFmpeg (conteneurs dédiés ou local), dossier de travail,
    détection NVENC et limite globale que les dérivés ; écriture sur les stockages SMB/NFS montés (dépôt, purge)."""
    from mam.workflows.media import LIGHT_KINDS, TRANSFER_KINDS, MediaRunner
    # Scripts : seulement en conteneurs dédiés (lanceur) ; en mode local, aucune isolation possible → refusés.
    script_runner = getattr(transcoder.ffmpeg, "run_script", None) if s.ffmpeg_runner == "docker" else None
    from mam.workflows.media import MediaWatchdog
    # Transcription Whisper sur GPU : essai CUDA réel du lanceur (conteneurs dédiés seulement), sinon CPU.
    whisper_gpu = None
    if script_runner is not None and hasattr(transcoder.ffmpeg, "cuda_status"):
        from mam.transcoder.nvenc import NvencDetector
        whisper_gpu = NvencDetector(transcoder.ffmpeg.cuda_status, ttl=s.ffmpeg_whisper_gpu_check_seconds,
                                    mode=s.ffmpeg_whisper_gpu, name="Whisper CUDA",
                                    off_reason="transcription sur GPU désactivée (FFMPEG_WHISPER_GPU=off) : CPU",
                                    on_status=accel.publisher(transcoder.queue.r, "cuda") if getattr(transcoder, "queue", None) else None)
        whisper_gpu.check_at_startup()
    # Filtres OpenCL des briques (conversion HDR → SDR) : essai OpenCL du lanceur (le même que l'analyse R 103).
    opencl = None
    if script_runner is not None and hasattr(transcoder.ffmpeg, "opencl_status"):
        from mam.transcoder.nvenc import NvencDetector
        opencl = NvencDetector(transcoder.ffmpeg.opencl_status, ttl=s.ffmpeg_opencl_check_seconds, mode=s.ffmpeg_opencl,
                               name="OpenCL", off_reason="filtres GPU OpenCL désactivés (FFMPEG_OPENCL=off) : CPU")
    concurrency = media_threads(s.workflow_media_concurrency, slots)
    cache = None
    if s.workflow_source_cache_gb and concurrency > 0:
        from mam.workflows.source_cache import SourceCache
        cache = SourceCache(s.ffmpeg_work_root if s.ffmpeg_runner == "docker" else tempfile.gettempdir(),
                            s.workflow_source_cache_gb * 1024 ** 3)
        transcoder.source_cache = cache

    def make_runner() -> MediaRunner:
        return MediaRunner(get_session, get_storage(), s.storage_mount_root, ffmpeg=transcoder.ffmpeg,
                           workspace=transcoder.workspace, slots=slots, nvenc=transcoder.nvenc, threads=s.ffmpeg_threads,
                           timeout=s.ffmpeg_max_job_seconds, idle_timeout=s.ffmpeg_idle_timeout_seconds,
                           script_runner=script_runner, whisper_gpu=whisper_gpu,
                           opencl=opencl, source_cache=cache)

    def start(name: str, kinds: tuple[str, ...] | None = None) -> None:
        runner = make_runner()
        threading.Thread(target=runner.run_forever, args=(stop,), kwargs={"kinds": kinds}, name=name, daemon=True).start()

    for i in range(concurrency):
        start(f"workflow-media-{i}")
    if concurrency > 0:
        start("workflow-media-light", LIGHT_KINDS)          # travaux sans FFmpeg : pas d'attente derrière les encodages
        start("workflow-media-transfer", TRANSFER_KINDS)    # archiver, restaurer, déposer, livrer
    # Chien de garde : reprend un travail figé même si tous les fils sont bloqués, et remplace le fil bloqué.
    dog = MediaWatchdog(get_session, lambda n: start(f"workflow-media-r{n}"))
    threading.Thread(target=dog.run_forever, args=(stop,), name="workflow-media-watchdog", daemon=True).start()
    # Déclencheurs « Watch folder » des workflows : dossiers SMB/NFS surveillés ici (le nœud media a les montages),
    # fichiers stables importés puis workflow lancé (un seul service à la fois par workflow : verrou PostgreSQL).
    if concurrency > 0:
        from mam.workflows.triggers import WatchFolders
        watch = WatchFolders(make_runner())
        threading.Thread(target=watch.run_forever, args=(stop,), name="workflow-watch", daemon=True).start()
        # Journaux de diffusion déposés par le playout (Paramètres) : lus ici, le nœud media a les montages.
        from mam.airlog import AirlogWatcher
        threading.Thread(target=AirlogWatcher(get_session, s.storage_mount_root).run_forever, args=(stop,), name="airlog", daemon=True).start()
        # Sauvegardes de la base (Paramètres) : ici aussi pour les montages ; une seule à la fois (mam.dbbackup).
        from mam.dbbackup import DbBackups
        backups = DbBackups(make_runner(), s.database_url, s.ffmpeg_work_root if s.ffmpeg_runner == "docker" else None,
                            local=s.db_backup_local and s.transcoder_live)
        threading.Thread(target=backups.run_forever, args=(stop,), name="db-backup", daemon=True).start()
        # Restauration : fichiers des stockages et destinations lus ici ; le reste aussi en Compose (sinon service db-backup).
        from mam import dbrestore
        from mam.queue import get_queue
        from mam.storage import get_s3_storage
        fetcher = dbrestore.Fetcher(get_queue().r, make_runner(), get_s3_storage(), backups.work_root)
        threading.Thread(target=dbrestore.run_forever, args=(fetcher, stop), name="db-restore-fetch", daemon=True).start()
        if s.db_backup_local and s.transcoder_live:
            restorer = dbrestore.Restorer(get_queue().r, get_session, s.database_url, get_s3_storage(), dbbackup_local_root())
            threading.Thread(target=dbrestore.run_forever, args=(restorer, stop), name="db-restore", daemon=True).start()


def media_threads(configured: int | None, slots) -> int:
    """Briques de workflow en même temps sur ce serveur : la valeur choisie, sinon autant que de places sur le processeur."""
    if configured is not None:
        return configured
    return max(2, getattr(slots, "cpu_places", None) or getattr(slots, "limit", 0) or 0)


def dbbackup_local_root() -> str | None:
    """Préparation d'une restauration sur le disque de la base (DB_PGSQL monté), sinon dossier temporaire du service."""
    from mam.dbbackup import LOCAL_ROOT
    return LOCAL_ROOT if os.path.ismount(LOCAL_ROOT) else None


def qc_threads(container_cpus, default: int) -> int:
    """Fils de décodage et de filtrage du contrôle PAD : CPU attribués à un conteneur FFmpeg (arrondis au-dessus),
    sinon FFMPEG_THREADS."""
    try:
        return max(1, math.ceil(float(container_cpus))) if container_cpus else max(1, int(default))
    except (TypeError, ValueError):
        return max(1, int(default))


def _engine():
    from mam.db import get_engine
    return get_engine()


def _pivot_kwargs(s) -> dict:
    return {"long_timeout": s.ffmpeg_max_job_seconds, "idle_timeout": s.ffmpeg_idle_timeout_seconds,
            "pivot_max_bytes": s.pivot_max_bytes,
            "pivot_min_free_bytes": s.pivot_min_free_bytes, "proxy_min_free_bytes": s.proxy_min_free_bytes,
            "live_timeout": s.ingest_max_duration_seconds + 600, "live_idle_seconds": s.live_proxy_idle_seconds}


def _local_mode(s, queue, profile, storage=None, session_factory=None):
    """FFmpeg dans ce processus (FFMPEG_RUNNER=local) : même limite globale qu'en conteneurs dédiés, partagée par tous les
    réplicas via Redis — réplicas × FFMPEG_CONCURRENCY ne dépasse jamais FFMPEG_MAX_CONTAINERS (24 au plus)."""
    from mam.ffmpeg_slots import SlotPool, effective_limit
    nvenc = NvencDetector(detect_local, ttl=s.ffmpeg_nvenc_check_seconds, mode=s.ffmpeg_nvenc,
                          on_status=accel.publisher(queue.r, "nvenc"))
    transcoder = Transcoder(session_factory or get_session, storage or get_storage(), queue, profile,
                            timeout=s.ffmpeg_timeout_seconds, nvenc=nvenc, **_pivot_kwargs(s))
    accel.publish_resources(queue.r, runner="local", container_cpus=None, qc_threads=s.ffmpeg_threads,
                            effective_limit=effective_limit(s.ffmpeg_max_jobs), host_cpus=os.cpu_count())
    return transcoder, SlotPool(queue.r, effective_limit(s.ffmpeg_max_jobs), live_limit=s.ffmpeg_live_max), s.ffmpeg_concurrency


def _docker_mode(s, queue, profile):
    """Un conteneur FFmpeg dédié par job, via le lanceur ; limite globale partagée dans Redis."""
    from mam.ffmpeg_slots import ABSOLUTE_MAX, CLUSTER_MAX, SlotPool
    from mam.transcoder.remote import LauncherRunner, start_sweeper
    runner = LauncherRunner(s.launcher_url, s.launcher_token, s.ffmpeg_work_root)
    start_sweeper(s.ffmpeg_work_root)
    old_launcher_until = time.monotonic() + 180
    while True:  # le lanceur calcule la limite effective (configuration, 24 au plus, ressources du serveur)
        try:
            capacity = runner.capacity()
            # Déploiement : le transcoder peut démarrer avant le nouveau lanceur ; l'ancien ne connaît pas les places
            # GPU (pas de « gpu_limit ») : nouvel essai pendant 3 min, sinon on continue sans places GPU.
            if "gpu_limit" not in capacity and time.monotonic() < old_launcher_until:
                log.info("lanceur FFmpeg sans places GPU (ancienne version ?) : nouvel essai dans 10 s",
                         extra={"event": "launcher_old_version"})
                time.sleep(10)
                continue
            # Réglage changé : l'ancien lanceur peut répondre encore quelques secondes avec les anciennes places.
            if outdated_capacity(capacity):
                if time.monotonic() < old_launcher_until:
                    log.info("lanceur FFmpeg pas encore redémarré avec les nouvelles places : nouvel essai dans 5 s",
                             extra={"event": "launcher_old_settings"})
                    time.sleep(5)
                    continue
                log.warning("le lanceur FFmpeg n'applique pas les places demandées (FFMPEG_MAX_CONTAINERS, FFMPEG_MAX_GPU_CONTAINERS) : les siennes sont utilisées",
                            extra={"event": "launcher_settings_mismatch", "action": "redémarrer ffmpeg-launcher, puis transcoder"})
            break
        except Exception as exc:
            log.warning("lanceur de conteneurs FFmpeg injoignable : aucun transcodage possible, nouvel essai dans 5 s (%s)", exc, extra={"event": "launcher_unreachable", "action": "vérifier le service ffmpeg-launcher"})
            time.sleep(5)
    cpu_limit = int(capacity["effective_limit"])
    # Places GPU du lanceur (jobs NVENC, peu de CPU) : autant de fils et de places en plus, seulement si NVENC est
    # réellement utilisable ; sinon ces fils prendraient des tâches CPU qui attendraient une place CPU du lanceur.
    gpu_places = gpu_slots(capacity, runner.nvenc_status if s.ffmpeg_nvenc != "off" else None)
    limit = min(ABSOLUTE_MAX, cpu_limit + gpu_places)
    log.info("jobs FFmpeg en conteneurs dédiés", extra={"event": "ffmpeg_runner_docker", "effective_limit": limit,
                                                        "cpu_limit": cpu_limit, "gpu_limit": gpu_places,
                                                        "capacity": capacity})
    # NVENC vérifié par le lanceur, dans un vrai conteneur de job muni du GPU (le transcoder n'y a pas accès).
    nvenc = NvencDetector(runner.nvenc_status, ttl=s.ffmpeg_nvenc_check_seconds, mode=s.ffmpeg_nvenc,
                          on_status=accel.publisher(queue.r, "nvenc"))
    transcoder = Transcoder(get_session, get_storage(), queue, profile, timeout=s.ffmpeg_timeout_seconds,
                            ffmpeg=runner, workspace=runner.workspace, work_root=s.ffmpeg_work_root, nvenc=nvenc,
                            **_pivot_kwargs(s))
    accel.publish_resources(queue.r, runner="docker", container_cpus=capacity.get("container_cpus"),
                            qc_threads=qc_threads(capacity.get("container_cpus"), s.ffmpeg_threads),
                            effective_limit=limit, host_cpus=capacity.get("host_cpus"))
    live_max = s.ffmpeg_live_max
    # Autant de fils que de places : chacun attend une place avant de prendre une tâche.
    if s.mam_node:
        # Plusieurs nœuds FFmpeg : FFMPEG_MAX_CONTAINERS vaut pour tout le cluster, les places GPU pour chaque nœud ; la
        # limite effective calculée par le lanceur de CE nœud (ses ressources) devient la limite du nœud.
        cluster = max(1, min(CLUSTER_MAX, int(capacity.get("configured") or cpu_limit) + gpu_places * s.ffmpeg_nodes))
        log.info("limite FFmpeg : %d pour le cluster, %d sur le nœud %s", cluster, limit, s.mam_node,
                 extra={"event": "ffmpeg_node_limit", "node": s.mam_node, "cluster_limit": cluster, "node_limit": limit})
        slots = SlotPool(queue.r, cluster, live_limit=live_max, node=s.mam_node, node_limit=limit)
        limit = min(limit, cluster)
    else:
        slots = SlotPool(queue.r, limit, live_limit=live_max)
    slots.cpu_places = cpu_limit
    return transcoder, slots, limit


def outdated_capacity(capacity: dict, env=os.environ) -> bool:
    """Le lanceur annonce-t-il d'autres places que celles de la configuration ? Variable absente ou illisible : non."""
    for name, key in (("FFMPEG_MAX_CONTAINERS", "configured"), ("FFMPEG_MAX_GPU_CONTAINERS", "gpu_configured")):
        wanted = (env.get(name) or "").strip()
        if wanted.isdigit() and capacity.get(key) is not None and int(wanted) != int(capacity[key]):
            return True
    return False


def gpu_slots(capacity: dict, nvenc_status=None) -> int:
    """Places GPU à ajouter aux places CPU : celles du lanceur, si NVENC y est réellement utilisable (essai réel) ;
    0 si le lanceur n'en a pas, si NVENC est désactivé ou si l'essai échoue (ou ne répond pas)."""
    places = int(capacity.get("gpu_limit") or 0)
    if places <= 0 or nvenc_status is None:
        return 0
    try:
        status = nvenc_status()
    except Exception:
        log.warning("places GPU non utilisées : essai NVENC du lanceur sans réponse", exc_info=True,
                    extra={"event": "ffmpeg_gpu_places_skipped"})
        return 0
    available = status.get("available") if isinstance(status, dict) else getattr(status, "available", False)
    return places if available else 0


if __name__ == "__main__":
    main()
