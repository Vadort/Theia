"""Construction et exécution des commandes FFmpeg (toujours en liste d'arguments, jamais via un shell)."""
import subprocess
from dataclasses import dataclass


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


def run_ffmpeg(args: list[str], timeout: int) -> None:
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y", *args]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise FFmpegTimeout(f"ffmpeg a dépassé {timeout} s") from exc
    if proc.returncode != 0:
        raise FFmpegError(proc.stderr.decode(errors="replace").strip()[-500:] or f"ffmpeg code {proc.returncode}")
