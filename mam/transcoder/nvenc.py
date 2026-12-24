"""Encodage matériel NVIDIA (NVENC) des proxys, quand il est réellement utilisable.

Disponibilité vérifiée par étapes, la présence d'une carte ne suffisant pas :
1. FFmpeg compilé avec l'encodeur `h264_nvenc` ;
2. périphériques NVIDIA accessibles (`/dev/nvidiactl`, `/dev/nvidia0`… : dans un conteneur, seulement si le GPU
   lui est attribué par le runtime NVIDIA) ;
3. **un vrai encodage d'essai** (quelques images) réussit : bibliothèque `libnvidia-encode`, pilote, session NVENC.
Le résultat est mis en cache `FFMPEG_NVENC_CHECK_SECONDS` (300 s) et invalidé après un échec de NVENC en cours de
job. `FFMPEG_NVENC=off` désactive NVENC (mode actuel, sans GPU).

Seuls les encodages H.264 (proxys) en profitent : les formats pivot (MPEG-2 XDCAM, DNxHR, ProRes) ne sont pas pris
en charge par NVENC (H.264, HEVC et AV1 seulement). Les paramètres de sortie sont conservés : filtres (désentrelacement,
mise à l'échelle) sur le CPU comme avant, même profil H.264 High 4:2:0, même audio, même conteneur ; seule la qualité
est traduite (CRF x264 → CQ NVENC, preset x264 → preset NVENC).
"""
import glob
import logging
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

log = logging.getLogger("mam.transcoder.nvenc")

NVENC_LABEL = "NVENC (NVIDIA)"
CPU_LABEL = "mode actuel (sans NVIDIA)"
# Encodage d'essai : 10 images 256×256 vers la sortie nulle (aucun fichier écrit).
TEST_ARGS = ["-f", "lavfi", "-i", "color=c=black:s=256x256:r=25:d=0.4", "-frames:v", "10", "-c:v", "h264_nvenc",
             "-preset", "p4", "-pix_fmt", "yuv420p", "-f", "null", "-"]
# Preset x264 → preset NVENC (p1 le plus rapide … p7 la meilleure qualité).
PRESETS = {"ultrafast": "p1", "superfast": "p2", "veryfast": "p3", "faster": "p4", "fast": "p4", "medium": "p5",
           "slow": "p6", "slower": "p7", "veryslow": "p7"}
# Vérification non conclue : nouvel essai après ce délai, sans attendre FFMPEG_*_CHECK_SECONDS.
RETRY_SECONDS = 15
# Codecs vidéo encodables par NVENC (formats pivot exclus).
NVENC_CODECS = {"h264", "libx264", "hevc", "av1"}


@dataclass(frozen=True)
class NvencStatus:
    available: bool
    reason: str
    checked_at: float = 0.0
    conclusive: bool = True          # False : rien n'a pu être vérifié (lanceur qui redémarre, conteneurs tous occupés)

    def as_dict(self) -> dict:
        return {"available": self.available, "reason": self.reason}


def video_encoder_args(codec: str, crf: int, preset: str, nvenc: bool) -> list[str]:
    """Arguments de l'encodeur vidéo H.264 du proxy : libx264 (mode actuel) ou h264_nvenc, mêmes profil et format
    de pixels ; qualité constante équivalente (CRF → CQ, débit libre)."""
    if not nvenc:
        # « ultrafast » coupe la transformée 8×8 : x264 écrirait un profil Baseline, alors que le lecteur du direct
        # annonce du High (mam.live.CODECS). Remise en place : même vitesse mesurée.
        high = ["-x264-params", "8x8dct=1"] if preset == "ultrafast" else []
        return ["-c:v", codec, "-profile:v", "high", "-pix_fmt", "yuv420p", "-crf", str(crf), "-preset", preset, *high]
    return ["-c:v", "h264_nvenc", "-profile:v", "high", "-pix_fmt", "yuv420p", "-rc", "vbr", "-cq", str(crf),
            "-b:v", "0", "-preset", PRESETS.get(preset, "p4"), "-tune", "hq"]


def encoder_info(mode: str, reason: str | None = None, fallback: str | None = None) -> dict:
    """Mode d'encodage d'un job, affiché dans ses détails : « NVENC (NVIDIA) » ou « mode actuel (sans NVIDIA) »."""
    info = {"mode": mode, "label": NVENC_LABEL if mode == "nvenc" else CPU_LABEL}
    if reason:
        info["reason"] = reason
    if fallback:
        info["fallback"] = fallback
    return info


def explain_failure(stderr: str) -> str:
    """Raison lisible d'un échec de NVENC (le détail technique suit)."""
    text = stderr.lower()
    lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
    useful = [ln for ln in lines if any(k in ln.lower() for k in ("nvenc", "cuda", "nvidia", "failed", "cannot", "no capable"))]
    detail = " ".join((useful[0] if useful else " ".join(lines[-2:])).split())[:240]
    if "cannot load libnvidia-encode" in text or "libnvidia-encode" in text:
        hint = "bibliothèque NVENC du pilote absente (libnvidia-encode) : GPU non exposé au conteneur avec la capacité « video »"
    elif "no capable devices" in text or "no nvenc capable devices" in text or "cuda_error_no_device" in text:
        hint = "aucun GPU NVIDIA capable de NVENC accessible ; si le GPU marchait avant, carte décrochée : « nvidia-smi » sur le worker, puis redémarrer ce serveur"
    elif "driver does not support the required nvenc api" in text or "minimum required nvidia driver" in text:
        hint = "pilote NVIDIA trop ancien pour l'API NVENC de cette version de FFmpeg"
    elif "openencodesessionex failed" in text or "out of memory" in text or "incompatible client key" in text:
        hint = "session NVENC refusée (sessions simultanées épuisées sur cette carte, ou mémoire GPU insuffisante)"
    elif "unknown encoder" in text:
        hint = "FFmpeg compilé sans l'encodeur h264_nvenc"
    else:
        hint = "encodage d'essai NVENC en échec"
    return f"{hint} — {detail}" if detail else hint


