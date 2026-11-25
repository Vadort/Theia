"""Construction et exécution des commandes FFmpeg (toujours en liste d'arguments, jamais via un shell)."""
import logging
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass

log = logging.getLogger("mam.transcoder.ffmpeg")


class FFmpegError(Exception):
    """FFmpeg a échoué sur ce fichier : erreur définitive."""


class FFmpegTimeout(Exception):
    """FFmpeg a dépassé le délai : erreur pouvant être retentée."""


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


def thumbnail_args(src: str, dst: str, profile: Profile, seek: float | None = None) -> list[str]:
    args = ["-ss", f"{seek:.3f}"] if seek else []
    return [*args, "-i", src, "-map", "0:v:0", "-frames:v", "1",
            "-vf", f"scale='min({profile.thumbnail_width},iw)':-2",
            "-q:v", "3", "-threads", str(profile.threads), "-fs", str(profile.max_output_bytes), dst]


def proxy_args(src: str, dst: str, profile: Profile) -> list[str]:
    return ["-i", src, "-map", "0:v:0", "-map", "0:a:0?",
            "-vf", f"scale=-2:'min({profile.proxy_max_height},ih)'",
            "-c:v", profile.proxy_video_codec, "-crf", str(profile.proxy_crf), "-preset", profile.proxy_preset,
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", profile.proxy_audio_bitrate,
            "-movflags", "+faststart", "-threads", str(profile.threads), "-fs", str(profile.max_output_bytes), dst]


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
