"""Service d'enregistrement des ingests (`python -m mam.ingest.recorder`).

- Un fil par source active : lance la commande d'écoute du connecteur (FFmpeg), attend l'émetteur,
  enregistre le flux tel quel dans INGEST_WORK_ROOT, publie l'avancement, puis se remet à l'écoute.
  SRT (REC / STOP, `listen_gated`) : l'émetteur reste connecté ; le flux n'est écrit qu'entre REC et STOP.
- La finalisation est séparée de la réception : envoi du fichier au stockage objet, création de l'asset
  dans le dossier cible, tâche d'indexation (les dérivés suivent comme pour un dépôt). Une saturation des
  workers FFmpeg ou du stockage ne bloque donc jamais la réception.
- Reprise sans doublon : l'identifiant de l'asset est réservé dès le début de la réception ; une
  finalisation relancée (panne, redémarrage, nouvelle tentative) réutilise cet identifiant.
- Garde-fous : durée et taille maximales par source, arrêt propre si l'espace disque libre descend sous
  INGEST_MIN_FREE_BYTES, nombre de sources borné par la plage de ports ouverte.

Une seule instance de ce service (les ports d'écoute ne se partagent pas).
"""
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterable
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam import live, metrics
from mam import object_quota
from mam.config import Settings, get_settings
from mam.ingest import CAPABILITIES_KEY, HEARTBEAT_KEY
from mam.ingest.connectors import get_connector, protocols
from mam.ingest import schedule as sched
from mam.ingest.gate import RecordingGate
from mam.models import Asset, Folder, IngestRecording, IngestSchedule, IngestSource
from mam.storages.files import external_key, is_mounted, mount_dir

log = logging.getLogger("mam.ingest")

FINALIZE_MAX_ATTEMPTS = 5
PROGRESS_WRITE_SECONDS = 2.0
REC_POLL_SECONDS = 0.5                 # REC / STOP : délai de prise en compte d'une demande
ERROR_BACKOFF_SECONDS = 10.0
UNAVAILABLE_BACKOFF_SECONDS = 60.0     # protocole indisponible (outil absent, non configuré) : nouvel essai



def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def mask(text: str, secrets: Iterable[str]) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "•••")
    return text


def slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()
    return s[:60] or "ingest"


# --- Processus ----------------------------------------------------------------------------------

def _load_prctl():
    try:
        import ctypes
        return ctypes.CDLL(None, use_errno=True).prctl
    except Exception:  # hors Linux
        return None


_PRCTL = _load_prctl()  # chargé à l'import : rien d'autre qu'un appel système entre fork et exec


_ALL_SIGNALS = set(signal.valid_signals())


def _die_with_parent() -> None:
    """Dans l'enfant, avant FFmpeg : signaux débloqués (le masque du fil appelant est hérité ; un SIGTERM bloqué
    rendrait l'arrêt normal inopérant), puis SIGKILL si le service meurt brutalement : aucun écouteur orphelin
    ne garde le port. SIGKILL et non SIGTERM : constaté sur FFmpeg 9, un écouteur SRT privé de son parent
    ignore SIGTERM. La réception interrompue est reprise au redémarrage (fichier .part, MPEG-TS lisible)."""
    signal.pthread_sigmask(signal.SIG_UNBLOCK, _ALL_SIGNALS)
    if _PRCTL is not None:
        _PRCTL(1, signal.SIGKILL)  # PR_SET_PDEATHSIG


class Process:
    """Processus FFmpeg : sortie `-progress` (stdout) et messages (stderr) lus ligne à ligne. Avec `feeder` (source
    locale, ex. MXL), une commande dont la sortie standard alimente FFmpeg ; ses messages s'ajoutent aux erreurs."""

    def __init__(self, args: list[str], feeder: list[str] | None = None, output_fd: int | None = None):
        """`output_fd` : extrémité d'écriture d'un tube transmise à FFmpeg (sortie « pipe:N ») ; le processus en
        devient propriétaire (fermée ici après le lancement : FFmpeg seul l'a encore, sa fin signale la fin du flux)."""
        self.feeder = None
        stdin = subprocess.DEVNULL
        if feeder:
            self.feeder = subprocess.Popen(feeder, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           preexec_fn=_die_with_parent)
            stdin = self.feeder.stdout
        self.p = subprocess.Popen(
            ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y", "-progress", "pipe:1", "-nostats", *args],
            stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
            preexec_fn=_die_with_parent, pass_fds=(output_fd,) if output_fd is not None else ())
        if output_fd is not None:
            os.close(output_fd)
        if self.feeder:
            self.feeder.stdout.close()          # FFmpeg seul lit la sortie de la source (fin de flux transmise)

    def feeder_stderr_lines(self) -> Iterable[str]:
        if self.feeder:
            for raw in self.feeder.stderr:
                yield raw.decode("utf-8", "replace")

    def stdout_lines(self) -> Iterable[str]:
        yield from self.p.stdout

    def stderr_lines(self) -> Iterable[str]:
        yield from self.p.stderr

    def wait(self) -> int:
        code = self.p.wait()
        self._stop_feeder()
        return code

    def _stop_feeder(self) -> None:
        f = self.feeder
        if f is not None and f.poll() is None:
            f.send_signal(signal.SIGINT)              # GStreamer « -e » : fin de flux propre
            try:
                f.wait(10)
            except subprocess.TimeoutExpired:
                f.kill()
                f.wait()

    def terminate(self) -> None:
        """Arrêt propre : la source locale reçoit une fin de flux (SIGINT, FFmpeg termine alors le fichier) ; FFmpeg
        reçoit SIGTERM s'il est encore là, puis SIGKILL s'il ne répond pas."""
        if self.feeder is not None and self.feeder.poll() is None:
            self._stop_feeder()
            try:
                self.p.wait(10)
            except subprocess.TimeoutExpired:
                pass
        if self.p.poll() is None:
            self.p.send_signal(signal.SIGTERM)
            try:
                self.p.wait(10)
            except subprocess.TimeoutExpired:
                self.p.kill()


def proc_alive(proc) -> bool:
    p = getattr(proc, "p", None)
    return p.poll() is None if p is not None else not getattr(proc, "done", False)


