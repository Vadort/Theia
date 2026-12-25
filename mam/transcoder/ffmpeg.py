"""Construction et exécution des commandes FFmpeg (toujours en liste d'arguments, jamais via un shell).

Proxys : toujours H.264 (profil High, 4:2:0 8 bits) + AAC stéréo dans un MP4 « faststart », lisible par les
navigateurs ; indépendant du format pivot choisi dans les paramètres. La sortie est contrôlée (ffprobe et
ordre des boîtes MP4) avant que le proxy soit déclaré prêt.
"""
import logging
import math
import struct
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass

from mam.transcoder.nvenc import video_encoder_args

log = logging.getLogger("mam.transcoder.ffmpeg")


class FFmpegError(Exception):
    """FFmpeg a échoué sur ce fichier : erreur définitive."""


class FFmpegTimeout(Exception):
    """FFmpeg a dépassé le délai : erreur pouvant être retentée."""


PROXY_VIDEO_CODECS = ("libx264",)          # encodeurs H.264 disponibles dans l'image FFmpeg
WEB_H264_PROFILES = {"Constrained Baseline", "Baseline", "Main", "High"}


@dataclass(frozen=True)
class Profile:
    threads: int = 2
    thumbnail_width: int = 320
    proxy_max_height: int = 576                     # SD (PROXY_MAX_HEIGHT) : 1024×576 pour une source 16:9
    proxy_video_codec: str = "libx264"
    proxy_crf: int = 28
    proxy_preset: str = "ultrafast"
    proxy_audio_bitrate: str = "128k"
    max_output_bytes: int = 200 * 1024 * 1024       # vignettes seulement (MAX_DERIVATIVE_BYTES)
    proxy_max_bytes: int | None = None              # proxys : None = aucune taille fixe (plafond posé par le worker
                                                    # d'après l'espace disque libre, voir Transcoder._render_proxy)

    def __post_init__(self) -> None:
        if self.proxy_video_codec not in PROXY_VIDEO_CODECS:
            raise ValueError(f"PROXY_VIDEO_CODEC={self.proxy_video_codec!r} refusé : les proxys sont toujours en H.264 "
                             f"({', '.join(PROXY_VIDEO_CODECS)}), quel que soit le format pivot")
        if not 144 <= self.proxy_max_height <= 1080:
            raise ValueError("PROXY_MAX_HEIGHT doit être compris entre 144 et 1080")


def thumbnail_args(src: str, dst: str, profile: Profile, seek: float | None = None) -> list[str]:
    args = ["-ss", f"{seek:.3f}"] if seek else []
    return [*args, "-i", src, "-map", "0:v:0", "-frames:v", "1",
            "-vf", f"scale='min({profile.thumbnail_width},iw)':-2",
            "-q:v", "3", "-threads", str(profile.threads), "-fs", str(profile.max_output_bytes), dst]


