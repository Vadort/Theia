"""Construction et exécution des commandes FFmpeg (toujours en liste d'arguments, jamais via un shell).

Proxys : toujours H.264 (profil High, 4:2:0 8 bits) + AAC stéréo dans un MP4 « faststart », lisible par les
navigateurs ; indépendant du format pivot choisi dans les paramètres. La sortie est contrôlée (ffprobe et
ordre des boîtes MP4) avant que le proxy soit déclaré prêt.
"""
import logging
import struct
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass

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
    proxy_max_height: int = 720
    proxy_video_codec: str = "libx264"
    proxy_crf: int = 28
    proxy_preset: str = "veryfast"
    proxy_audio_bitrate: str = "128k"
    max_output_bytes: int = 200 * 1024 * 1024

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


def proxy_args(src: str, dst: str, profile: Profile) -> list[str]:
    # Désentrelacement des seules images entrelacées (sources broadcast 1080i), hauteur et largeur paires
    # (exigées en 4:2:0), rapport d'aspect conservé ; audio : 1re piste, stéréo 48 kHz ; ni sous-titres, ni
    # données, ni piste de timecode (« tmcd », recopiée sinon depuis un MXF).
    return ["-i", src, "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
            "-vf", f"yadif=deint=interlaced,scale=-2:'trunc(min({profile.proxy_max_height},ih)/2)*2'",
            "-c:v", profile.proxy_video_codec, "-profile:v", "high", "-pix_fmt", "yuv420p",
            "-crf", str(profile.proxy_crf), "-preset", profile.proxy_preset,
            "-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", profile.proxy_audio_bitrate,
            "-movflags", "+faststart", "-write_tmcd", "0", "-threads", str(profile.threads), "-fs", str(profile.max_output_bytes),
            "-f", "mp4", dst]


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


def run_ffmpeg(args: list[str], timeout: int, on_progress: Callable[[float], None] | None = None,
               duration: float | None = None) -> None:
    """Exécute FFmpeg. Avec `on_progress` et `duration`, l'avancement (0 à 1) est lu sur `-progress pipe:1`."""
    if on_progress is None or not duration:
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
    timed_out = threading.Event()

    def kill() -> None:
        timed_out.set()
        proc.kill()

    killer = threading.Timer(timeout, kill)
    killer.start()
    try:
        for raw in proc.stdout:
            key, _, value = raw.decode(errors="replace").strip().partition("=")
            if key == "out_time_us" and value.isdigit():
                try:
                    on_progress(min(int(value) / 1_000_000 / duration, 1.0))
                except Exception:  # l'avancement ne doit jamais faire échouer le traitement
                    log.warning("mise à jour de l'avancement impossible", exc_info=True)
        proc.wait()
    finally:
        killer.cancel()
        reader.join(5)
    if timed_out.is_set():
        raise FFmpegTimeout(f"ffmpeg a dépassé {timeout} s")
    if proc.returncode != 0:
        message = b"".join(stderr).decode(errors="replace").strip()[-500:]
        raise FFmpegError(message or f"ffmpeg code {proc.returncode}")