def detect_local(run: Callable = subprocess.run, devices: Callable[[], list[str]] | None = None,
                 timeout: int = 30) -> NvencStatus:
    """Disponibilité réelle de NVENC pour le FFmpeg de ce processus (ou de ce conteneur)."""
    try:
        enc = run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return NvencStatus(False, f"FFmpeg introuvable ou bloqué : {exc}", time.time())
    if "h264_nvenc" not in (enc.stdout or ""):
        return NvencStatus(False, "FFmpeg compilé sans l'encodeur h264_nvenc", time.time())
    nodes = (devices or (lambda: glob.glob("/dev/nvidia[0-9]*") + glob.glob("/dev/nvidiactl")))()
    if not any(n.endswith("nvidiactl") for n in nodes) or not any(n[len("/dev/nvidia"):].isdigit() for n in nodes):
        return NvencStatus(False, "aucun GPU NVIDIA accessible (périphériques /dev/nvidia* absents)", time.time())
    try:
        p = run(["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y", *TEST_ARGS], capture_output=True, text=True,
                timeout=timeout)
    except subprocess.TimeoutExpired:
        return NvencStatus(False, "GPU NVIDIA présent mais encodage d'essai NVENC bloqué (délai dépassé)", time.time())
    if p.returncode != 0:
        return NvencStatus(False, f"GPU NVIDIA présent mais NVENC indisponible : {explain_failure(p.stderr or '')}", time.time())
    return NvencStatus(True, "encodage d'essai NVENC réussi", time.time())


class NvencDetector:
    """Statut d'une accélération GPU (NVENC ; OpenCL de l'analyse R 103 : mam.transcoder.opencl) mis en cache (`ttl`
    secondes), recalculé à la demande ; invalidé après un échec en cours de job. `on_status` reçoit chaque nouveau
    statut conclu (publication pour l'interface : mam.transcoder.accel) : un service qui redémarre n'est pas un GPU absent."""

    def __init__(self, probe: Callable[[], NvencStatus], ttl: float = 300, mode: str = "auto", clock=time.time,
                 name: str = "NVENC", off_reason: str = "NVENC désactivé (FFMPEG_NVENC=off)",
                 on_status: Callable[[NvencStatus], None] | None = None):
        self.probe, self.ttl, self.mode, self.clock = probe, ttl, mode, clock
        self.name, self.off_reason, self.on_status = name, off_reason, on_status
        self._status: NvencStatus | None = None
        self._lock = threading.Lock()

    def status(self) -> NvencStatus:
        if self.mode == "off":
            return NvencStatus(False, self.off_reason, self.clock())
        with self._lock:
            ttl = self.ttl if self._status is None or self._status.conclusive else min(self.ttl, RETRY_SECONDS)
            fresh = self._status is None or self.clock() - self._status.checked_at >= ttl
            if fresh:
                try:
                    self._status = self.probe()
                except Exception as exc:                      # la détection ne doit jamais bloquer un job
                    self._status = NvencStatus(False, f"détection {self.name} impossible : {exc}", self.clock(), False)
                log.info(f"disponibilité de {self.name}", extra={"accel": self.name, "available": self._status.available,
                                                                  "reason": self._status.reason[:200]})
            status = self._status
        if fresh and status.conclusive:
            self._publish(status)
        return status

    def check_at_startup(self, sleep=time.sleep) -> None:
        """Première vérification, sans retarder le service : recommencée tant qu'elle n'a pas pu conclure."""
        def run() -> None:
            while not self.status().conclusive:
                sleep(RETRY_SECONDS)
        threading.Thread(target=run, name=f"{self.name}-check", daemon=True).start()

    def refresh(self, probe: Callable[[], NvencStatus] | None = None) -> bool:
        """Nouvel essai demandé depuis l'interface, sans attendre le délai. False : rien n'a pu être vérifié, le dernier
        résultat connu est gardé."""
        if self.mode == "off":
            return True
        try:
            status = (probe or self.probe)()
        except Exception as exc:
            log.info(f"nouvel essai de {self.name} non conclu : {exc}", extra={"event": "accel_refresh_pending"})
            return False
        if status.conclusive:
            with self._lock:
                self._status = status
            self._publish(status)
        return status.conclusive

    def invalidate(self, reason: str) -> None:
        """Après un échec : mode CPU jusqu'à la prochaine vérification (TTL)."""
        with self._lock:
            self._status = NvencStatus(False, f"{self.name} en échec lors d'un job récent : {reason[:200]}", self.clock())
            status = self._status
        self._publish(status)

    def _publish(self, status: NvencStatus) -> None:
        if self.on_status:
            try:
                self.on_status(status)
            except Exception:                                 # affichage seulement : jamais bloquant
                log.warning(f"statut {self.name} non publié pour l'interface", exc_info=True,
                            extra={"event": "accel_status_not_published"})