def proxy_args(src: str, dst: str, profile: Profile, nvenc: bool = False, gpu: str | None = None,
               peaks: tuple[str, float] | None = None, loudness: str | None = None) -> list[str]:
    # `loudness` (fichier) : sonie EBU R 128 de la 1re piste relevée de même, pour les briques des workflows.
    # `peaks` (fichier, tranche) : crêtes audio relevées pendant l'encodage, par une première sortie (source avec du son).
    # Désentrelacement des seules images entrelacées (sources broadcast 1080i), hauteur et largeur paires
    # (exigées en 4:2:0), rapport d'aspect conservé ; audio : 1re piste, stéréo 48 kHz ; ni sous-titres, ni
    # données, ni piste de timecode (« tmcd », recopiée sinon depuis un MXF).
    # `gpu` (avec NVENC, mam.transcoder.gpu) : « full » = décodage, désentrelacement et redimensionnement sur le GPU ;
    # « decode » = décodage NVDEC, filtres CPU.
    height = f"'trunc(min({profile.proxy_max_height},ih)/2)*2'"
    vf = (f"yadif_cuda=deint=interlaced,scale_cuda=-2:{height}" if gpu == "full" and nvenc
          else f"yadif=deint=interlaced,scale=-2:{height}")
    hw = (["-hwaccel", "cuda"] + (["-hwaccel_output_format", "cuda"] if gpu == "full" else [])) if gpu and nvenc else []
    encoder = video_encoder_args(profile.proxy_video_codec, profile.proxy_crf, profile.proxy_preset, nvenc)
    if gpu == "full" and nvenc and "-pix_fmt" in encoder:
        # Images restées sur le GPU (NV12, 4:2:0 8 bits) : une conversion « -pix_fmt » est impossible (NVENC refuse).
        i = encoder.index("-pix_fmt")
        encoder = encoder[:i] + encoder[i + 2:]
    return [*hw, "-i", src, *(peaks_output(*peaks) if peaks else []), *(loudness_output(loudness) if loudness else []), "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
            "-vf", vf,
            # Encodeur : libx264 (mode actuel) ou h264_nvenc (GPU NVIDIA disponible) ; filtres, profil, audio et
            # conteneur identiques (mam.transcoder.nvenc).
            *encoder,
            "-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", profile.proxy_audio_bitrate,
            "-movflags", "+faststart", "-write_tmcd", "0", "-threads", str(profile.threads),
            *(["-fs", str(profile.proxy_max_bytes)] if profile.proxy_max_bytes else []),
            "-f", "mp4", dst]


# Forme d'onde (crêtes audio) : une mesure par tranche, 10 par seconde, au plus WAVEFORM_MAX_POINTS par canal.
WAVEFORM_RATE = 10
WAVEFORM_MAX_POINTS = 30000
WAVEFORM_FLOOR_DB = -90


def waveform_bucket(duration: float | None) -> float:
    """Durée d'une tranche (s) : 1/WAVEFORM_RATE, allongée pour un média long (fichier borné)."""
    return max(1 / WAVEFORM_RATE, (duration or 0) / WAVEFORM_MAX_POINTS)


def waveform_args(src: str, out: str, bucket: float) -> list[str]:
    """Crête (dBFS) de chaque canal par tranche de `bucket` secondes, sur la piste son du proxy (stéréo 48 kHz,
    le son entendu dans le lecteur), écrite dans le fichier `out` (dossier du job). Aucune valeur fournie par
    l'utilisateur dans le graphe : chemin du dossier du job et nombre seulement."""
    return ["-i", src, *peaks_output(out, bucket)]


def peaks_output(out: str, bucket: float) -> list[str]:
    """Sortie FFmpeg qui n'écrit que les crêtes audio, dans `out`."""
    n = max(1, round(48000 * bucket))
    graph = (f"aresample=48000,aformat=sample_fmts=flt:channel_layouts=stereo,asetnsamples=n={n}:p=0,"
             "astats=metadata=1:reset=1:measure_perchannel=Peak_level:measure_overall=none,"
             f"ametadata=mode=print:file={out}")
    return ["-map", "0:a:0", "-vn", "-sn", "-dn", "-af", graph, "-f", "null", "-"]


def loudness_output(out: str) -> list[str]:
    """Sortie FFmpeg qui n'écrit que la sonie : même filtre que la brique « Analyser » (mam.workflows.media_ops)."""
    return ["-map", "0:a:0", "-vn", "-sn", "-dn", "-af", f"ebur128=peak=true:metadata=1,ametadata=mode=print:file={out}", "-f", "null", "-"]