class SourceWorker(threading.Thread):
    """Écoute et enregistrement pour une source (une révision de sa configuration)."""

    def __init__(self, recorder: "Recorder", source: IngestSource):
        super().__init__(name=f"ingest-{source.name}", daemon=True)
        self.recorder = recorder
        self.source_id = source.id
        self.revision = source.revision
        self.stopping = threading.Event()
        self.stop_reason = "stopped"
        self.proc: Process | None = None
        self._lock = threading.Lock()

    def stop(self, reason: str = "stopped") -> None:
        self.stop_reason = reason
        self.stopping.set()
        with self._lock:
            proc = self.proc
        if proc:
            proc.terminate()

    def run(self) -> None:
        while not self.stopping.is_set():
            try:
                pause = self.listen_once()
            except Exception as exc:  # jamais de fil mort silencieusement
                log.exception("ingest : réception interrompue par une erreur inattendue ; la source se remet à l'écoute", extra={"event": "ingest_unexpected_error", "action": "consulter « error » ; signaler si l'erreur se répète", "source_id": str(self.source_id)})
                self.recorder.set_state(self.source_id, "error", f"erreur interne : {type(exc).__name__}")
                pause = ERROR_BACKOFF_SECONDS
            if pause:
                self.stopping.wait(pause)

    def listen_once(self) -> float:
        """Une écoute : attend un émetteur, enregistre jusqu'à la fin du flux. Retour : pause avant la suivante."""
        rec, s = self.recorder, self.recorder.settings
        # Réglages lus puis session fermée AVANT d'écouter (des heures en SRT) : sinon la transaction restait ouverte
        # sans activité, coupée par PostgreSQL au bout de 5 min (IdleInTransactionSessionTimeout), et l'écoute
        # s'arrêtait en erreur à sa fin.
        with rec.session() as db:
            source = db.get(IngestSource, self.source_id)
            if source is None or not source.enabled:
                return 0
            db.expunge(source)
        connector = get_connector(source.protocol)
        if connector.gated:
            return self.listen_gated(connector, source)
        name, folder_id, protocol = source.name, source.folder_id, source.protocol
        target = (source.storage_id, source.storage_subdir)
        max_seconds, max_bytes = source.max_duration_seconds, source.max_bytes
        port, config, secret = source.listen_port, dict(source.config or {}), source.secret
        free = rec.free_bytes()
        if free < s.ingest_min_free_bytes:
            rec.set_state(self.source_id, "error", f"espace disque insuffisant pour recevoir ({free // 1024 ** 2} Mo libres)")
            return 30.0
        recording_id = uuid.uuid4()
        # Un dossier par enregistrement : le job du proxy en direct le monte seul, en lecture seule.
        path = live.recording_file(s.ingest_work_root, recording_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        available, why = connector.availability()
        if not available:
            # Protocole indisponible dans ce service (ex. SDK MXL absent) : signalé, rien n'est simulé ; nouvel essai
            # dans une minute (capacités relues : installation ou configuration corrigée sans redémarrer la source).
            rec.set_state(self.source_id, "error", f"{connector.label} indisponible : {why}")
            return UNAVAILABLE_BACKOFF_SECONDS
        spec = connector.capture_args(port, config, secret, path, max_seconds, max_bytes)
        rec.set_state(self.source_id, "listening", None)
        with self._lock:
            if self.stopping.is_set():
                return 0
            self.proc = proc = (rec.process_factory(spec.args, feeder=spec.feeder) if spec.feeder
                                else rec.process_factory(spec.args))
        errors: deque[str] = deque(maxlen=8)

        def read_stderr():
            for line in proc.stderr_lines():
                line = mask(line.strip(), spec.secrets)
                if not line:
                    continue
                errors.append(line)
                hint = connector.diagnose(line)
                if hint:
                    rec.set_state(self.source_id, None, f"{hint} ({utcnow():%H:%M:%S} UTC)")
        reader = threading.Thread(target=read_stderr, daemon=True)
        reader.start()
        if spec.feeder and hasattr(proc, "feeder_stderr_lines"):
            def read_feeder():
                for line in proc.feeder_stderr_lines():
                    line = mask(line.strip(), spec.secrets)
                    if line:
                        errors.append(line)
                        hint = connector.diagnose(line)
                        if hint:
                            rec.set_state(self.source_id, None, f"{hint} ({utcnow():%H:%M:%S} UTC)")
            threading.Thread(target=read_feeder, daemon=True).start()
        # Source locale : rien reçu pendant `stall_seconds` après le début (écrivain arrêté) → fin d'enregistrement.
        growth = {"size": -1, "at": time.monotonic(), "stalled": False, "started": False}
        if spec.stall_seconds:
            def watchdog():
                while proc_alive(proc) and not self.stopping.is_set():
                    time.sleep(1)
                    if growth["started"] and time.monotonic() - growth["at"] > spec.stall_seconds:
                        growth["stalled"] = True
                        log.warning("ingest : le flux local ne produit plus rien, enregistrement terminé (partie reçue conservée)",
                                    extra={"event": "ingest_source_stalled", "source_id": str(self.source_id), "seconds": spec.stall_seconds})
                        proc.terminate()
                        return
            threading.Thread(target=watchdog, daemon=True).start()

        started = False
        values: dict[str, str] = {}
        last_write = 0.0
        disk_low = False
        for line in proc.stdout_lines():
            key, _, value = line.strip().partition("=")
            values[key] = value
            if key == "total_size":
                size_now = _int(value)
                if size_now != growth["size"]:
                    growth["size"], growth["at"] = size_now, time.monotonic()
            if key != "progress":
                continue
            growth["started"] = True
            if not started:                    # premier bloc d'avancement : un émetteur est connecté
                started = True
                rec.start_recording(recording_id, self.source_id, name, protocol, folder_id, path, target)
                rec.set_state(self.source_id, "receiving", None)
            now = time.monotonic()
            if now - last_write >= PROGRESS_WRITE_SECONDS or value == "end":
                last_write = now
                rec.update_progress(recording_id, _int(values.get("total_size")), _seconds(values.get("out_time_us")))
                if not disk_low and rec.free_bytes() < s.ingest_min_free_bytes:
                    disk_low = True
                    log.warning("ingest : enregistrement arrêté, espace disque insuffisant sur le serveur d'ingest (la partie reçue est conservée)",
                                extra={"event": "ingest_disk_full", "action": "libérer de l'espace disque sur le nœud d'ingest", "source_id": str(self.source_id)})
                    threading.Thread(target=proc.terminate, daemon=True).start()
        code = proc.wait()
        reader.join(5)
        with self._lock:
            self.proc = None
        if not started:
            if self.stopping.is_set():
                return 0
            detail = mask(errors[-1], spec.secrets) if errors else f"code {code}"
            rec.set_state(self.source_id, "error", f"écoute interrompue : {detail[:300]}")
            return ERROR_BACKOFF_SECONDS
        size, duration = _int(values.get("total_size")), _seconds(values.get("out_time_us"))
        if self.stopping.is_set():
            reason = self.stop_reason
        elif disk_low:
            reason = "disk_low"
        elif growth["stalled"]:
            reason = "sender_closed"
        elif duration is not None and duration >= max_seconds - 1:
            reason = "max_duration"
        elif max_bytes and size >= max_bytes * 0.98:
            reason = "max_bytes"
        elif code != 0:
            reason = "error"
        else:
            reason = "sender_closed"
        error = mask(errors[-1], spec.secrets)[:500] if code != 0 and errors and reason == "error" else None
        rec.end_recording(recording_id, size, duration, reason, error)
        rec.set_state(self.source_id, "listening" if not self.stopping.is_set() else "stopped", None)
        rec.wake_finalizer()
        return 0


    def listen_gated(self, connector, source: IngestSource) -> float:
        """Écoute permanente avec REC / STOP (SRT) : l'émetteur reste connecté (signal présent) ; le flux n'est écrit
        dans un fichier qu'entre REC et STOP (robinet, mam.ingest.gate). Pendant une même connexion, plusieurs
        enregistrements peuvent se succéder ; une limite de durée ou de taille termine l'enregistrement, qui
        repart aussitôt dans un nouveau fichier si REC est toujours armé. Retour : pause avant l'écoute suivante."""
        rec, s = self.recorder, self.recorder.settings
        name, folder_id, protocol = source.name, source.folder_id, source.protocol
        target = (source.storage_id, source.storage_subdir)
        max_seconds, max_bytes = source.max_duration_seconds, source.max_bytes
        port, config, secret = source.listen_port, dict(source.config or {}), source.secret
        available, why = connector.availability()
        if not available:
            rec.set_state(self.source_id, "error", f"{connector.label} indisponible : {why}")
            return UNAVAILABLE_BACKOFF_SECONDS
        read_fd, write_fd = os.pipe()
        spec = connector.listen_args(port, config, secret, f"pipe:{write_fd}")
        rec.set_state(self.source_id, "listening", None)
        with self._lock:
            if self.stopping.is_set():
                os.close(read_fd)
                os.close(write_fd)
                return 0
            self.proc = proc = rec.process_factory(spec.args, output_fd=write_fd, **({"feeder": spec.feeder} if spec.feeder else {}))
        gate = RecordingGate()
        errors: deque[str] = deque(maxlen=8)

        def pump():                     # flux reçu → robinet ; fin du tube = fin du flux (FFmpeg terminé)
            with os.fdopen(read_fd, "rb", buffering=0) as fh:
                while True:
                    data = fh.read(1 << 16)
                    if not data:
                        return
                    gate.feed(data)

        def read_stderr(lines=None):
            for line in lines or proc.stderr_lines():
                line = mask(line.strip(), spec.secrets)
                if not line:
                    continue
                errors.append(line)
                hint = connector.diagnose(line)
                if hint:
                    rec.set_state(self.source_id, None, f"{hint} ({utcnow():%H:%M:%S} UTC)")

        def drain_stdout():             # avancement de FFmpeg : lu pour ne jamais bloquer le processus
            for _ in proc.stdout_lines():
                pass
        pumper = threading.Thread(target=pump, name=f"ingest-pump-{name}", daemon=True)
        pumper.start()
        reader = threading.Thread(target=read_stderr, daemon=True)
        reader.start()
        if spec.feeder and hasattr(proc, "feeder_stderr_lines"):
            threading.Thread(target=read_stderr, args=(proc.feeder_stderr_lines(),), daemon=True).start()
        threading.Thread(target=drain_stdout, daemon=True).start()

        connected = False
        current: dict | None = None     # enregistrement en cours : {id, at}
        disk_blocked = False

        def begin(want: dict) -> None:
            nonlocal current
            recording_id = uuid.uuid4()
            path = live.recording_file(s.ingest_work_root, recording_id)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            gate.start(path)
            rec.start_recording(recording_id, self.source_id, name, protocol, want.get("folder_id") or folder_id, path, target,
                                schedule=want)
            rec.set_state(self.source_id, "receiving", None)
            current = {"id": recording_id, "at": 0.0, "key": want["key"]}

        def finish(reason: str, error: str | None = None) -> None:
            nonlocal current
            size, duration = gate.stop()
            rec.end_recording(current["id"], size, duration, reason, error)
            rec.wake_finalizer()
            current = None

        while pumper.is_alive():
            pumper.join(REC_POLL_SECONDS)
            if not pumper.is_alive():
                break
            if not connected and gate.received:
                connected = True                   # un émetteur envoie : signal présent
                rec.set_state(self.source_id, "connected", None)
            if not connected or self.stopping.is_set():
                continue
            want = rec.wanted(self.source_id)       # REC manuel ou créneau planifié en cours (None : rien)
            if current is not None and (want is None or want["key"] != current["key"]):
                # STOP, fin du créneau, ou passage d'un enregistrement à un autre (créneau qui commence pendant un
                # REC manuel, ou REC manuel encore armé à la fin d'un créneau) : un fichier par enregistrement.
                planned_end = current["key"][0] == "s" and not rec.skipped_now(self.source_id, current["key"])
                finish("schedule_end" if planned_end else "rec_stopped")
                if want is None:
                    gate.release()
                    rec.set_state(self.source_id, "connected", None)
                    continue
            if current is None:
                if want is None:
                    gate.release()
                    continue
                if rec.free_bytes() < s.ingest_min_free_bytes:
                    if not disk_blocked:
                        disk_blocked = True
                        rec.set_state(self.source_id, "connected", f"REC impossible : espace disque insuffisant ({rec.free_bytes() // 1024 ** 2} Mo libres)")
                    gate.release()
                    continue
                full = rec.objects_full() if target[0] is None else None   # versé au stockage objet (MinIO)
                if full:
                    if disk_blocked != full:
                        disk_blocked = full
                        rec.set_state(self.source_id, "connected", f"REC impossible : {full}")
                        log.warning("ingest : enregistrement non commencé, espace des médias plein", extra={
                            "event": "ingest_object_storage_full", "source_id": str(self.source_id),
                            "action": "supprimer des médias ou augmenter MINIO_MAX_SIZE"})
                    gate.release()
                    continue
                disk_blocked = False
                begin(want)
                continue
            size, duration = gate.stats()
            now = time.monotonic()
            if now - current["at"] >= PROGRESS_WRITE_SECONDS:
                current["at"] = now
                rec.update_progress(current["id"], size, duration)
            if duration is not None and duration >= max_seconds:
                finish("max_duration")             # REC toujours armé : un nouveau fichier commence au tour suivant
            elif max_bytes and size >= max_bytes:
                finish("max_bytes")
            elif rec.free_bytes() < s.ingest_min_free_bytes:
                log.warning("ingest : enregistrement arrêté, espace disque insuffisant sur le serveur d'ingest (la partie reçue est conservée)",
                            extra={"event": "ingest_disk_full", "action": "libérer de l'espace disque sur le nœud d'ingest", "source_id": str(self.source_id)})
                finish("disk_low")
        code = proc.wait()
        reader.join(5)
        with self._lock:
            self.proc = None
        if current is not None:
            reason = self.stop_reason if self.stopping.is_set() else ("error" if code != 0 and errors else "sender_closed")
            error = mask(errors[-1], spec.secrets)[:500] if reason == "error" else None
            finish(reason, error)
        if self.stopping.is_set():
            return 0
        if not connected and code != 0:
            detail = errors[-1] if errors else f"code {code}"
            if spec.feeder:                        # la cause vient du récepteur ; FFmpeg ne dit que « entrée vide »
                detail = next((hint for line in reversed(errors) if (hint := connector.diagnose(line))), detail)
            rec.set_state(self.source_id, "error", f"écoute interrompue : {mask(detail, spec.secrets)[:300]}")
            return ERROR_BACKOFF_SECONDS
        rec.set_state(self.source_id, "listening", None)
        return 0


def with_rec_mark(items: list | None) -> list:
    """Métadonnées du média enregistré, avec « Origine : REC » d'office (Ingest et MXL). Une ligne « Origine » saisie
    dans la planification est gardée : la mention prend alors le nom « Enregistrement »."""
    items = list(items or [])
    keys = {str(i.get("key", "")).strip().casefold() for i in items}
    key = next((k for k in ("Origine", "Enregistrement") if k.casefold() not in keys), None)
    return [{"key": key, "value": "REC"}, *items] if key else items


def _asset_title(r: IngestRecording, started: datetime) -> str:
    """Titre du média : celui de la planification (avec la date : une série reste lisible), sinon source et heure."""
    if r.title:
        return f"{r.title} — {started:%Y-%m-%d}"[:200]
    return f"{r.source_name} — {started:%Y-%m-%d %H:%M} UTC"


def _remove_recording_file(path: str) -> None:
    """Supprime le fichier reçu et son dossier d'enregistrement (s'il est vide). Un job de proxy en direct
    qui lit encore le fichier le garde ouvert : la suppression ne l'interrompt pas."""
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    if os.path.basename(path) == "stream.ts":            # dossier propre à l'enregistrement (jamais la racine)
        try:
            os.rmdir(os.path.dirname(path))
        except OSError:
            pass


def _int(value: str | None) -> int:
    try:
        return max(int(value or 0), 0)
    except ValueError:
        return 0


def _seconds(value: str | None) -> float | None:
    try:
        return max(int(value), 0) / 1_000_000 if value not in (None, "", "N/A") else None
    except ValueError:
        return None


# --- Service --------------------------------------------------------------------------------------

class Recorder:
    def __init__(self, session_factory: Callable[[], Session], storage, queue, settings: Settings | None = None,
                 process_factory: Callable[[list[str]], Process] = Process,
                 free_bytes: Callable[[], int] | None = None, require_mount: bool = True):
        self.session = session_factory
        self.storage = storage
        self.queue = queue
        self.settings = settings or get_settings()
        self.process_factory = process_factory
        self._free_bytes = free_bytes
        self.require_mount = require_mount
        self.workers: dict[uuid.UUID, SourceWorker] = {}
        self._caps: tuple[float, dict] | None = None
        self._finalize_wakeup = threading.Event()

    # État des sources -----------------------------------------------------------------------------
    def free_bytes(self) -> int:
        if self._free_bytes:
            return self._free_bytes()
        return shutil.disk_usage(self.settings.ingest_work_root).free

    def objects_full(self) -> str | None:
        """Raison du refus si l'espace des médias du stockage objet est plein (MINIO_MAX_SIZE), sinon None. Erreur de
        calcul (base injoignable) : jamais bloquant."""
        if not self.settings.minio_max_bytes:
            return None
        try:
            with self.session() as db:
                return object_quota.refusal(db, limit=self.settings.minio_max_bytes)
        except Exception:
            log.warning("ingest : espace des médias non vérifié (base injoignable)", exc_info=True,
                        extra={"event": "ingest_object_quota_unchecked"})
            return None

    def set_state(self, source_id: uuid.UUID, state: str | None, message: str | None) -> None:
        """state None : ne change que le message (diagnostic d'une tentative de connexion)."""
        with self.session() as db:
            source = db.get(IngestSource, source_id)
            if source is None:
                return
            if state is not None and (source.state != state or source.state_message != message):
                source.state, source.state_at = state, utcnow()
                source.state_message = message
            elif state is None:
                source.state_message = message
            source.heartbeat_at = utcnow()
            db.commit()

    def rec_armed(self, source_id: uuid.UUID) -> bool:
        """REC armé pour cette source (lu en base à chaque tour : REC / STOP pris en compte en moins d'une seconde)."""
        with self.session() as db:
            return bool(db.scalar(select(IngestSource.rec_requested).where(IngestSource.id == source_id)))

    def load_schedules(self) -> None:
        """Planifications en mémoire (relues à chaque supervision) : le fil d'une source les consulte à chaque tour
        sans requête ; une modification est prise en compte en quelques secondes (INGEST_POLL_SECONDS)."""
        cache: dict[uuid.UUID, list[tuple]] = {}
        with self.session() as db:
            for x in db.scalars(select(IngestSchedule)):
                try:
                    cache.setdefault(x.source_id, []).append((x.id, sched.Rule.of(x), x.title, x.folder_id, x.custom_metadata))
                except ValueError:          # fuseau devenu inconnu : planification ignorée (signalée par l'API)
                    log.warning("ingest : planification ignorée (fuseau horaire inconnu)", extra={"event": "ingest_schedule_invalid", "schedule_id": str(x.id)})
        self._schedules = cache

    def active_schedule(self, source_id: uuid.UUID, now: datetime | None = None) -> dict | None:
        now = now or utcnow()
        for sid, rule, title, folder, meta in getattr(self, "_schedules", {}).get(source_id, ()):
            occ = sched.active(rule, now)
            if occ:
                return {"key": ("s", sid, sched.iso(occ[0])), "schedule_id": sid, "occurrence_start": occ[0],
                        "title": title, "folder_id": folder, "custom_metadata": meta}
        return None

    def wanted(self, source_id: uuid.UUID) -> dict | None:
        """Ce que la source doit enregistrer maintenant : le créneau planifié en cours, sinon REC manuel, sinon rien."""
        return self.active_schedule(source_id) or ({"key": ("m",)} if self.rec_armed(source_id) else None)

    def skipped_now(self, source_id: uuid.UUID, key: tuple) -> bool:
        """Créneau annulé en cours de route (STOP pendant le créneau) : l'enregistrement finit en « STOP »."""
        if key[0] != "s":
            return False
        with self.session() as db:
            x = db.get(IngestSchedule, key[1])
            return x is None or key[2] in (x.skipped or [])

    # Enregistrements ------------------------------------------------------------------------------
    def start_recording(self, recording_id, source_id, name, protocol, folder_id, path, target=(None, None),
                        schedule: dict | None = None) -> None:
        live_on = self.settings.live_proxy_enabled
        schedule = schedule or {}
        with self.session() as db:
            db.add(IngestRecording(id=recording_id, source_id=source_id, source_name=name, protocol=protocol,
                                   folder_id=folder_id, status="receiving", local_path=path, asset_id=uuid.uuid4(),
                                   started_at=utcnow(), storage_id=target[0], storage_subdir=target[1],
                                   live_status="pending" if live_on else None,
                                   schedule_id=schedule.get("schedule_id"), occurrence_start=schedule.get("occurrence_start"),
                                   title=schedule.get("title"), custom_metadata=schedule.get("custom_metadata")))
            db.commit()
        log.info("ingest : réception commencée", extra={"source_id": str(source_id), "recording_id": str(recording_id)})
        metrics.INGEST_RECEIVING.inc()
        if live_on:
            # Proxy en direct : tâche prioritaire, traitée dès qu'une place FFmpeg est libre. Jamais bloquant
            # pour la réception (Redis indisponible : pas de proxy en direct, le proxy final suivra).
            try:
                self.queue.enqueue(live.LIVE_QUEUE, "live", str(recording_id))
            except Exception:
                log.warning("ingest : proxy en direct non lancé (file Redis indisponible) ; l'enregistrement continue", exc_info=True, extra={"event": "ingest_live_proxy_not_queued", "action": "si le message se répète : vérifier le service Redis"})
                self._live_unavailable(recording_id)

    def _live_unavailable(self, recording_id) -> None:
        with self.session() as db:
            r = db.get(IngestRecording, recording_id)
            if r is not None:
                r.live_status, r.live_error = "failed", "file de tâches indisponible : pas de proxy en direct"
                db.commit()

    def update_progress(self, recording_id, size: int, duration: float | None) -> None:
        with self.session() as db:
            r = db.get(IngestRecording, recording_id)
            if r is not None and r.status == "receiving":
                r.bytes_received, r.duration_seconds = size, duration
                db.commit()

    def end_recording(self, recording_id, size: int, duration: float | None, reason: str, error: str | None) -> None:
        with self.session() as db:
            r = db.get(IngestRecording, recording_id)
            if r is None:
                return
            protocol = r.protocol
            r.bytes_received, r.duration_seconds = size, duration
            r.ended_at, r.end_reason, r.error = utcnow(), reason, error
            r.status = "finalizing"
            db.commit()
        metrics.INGEST_RECEIVING.dec()
        metrics.INGEST_RECORDINGS.labels(protocol, reason).inc()
        metrics.INGEST_BYTES.labels(protocol).inc(size)
        log.info("ingest : réception terminée", extra={"recording_id": str(recording_id), "end_reason": reason,
                                                        "bytes": size})

    def recover(self) -> int:
        """Au démarrage : les réceptions interrompues par l'arrêt du service sont finalisées avec ce qui a
        été reçu (MPEG-TS lisible même tronqué). Retour : nombre d'enregistrements repris."""
        n = 0
        with self.session() as db:
            for r in db.scalars(select(IngestRecording).where(IngestRecording.status == "receiving")):
                r.status, r.end_reason, r.ended_at = "finalizing", "service_restart", r.ended_at or utcnow()
                n += 1
            for source in db.scalars(select(IngestSource)):
                source.state, source.state_message, source.state_at = "stopped", None, utcnow()
            db.commit()
        return n

    def wake_finalizer(self) -> None:
        self._finalize_wakeup.set()

    def finalize_pending(self) -> int:
        """Finalise les enregistrements terminés (et retente ceux dont l'envoi a échoué, avec délai croissant)."""
        done = 0
        with self.session() as db:
            ids = list(db.scalars(select(IngestRecording.id).where(IngestRecording.status == "finalizing")
                                  .order_by(IngestRecording.started_at)))
        for rid in ids:
            if self.finalize(rid):
                done += 1
        return done

    def finalize(self, recording_id: uuid.UUID) -> bool:
        with self.session() as db:
            r = db.get(IngestRecording, recording_id)
            if r is None or r.status != "finalizing":
                return False
            if r.attempts and (utcnow() - _aware(r.updated_at)).total_seconds() < 30 * r.attempts:
                return False                                       # nouvelle tentative plus tard
            path = r.local_path
            if db.get(Asset, r.asset_id) is not None:               # déjà créé (reprise) : pas de doublon
                return self._complete(db, r, path)
            size = os.path.getsize(path) if path and os.path.exists(path) else 0
            if size == 0:
                return self._fail(db, r, "aucune donnée reçue" if path and os.path.exists(path)
                                  else "fichier d'enregistrement introuvable (perdu au redémarrage ?)", path)
            folder = db.get(Folder, r.folder_id) if r.folder_id else None
            if folder is None:
                return self._fail(db, r, "dossier cible supprimé : enregistrement conservé sur le serveur d'ingest", None)
            connector = get_connector(r.protocol)
            mime, ext = connector.output_mime, connector.output_extension
            started = _aware(r.started_at)
            filename = f"{slug(r.source_name)}-{started:%Y%m%d-%H%M%S}.{ext}"
            if r.storage_id is not None:                          # destination : stockage SMB/NFS
                return self._finalize_to_storage(db, r, folder, path, size, mime,
                                                 f"{slug(r.source_name)}-{started:%Y%m%d-%H%M%S}-{str(r.id)[:8]}.{ext}")
            key = f"originals/{r.asset_id}"
            try:
                with open(path, "rb") as fh:
                    self.storage.put(key, fh, mime)
            except Exception as exc:
                r.attempts += 1
                r.error = f"envoi au stockage impossible (tentative {r.attempts}/{FINALIZE_MAX_ATTEMPTS}) : {type(exc).__name__}"
                if r.attempts >= FINALIZE_MAX_ATTEMPTS:
                    r.status = "failed"
                db.commit()
                metrics.INGEST_FINALIZE.labels("failed" if r.status == "failed" else "retry").inc()
                log.warning("ingest : envoi du fichier reçu vers le stockage objet impossible ; nouvel essai automatique", extra={"event": "ingest_upload_failed", "action": "si les tentatives s'épuisent : vérifier le stockage objet (MinIO)", "recording_id": str(r.id), "attempts": r.attempts})
                return False
            asset = Asset(id=r.asset_id, title=_asset_title(r, started),
                          filename=filename, mime_type=mime, custom_metadata=with_rec_mark(r.custom_metadata),
                          size_bytes=size, storage_key=key, folder_id=folder.id)
            db.add(asset)
            return self._complete(db, r, path)

    def _finalize_to_storage(self, db: Session, r: IngestRecording, folder, path: str, size: int, mime: str,
                             filename: str) -> bool:
        """Écrit le fichier reçu sur le stockage réseau puis crée l'asset indexé en place. Nom déterministe
        (identifiant de l'enregistrement) : une reprise réécrit le même fichier, sans doublon. Écriture sous
        un nom caché puis renommage : le scanner ne voit jamais un fichier incomplet."""
        root = self.settings.storage_mount_root
        rel = f"{r.storage_subdir}/{filename}" if r.storage_subdir else filename
        if not is_mounted(root, r.storage_id, self.require_mount):
            return self._retry_later(db, r, "stockage réseau non monté")
        dest = os.path.join(mount_dir(root, r.storage_id), rel)
        tmp = os.path.join(os.path.dirname(dest), f".{filename}.partial")
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(path, "rb") as src, open(tmp, "wb") as out:
                shutil.copyfileobj(src, out, 1024 * 1024)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, dest)
            mtime = os.stat(dest).st_mtime
        except OSError as exc:
            try:
                os.remove(tmp)
            except OSError:
                pass
            return self._retry_later(db, r, f"écriture sur le stockage réseau impossible : {exc.strerror}")
        started = _aware(r.started_at)
        db.add(Asset(id=r.asset_id, title=_asset_title(r, started), custom_metadata=with_rec_mark(r.custom_metadata), filename=filename,
                     mime_type=mime, size_bytes=size, storage_key=external_key(r.storage_id, rel), folder_id=folder.id,
                     storage_id=r.storage_id, location_path=rel, location_mtime=mtime))
        try:
            return self._complete(db, r, path)
        except IntegrityError:                                    # déjà indexé par un scan entre-temps
            db.rollback()
            existing = db.scalar(select(Asset).where(Asset.storage_id == r.storage_id, Asset.location_path == rel))
            r = db.get(IngestRecording, r.id)
            if existing:
                r.asset_id = existing.id
                if not existing.custom_metadata:
                    existing.custom_metadata = with_rec_mark(r.custom_metadata)
            return self._complete(db, r, path)

    def _retry_later(self, db: Session, r: IngestRecording, message: str) -> bool:
        r.attempts += 1
        r.error = f"{message} (tentative {r.attempts}/{FINALIZE_MAX_ATTEMPTS})"
        if r.attempts >= FINALIZE_MAX_ATTEMPTS:
            r.status = "failed"
        db.commit()
        metrics.INGEST_FINALIZE.labels("failed" if r.status == "failed" else "retry").inc()
        log.warning("ingest : finalisation de l'enregistrement reportée (stockage indisponible) ; nouvel essai automatique", extra={"event": "ingest_finalize_deferred", "recording_id": str(r.id), "attempts": r.attempts})
        return False

    def _complete(self, db: Session, r: IngestRecording, path: str | None) -> bool:
        r.status, r.error, r.local_path = "completed", None, None
        db.commit()
        metrics.INGEST_FINALIZE.labels("completed").inc()
        try:
            self.queue.enqueue("index", "index", str(r.asset_id))
        except Exception:
            log.exception("ingest : enregistrement terminé mais tâche d'indexation non créée (Redis injoignable) : le rattrapage la créera", extra={"event": "ingest_index_task_not_queued", "action": "si le message se répète : vérifier le service Redis"})
        if path:
            _remove_recording_file(path)
        log.info("ingest : média enregistré dans la médiathèque",
                 extra={"recording_id": str(r.id), "asset_id": str(r.asset_id)})
        return True

    def _fail(self, db: Session, r: IngestRecording, message: str, path: str | None) -> bool:
        metrics.INGEST_FINALIZE.labels("failed").inc()
        r.status, r.error = "failed", message
        if path is None:
            pass
        elif os.path.exists(path) and os.path.getsize(path) == 0:
            _remove_recording_file(path)
            r.local_path = None
        db.commit()
        log.error("ingest : enregistrement en échec, fichier conservé sur le serveur d'ingest", extra={"event": "ingest_recording_failed", "action": "consulter « reason » puis relancer l'envoi depuis le menu Ingest", "recording_id": str(r.id), "reason": message})
        return False

    # Supervision ----------------------------------------------------------------------------------
    def sync_workers(self) -> None:
        """Démarre, arrête ou relance les fils selon la configuration en base ; battement de cœur."""
        with self.session() as db:
            sources = {s.id: (s.enabled, s.revision) for s in db.scalars(select(IngestSource))}
        self.load_schedules()
        for sid, worker in list(self.workers.items()):
            enabled, revision = sources.get(sid, (False, None))
            if not enabled or revision != worker.revision or not worker.is_alive():
                worker.stop("stopped")
                worker.join(15)
                del self.workers[sid]
                if sid in sources and not enabled:
                    self.set_state(sid, "stopped", None)
        for sid, (enabled, _) in sources.items():
            if enabled and sid not in self.workers:
                with self.session() as db:
                    source = db.get(IngestSource, sid)
                    if source is None:
                        continue
                    worker = SourceWorker(self, source)
                self.workers[sid] = worker
                worker.start()
        self.apply_mxl_domain()
        try:
            self.queue.r.set(HEARTBEAT_KEY, str(time.time()), ex=120)
            self.queue.r.set(CAPABILITIES_KEY, json.dumps(self.capabilities()), ex=300)
        except Exception:
            log.warning("ingest : battement de cœur non écrit (Redis injoignable) ; l'interface peut afficher le service comme arrêté", extra={"event": "ingest_heartbeat_failed", "action": "si le message se répète : vérifier le service Redis"})
        with self.session() as db:
            now = utcnow()
            for source in db.scalars(select(IngestSource).where(IngestSource.id.in_(list(self.workers)))):
                source.heartbeat_at = now
            db.commit()

    def capabilities(self) -> dict:
        """Disponibilité de chaque protocole dans ce service (contrôles coûteux mis en cache par chaque connecteur)."""
        caps = {}
        for c in protocols():
            ok, why = c.availability()
            caps[c.protocol] = {"available": ok, "reason": why, "tls": c.tls_ready()}
        return caps

    def apply_mxl_domain(self) -> None:
        """Applique le domaine MXL demandé dans l'interface (sans redémarrage) et publie l'état réellement utilisé.
        Les enregistrements en cours gardent leur domaine ; les suivants utilisent le nouveau."""
        from mam.ingest import mxl
        base = mxl.root()
        if not base:
            return
        with self.session() as db:
            req = mxl.requested(db)
        rel = req["domain"]
        state = {"domain": rel, "requested_at": req["requested_at"], "at": utcnow().isoformat()}
        status, why = mxl.root_state(base)
        if status == "ok":
            try:
                path = mxl.domain_path(rel)
            except ValueError as exc:
                path, why = None, str(exc)
        else:
            path = None
        if path:
            flows, active = mxl._flow_counts(path)
            mxl.ACTIVE[:] = [path]
            state.update(status="applied", path=path, flows=flows, active_flows=active, error=None)
        else:
            state.update(status="failed", path=None, error=why)
        key = (rel, state["status"], req["requested_at"])
        if key != getattr(self, "_mxl_applied", None):
            self._mxl_applied = key
            action = "mxl_domain_applied" if path else "mxl_domain_apply_failed"
            (log.info if path else log.warning)(f"MXL : domaine « {rel or '(racine)'} » {'appliqué' if path else 'non appliqué'}",
                                                extra={"event": action, "domain": rel, "reason": why})
            # Journal d'audit : ligne de log event=audit (Loki, label category="audit") + ligne audit_events en base.
            outcome, target = ("success" if path else "denied"), (rel or "racine")[:64]
            log.info(action, extra={"event": "audit", "action": action, "outcome": outcome, "target_type": "mxl_domain",
                                    "target_id": target, **({"reason": why} if why else {})})
            try:
                with self.session() as db:
                    from mam.models import AuditEvent
                    db.add(AuditEvent(action=action, outcome=outcome, target_type="mxl_domain",
                                      target_id=target, details={"error": why} if why else None))
                    db.commit()
            except Exception:
                log.warning("MXL : audit de l'application du domaine non écrit", extra={"event": "mxl_audit_failed"})
        now = time.monotonic()
        info = None
        if status == "ok" and now - getattr(self, "_mxl_info_at", 0) >= 5:
            # Mesures de TOUS les domaines de la racine (8 au plus), pas seulement du domaine utilisé : un flux actif
            # d'un autre domaine a lui aussi son débit, sa dernière écriture et son aperçu. L'enregistrement reste,
            # lui, limité au domaine utilisé par Theia.
            self._mxl_info_at = now
            paths = list(dict.fromkeys(([path] if path else []) + [d["path"] for d in mxl.list_domains()]))[:8]
            domains = {p: self._mxl_flow_info(mxl, p) for p in paths}
            self._mxl_prev = {fid: m for d in domains.values() for fid, m in d.pop("_keep").items()}
            info = {"at": utcnow().isoformat(), "domains": domains,
                    "path": path, "flows": domains.get(path, {}).get("flows", {})}       # compatibilité
        # Catalogue des domaines et des flux pour une api sans accès au domaine (Swarm : MXL_CATALOG=1), même si la
        # racine est indisponible (l'api affiche alors la raison au lieu d'un catalogue périmé).
        catalog = None
        if now - getattr(self, "_mxl_catalog_at", 0) >= mxl.CATALOG_INTERVAL:
            self._mxl_catalog_at = now
            catalog = mxl.build_catalog()
        self._mxl_root_ok = status == "ok"
        if status == "ok":
            self._mxl_live_tick(mxl)
        try:
            self.queue.r.set(mxl.STATE_KEY, json.dumps(state), ex=60)
            if info is not None:
                self.queue.r.set(mxl.FLOWINFO_KEY, json.dumps(info), ex=30)
            if catalog is not None:
                self.queue.r.set(mxl.CATALOG_KEY, json.dumps(catalog), ex=int(mxl.CATALOG_MAX_AGE * 3))
        except Exception:
            log.warning("MXL : état du domaine non publié (Redis injoignable)", extra={"event": "mxl_state_failed"})

    def _mxl_flow_info(self, mxl, path: str) -> dict:
        """Mesures en direct des flux du domaine actif : champs de mxl-info, débit mesuré (index de tête entre deux
        relevés × taille d'un grain), historique de 2 min, écriture interrompue."""
        flows = {f["id"]: f for f in mxl.discover(path)["flows"]}
        fields = mxl.flow_live_info(path, list(flows))
        prev_all = getattr(self, "_mxl_prev", {})
        now_wall = time.time()
        out, keep = {}, {}
        for fid, f in fields.items():
            try:
                head = int(f.get("Head index", ""))
            except ValueError:
                head = None
            try:                                                  # date de dernière écriture (vidéo), horloge Unix
                written = int(f.get("Last write time", "")) / 1e9
            except ValueError:
                written = None
            at = written or now_wall
            prev = prev_all.get(fid)
            m = mxl.measure(prev, head, at, mxl.grain_bytes(flows.get(fid, {})), (prev or {}).get("history", []))
            if m is not None:
                keep[fid] = m
                m = {k: v for k, v in m.items() if k not in ("head", "at")}
                m["last_write"] = datetime.fromtimestamp(written, timezone.utc).isoformat() if written else None
                m["stale"] = bool(written and now_wall - written > mxl.STALE_SECONDS)
            out[fid] = {**f, "measured": m} if m is not None else f
        return {"path": path, "at": utcnow().isoformat(), "flows": out, "_keep": keep}

    # --- Lecture vidéo en direct d'un flux MXL (aperçu sans enregistrement, mam.ingest.mxl.LIVE_*) -------------
    def _mxl_live_tick(self, mxl) -> None:
        """Démarre les lectures demandées (2 au plus), publie leurs segments, arrête celles sans spectateur, trop
        longues ou en erreur. Rien ne tourne sans lecteur ouvert."""
        sessions = self.__dict__.setdefault("_mxl_live", {})
        try:
            wanted = {}
            for key in self.queue.r.scan_iter(f"{mxl.LIVE_WANT}*", count=50):
                raw = self.queue.r.get(key)
                if raw:
                    wanted[key[len(mxl.LIVE_WANT):]] = json.loads(raw)
        except Exception:
            return
        now = time.monotonic()
        for sid, sess in list(sessions.items()):
            w = wanted.get(sess["fid"])
            code = sess["feeder"].poll(), sess["ff"].poll()
            if not w or w.get("session") != sid:
                self._mxl_live_stop(mxl, sid, "ended", None)                    # plus de spectateur
            elif now - sess["started"] > mxl.LIVE_MAX_SECONDS:
                self._mxl_live_stop(mxl, sid, "ended", f"durée maximale atteinte ({mxl.LIVE_MAX_SECONDS // 60} min) : relancer la lecture")
                self.queue.r.delete(mxl.LIVE_WANT + sess["fid"])
            elif code[0] is not None or code[1] is not None:
                self._mxl_live_publish(mxl, sid)                                 # derniers segments éventuels
                self._mxl_live_stop(mxl, sid, "error", self._mxl_live_error(sess) or "lecture du flux interrompue (écrivain arrêté ?)")
            else:
                self._mxl_live_publish(mxl, sid)
        for fid, w in wanted.items():
            sid = w.get("session")
            if not sid or sid in sessions or mxl._uuid(fid) != fid or not re.fullmatch(r"[0-9a-f]{32}", sid):
                continue
            try:
                st = json.loads(self.queue.r.get(mxl.LIVE_STATE + sid) or "{}")
            except Exception:
                continue
            if st.get("state") in ("ended", "error"):
                continue                                                         # session terminée : pas relancée
            path, base = str(w.get("path") or ""), mxl.root()
            if not base or not (path == base or path.startswith(base + "/")) or ".." in path.split("/"):
                self._mxl_live_state(mxl, sid, fid, "error", "domaine invalide")
                continue
            if len(sessions) >= mxl.LIVE_MAX_SESSIONS:
                self._mxl_live_state(mxl, sid, fid, "error", f"{mxl.LIVE_MAX_SESSIONS} lectures en direct au plus en même temps : en fermer une")
                continue
            caps = mxl.capabilities()
            if not caps["available"]:
                self._mxl_live_state(mxl, sid, fid, "error", f"lecture en direct indisponible : {caps['reason']}")
                continue
            work = os.path.join(self.settings.ingest_work_root, f".mxl-live-{sid}")
            try:
                os.makedirs(work, exist_ok=True)
                ferr, herr = open(os.path.join(work, "gst.err"), "wb"), open(os.path.join(work, "ffmpeg.err"), "wb")
                spawn = getattr(self, "_mxl_live_spawn", subprocess.Popen)
                feeder = spawn(mxl.live_feeder_args(path, fid), stdout=subprocess.PIPE, stderr=ferr)
                ff = spawn(mxl.live_hls_args(work), stdin=feeder.stdout, stderr=herr)
                if feeder.stdout:
                    feeder.stdout.close()
            except OSError as exc:
                self._mxl_live_state(mxl, sid, fid, "error", f"lecture impossible : {type(exc).__name__}")
                continue
            sessions[sid] = {"fid": fid, "work": work, "feeder": feeder, "ff": ff, "started": now, "durations": [], "init": False}
            self._mxl_live_state(mxl, sid, fid, "starting", None)
            log.info("MXL : lecture en direct démarrée", extra={"event": "mxl_live_started", "flow_id": fid})

    def _mxl_live_publish(self, mxl, sid: str) -> None:
        sess = self._mxl_live[sid]
        try:
            with open(os.path.join(sess["work"], live.PLAYLIST), encoding="utf-8") as f:
                ready = live.parse_ffmpeg_playlist(f.read())
        except OSError:
            return
        try:
            if ready and not sess["init"]:
                with open(os.path.join(sess["work"], live.INIT), "rb") as f:
                    self.storage.put(mxl.live_key(sid, live.INIT), f, "video/mp4")
                sess["init"] = True
            for index, duration in ready[len(sess["durations"]):]:
                seg = os.path.join(sess["work"], f"seg_{index:05d}.m4s")
                with open(seg, "rb") as f:
                    self.storage.put(mxl.live_key(sid, f"seg_{index:05d}.m4s"), f, "video/iso.segment")
                os.remove(seg)                                       # publié : plus besoin du fichier local
                sess["durations"].append(duration)
        except Exception:
            log.warning("MXL : segments de lecture en direct non publiés (stockage objet injoignable) : nouvel essai", extra={"event": "mxl_live_publish_failed"})
            return
        self._mxl_live_state(mxl, sid, sess["fid"], "live" if sess["durations"] else "starting", None, sess["durations"])

    def _mxl_live_error(self, sess: dict) -> str | None:
        for name in ("gst.err", "ffmpeg.err"):
            try:
                with open(os.path.join(sess["work"], name), encoding="utf-8", errors="replace") as f:
                    text = " ".join(f.read().split())[-240:]
                if text:
                    return f"lecture interrompue : {text}"
            except OSError:
                pass
        return None

    def _mxl_live_stop(self, mxl, sid: str, state: str, error: str | None) -> None:
        sess = self._mxl_live.pop(sid, None)
        if sess is None:
            return
        for proc in (sess["feeder"], sess["ff"]):
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            except Exception:
                pass
        for name in [live.INIT, *[f"seg_{i:05d}.m4s" for i in range(len(sess["durations"]))]]:
            try:
                self.storage.delete(mxl.live_key(sid, name))
            except Exception:
                pass
        shutil.rmtree(sess["work"], ignore_errors=True)
        self._mxl_live_state(mxl, sid, sess["fid"], state, error)
        log.info("MXL : lecture en direct arrêtée", extra={"event": "mxl_live_stopped", "flow_id": sess["fid"], "reason": error or state})

    def _mxl_live_state(self, mxl, sid: str, fid: str, state: str, error: str | None, durations: list | None = None) -> None:
        try:
            self.queue.r.set(mxl.LIVE_STATE + sid, json.dumps({"flow_id": fid, "state": state, "error": error,
                                                               "durations": durations or []}), ex=3600)
        except Exception:
            pass

    def stop_all(self, reason: str = "service_restart") -> None:
        from mam.ingest import mxl as _mxl
        for sid in list(self.__dict__.get("_mxl_live", {})):
            self._mxl_live_stop(_mxl, sid, "ended", "service d'enregistrement arrêté")
        for worker in self.workers.values():
            worker.stop(reason)
        for worker in self.workers.values():
            worker.join(15)
        self.workers.clear()

    def run_forever(self, stop: threading.Event) -> None:
        os.makedirs(self.settings.ingest_work_root, exist_ok=True)
        resumed = self._recover_when_db_ready(stop)
        if resumed:
            log.warning("ingest : réceptions interrompues par un redémarrage reprises (fichiers reçus finalisés)", extra={"event": "ingest_resumed", "count": resumed})
        finalizer = threading.Thread(target=self._finalize_loop, args=(stop,), name="ingest-finalize", daemon=True)
        finalizer.start()
        while not stop.is_set():
            try:
                self.sync_workers()
            except Exception:
                log.exception("ingest : supervision des sources impossible (PostgreSQL injoignable ?) ; nouvel essai", extra={"event": "ingest_supervision_failed", "action": "si le message se répète : vérifier le service PostgreSQL"})
            self._wait_with_live(stop, self.settings.ingest_poll_seconds)
        self.stop_all()
        self.finalize_pending()

    DB_RETRY_SECONDS = 5

    def _recover_when_db_ready(self, stop: threading.Event) -> int:
        """Reprise au démarrage ; PostgreSQL injoignable (redémarré par le même déploiement) : nouvel essai toutes les
        5 s au lieu de quitter. Quitter faisait échouer la mise à jour du service, et Swarm revenait à l'ancienne
        version (constaté en production)."""
        while not stop.is_set():
            try:
                return self.recover()
            except Exception as exc:
                log.warning("ingest : reprise au démarrage impossible (PostgreSQL injoignable ?), nouvel essai dans %d s : %s",
                            self.DB_RETRY_SECONDS, type(exc).__name__,
                            extra={"event": "ingest_waiting_db", "action": "si le message se répète : vérifier le service PostgreSQL"})
                stop.wait(self.DB_RETRY_SECONDS)
        return 0

    LIVE_TICK_SECONDS = 0.5

    def _wait_with_live(self, stop: threading.Event, seconds: float) -> None:
        """Attente entre deux supervisions ; les lectures en direct MXL (démarrage, publication des segments) sont
        traitées toutes les 0,5 s dans ce même fil, sans attendre la supervision complète (3 s) : premières images
        plus tôt. Seulement Redis et les fichiers de la lecture : aucune requête PostgreSQL."""
        end = time.monotonic() + seconds
        while not stop.is_set():
            left = end - time.monotonic()
            if left <= 0:
                return
            stop.wait(min(left, self.LIVE_TICK_SECONDS))
            if stop.is_set() or not getattr(self, "_mxl_root_ok", False):
                continue
            try:
                from mam.ingest import mxl
                self._mxl_live_tick(mxl)
            except Exception:
                log.warning("MXL : lecture en direct non traitée ; nouvel essai", exc_info=True, extra={"event": "mxl_live_tick_failed"})

    def sweep_empty_dirs(self, min_age: float = 60.0) -> int:
        """Supprime les dossiers d'enregistrement vides restés après la finalisation (le job du proxy en direct
        les montait encore). Jamais celui d'une réception en cours, ni un dossier récent ou non vide."""
        root = self.settings.ingest_work_root
        with self.session() as db:
            active = {str(i) for i in db.scalars(select(IngestRecording.id).where(
                IngestRecording.status.in_(("receiving", "finalizing"))))}
        removed = 0
        try:
            entries = list(os.scandir(root))
        except OSError:
            return 0
        for e in entries:
            try:
                if (not e.is_dir(follow_symlinks=False) or e.name in active or not _is_uuid(e.name)
                        or time.time() - e.stat(follow_symlinks=False).st_mtime < min_age):
                    continue
                os.rmdir(e.path)                               # échoue (et on passe) si le dossier n'est pas vide
                removed += 1
            except OSError:
                pass
        return removed

    def _finalize_loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.finalize_pending()
                self.sweep_empty_dirs()
            except Exception:
                log.exception("ingest : finalisation des enregistrements impossible (PostgreSQL injoignable ?) ; nouvel essai", extra={"event": "ingest_finalize_loop_failed", "action": "si le message se répète : vérifier le service PostgreSQL"})
            self._finalize_wakeup.wait(10)
            self._finalize_wakeup.clear()


def _is_uuid(name: str) -> bool:
    try:
        uuid.UUID(name)
        return True
    except ValueError:
        return False


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def main() -> None:  # pragma: no cover - point d'entrée du conteneur
    from mam.db import get_session
    from mam.logs import configure_logging
    from mam.queue import get_queue
    from mam.storage import get_storage

    configure_logging("ingest")
    metrics.start_metrics_server("ingest")
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    log.info("service d'ingest démarré : écoute des sources SRT actives", extra={"event": "ingest_started"})
    Recorder(get_session, get_storage(), get_queue()).run_forever(stop)
    log.info("service d'ingest arrêté")


if __name__ == "__main__":  # pragma: no cover
    main()