def parse_waveform(text: str, bucket: float, duration: float | None) -> dict:
    """Sortie d'ametadata → {v, bucket, duration, channels, peaks: [[dBFS entiers par tranche] par canal]}."""
    frames: list[dict[int, int]] = []
    for line in text.splitlines():
        if line.startswith("frame:"):
            frames.append({})
        elif line.startswith("lavfi.astats.") and frames:
            name, _, value = line[len("lavfi.astats."):].partition("=")
            ch, _, measure = name.partition(".")
            if measure != "Peak_level" or not ch.isdigit():
                continue
            try:
                db = float(value)
            except ValueError:
                continue
            db = WAVEFORM_FLOOR_DB if math.isnan(db) or db < WAVEFORM_FLOOR_DB else min(0.0, db)   # -inf : silence
            frames[-1][int(ch)] = round(db)
    channels = max((max(f) for f in frames if f), default=0)
    peaks = [[f.get(c, WAVEFORM_FLOOR_DB) for f in frames] for c in range(1, channels + 1)]
    return {"v": 1, "bucket": round(bucket, 6), "duration": duration, "channels": channels,
            "floor_db": WAVEFORM_FLOOR_DB, "peaks": peaks}


def moov_before_mdat(path: str) -> bool:
    """Index MP4 (« moov ») placé avant les données (« mdat ») : lecture possible dès les premiers octets
    reçus, sans télécharger tout le fichier. Lit uniquement les en-têtes des boîtes de premier niveau."""
    with open(path, "rb") as f:
        while True:
            head = f.read(8)
            if len(head) < 8:
                return False
            size, kind = struct.unpack(">I4s", head)
            if kind == b"moov":
                return True
            if kind == b"mdat" or size == 0:
                return False
            if size == 1:
                large = f.read(8)
                if len(large) < 8:
                    return False
                size = struct.unpack(">Q", large)[0] - 8
            if size < 8:
                return False
            f.seek(size - 8, 1)


def web_playback_problem(probe: dict, path: str) -> str | None:
    """Raison pour laquelle un proxy ne serait pas lisible dans un navigateur, ou None s'il l'est :
    conteneur MP4, vidéo H.264 (Baseline, Main ou High) 4:2:0 8 bits, audio AAC ou absent, index en tête."""
    formats = set((probe.get("format") or {}).get("format_name", "").split(","))
    if "mp4" not in formats:
        return f"conteneur {(probe.get('format') or {}).get('format_name') or 'inconnu'} au lieu de MP4"
    streams = probe.get("streams", [])
    video = [s for s in streams if s.get("codec_type") == "video"]
    if len(video) != 1:
        return "aucune piste vidéo" if not video else "plusieurs pistes vidéo"
    v = video[0]
    if v.get("codec_name") != "h264":
        return f"vidéo {v.get('codec_name')} au lieu de H.264"
    if v.get("profile") not in WEB_H264_PROFILES:
        return f"profil H.264 {v.get('profile')} non pris en charge par les navigateurs"
    if v.get("pix_fmt") != "yuv420p":
        return f"échantillonnage {v.get('pix_fmt')} au lieu de yuv420p"
    if (v.get("width") or 0) % 2 or (v.get("height") or 0) % 2:
        return "dimensions impaires"
    other = [s.get("codec_type") for s in streams if s.get("codec_type") not in ("video", "audio")]
    if other:
        return f"piste inattendue ({other[0]})"
    bad_audio = [s.get("codec_name") for s in streams if s.get("codec_type") == "audio" and s.get("codec_name") != "aac"]
    if bad_audio:
        return f"audio {bad_audio[0]} au lieu de AAC"
    if not moov_before_mdat(path):
        return "index MP4 placé après les données (lecture progressive impossible)"
    return None


PROGRESS_KEYS = ("out_time_us", "frame", "total_size")   # valeurs qui augmentent tant que FFmpeg avance


class Watchdog:
    """Arrête un FFmpeg qui ne progresse plus (aucune hausse de position, d'images ou de taille pendant
    `idle_timeout`) ou qui atteint le plafond de sécurité `timeout`. Un job long qui progresse n'est jamais arrêté
    avant le plafond. `kill` est appelé une seule fois ; `reason` vaut alors « idle » ou « max »."""

    def __init__(self, timeout: float, idle_timeout: float | None, kill: Callable[[], None], clock=None, tick: float = 1.0):
        import time as _time
        self.clock = clock or _time.monotonic
        self.timeout, self.idle_timeout, self.kill = timeout, idle_timeout, kill
        self.start = self.last = self.clock()
        self.seen: dict[str, int] = {}
        self.reason: str | None = None
        self.done = threading.Event()
        self.tick = tick
        self.thread = threading.Thread(target=self._run, daemon=True, name="ffmpeg-watchdog")

    def feed(self, line: str) -> int | None:
        """Ligne de `-progress` ; renvoie out_time_us quand il est lu (avancement)."""
        key, _, value = line.strip().partition("=")
        if key in PROGRESS_KEYS and value.isdigit():
            v = int(value)
            if v > self.seen.get(key, -1):
                self.seen[key] = v
                self.last = self.clock()
            return v if key == "out_time_us" else None
        return None

    def check(self) -> bool:
        now = self.clock()
        if now - self.start >= self.timeout:
            self.reason = "max"
        elif self.idle_timeout and now - self.last >= self.idle_timeout:
            self.reason = "idle"
        if self.reason:
            try:
                self.kill()
            finally:
                self.done.set()
            return True
        return False

    def _run(self) -> None:
        while not self.done.wait(self.tick):
            if self.check():
                return

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.done.set()

    def message(self) -> str:
        if self.reason == "idle":
            return f"FFmpeg ne progresse plus depuis {int(self.idle_timeout)} s : job arrêté (relance possible)"
        return f"plafond de sécurité de {int(self.timeout)} s atteint : job arrêté (FFMPEG_MAX_JOB_SECONDS)"


def run_ffmpeg(args: list[str], timeout: int, on_progress: Callable[[float], None] | None = None,
               duration: float | None = None, idle_timeout: int | None = None, gpu: bool | str = False,
               size: str = "normal") -> None:
    """Exécute FFmpeg. Job court (vignette) : durée maximale `timeout`. Job long (`idle_timeout` donné : proxy,
    pivot) : arrêté seulement s'il ne progresse plus pendant `idle_timeout`, ou au plafond de sécurité `timeout`.
    Avec `on_progress` et `duration`, l'avancement (0 à 1) est lu sur `-progress pipe:1`. `gpu` : sans effet ici
    (le processus voit directement le GPU s'il en a un) ; utilisé par le lanceur de conteneurs dédiés, comme
    `size`."""
    if (on_progress is None or not duration) and not idle_timeout:
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y", *args]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            raise FFmpegTimeout(f"ffmpeg a dépassé {timeout} s") from exc
        if proc.returncode != 0:
            raise FFmpegError(proc.stderr.decode(errors="replace").strip()[-500:] or f"ffmpeg code {proc.returncode}")
        return
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y", "-progress", "pipe:1", "-nostats", *args]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stderr: list[bytes] = []
    reader = threading.Thread(target=lambda: stderr.append(proc.stderr.read()), daemon=True)  # évite le blocage du tube
    reader.start()
    with Watchdog(timeout, idle_timeout, proc.kill) as dog:
        try:
            for raw in proc.stdout:
                pos = dog.feed(raw.decode(errors="replace"))
                if pos is not None and on_progress and duration:
                    try:
                        on_progress(min(pos / 1_000_000 / duration, 1.0))
                    except Exception:  # l'avancement ne doit jamais faire échouer le traitement
                        log.warning("avancement du job FFmpeg non enregistré (base injoignable) : le job continue", exc_info=True, extra={"event": "ffmpeg_progress_not_saved"})
            proc.wait()
        finally:
            reader.join(5)
    if dog.reason:
        raise FFmpegTimeout(dog.message() if idle_timeout or dog.reason == "idle" else f"ffmpeg a dépassé {timeout} s")
    if proc.returncode != 0:
        message = b"".join(stderr).decode(errors="replace").strip()[-500:]
        raise FFmpegError(message or f"ffmpeg code {proc.returncode}")
