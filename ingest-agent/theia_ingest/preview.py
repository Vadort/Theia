"""Visionnage des clips avant envoi. Seuls les fichiers d'une carte déjà lue sont servis, sous un numéro impossible à deviner."""
import secrets
import shutil
import subprocess
import sys
import threading
from collections import OrderedDict
from pathlib import Path, PurePosixPath

NATIVE = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4", ".wav": "audio/wav", ".bwf": "audio/wav"}
KEPT = 8                                       # dernières cartes lues


def _proxy(path: str, proxies: list[str]) -> str | None:
    """Proxy fait par la caméra : même nom, plus un suffixe (Sony : C0001.MP4 et C0001S03.MP4)."""
    stem = PurePosixPath(path).stem.lower()
    found = [p for p in proxies if PurePosixPath(p).stem.lower().startswith(stem) and not PurePosixPath(p).stem.lower()[len(stem):][:1].isdigit()]
    return min(found, key=len, default=None)


class Previews:
    def __init__(self):
        self._sets: OrderedDict[str, tuple[Path, list[dict]]] = OrderedDict()
        self._lock = threading.Lock()
        self.ffmpeg = shutil.which("ffmpeg")

    def add(self, root: Path, files: list[tuple[str, int, bool]]) -> dict:
        """`files` : chemin, taille, et vrai si c'est un média à proposer. Rend la liste montrée par l'interface."""
        proxies = [p for p, _, media in files if not media and PurePosixPath(p).suffix.lower() in (".mp4", ".mov")]
        clips = []
        for path, size, media in files:
            if media:
                proxy = _proxy(path, proxies)
                clips.append({"path": path, "size": size, "proxy": proxy, "direct": bool(proxy) or PurePosixPath(path).suffix.lower() in NATIVE})
        key = secrets.token_urlsafe(24)
        with self._lock:
            self._sets[key] = (root, clips)
            while len(self._sets) > KEPT:
                self._sets.popitem(last=False)
        return {"id": key, "convert": bool(self.ffmpeg),
                "clips": [{"path": c["path"], "size": c["size"], "proxy": bool(c["proxy"]), "direct": c["direct"]} for c in clips]}

    def find(self, key: str, index: int, original: bool) -> Path | None:
        with self._lock:
            root, clips = self._sets.get(key, (None, []))
        if index >= len(clips):
            return None
        name = clips[index]["path"] if original or not clips[index]["proxy"] else clips[index]["proxy"]
        path = root.joinpath(*name.split("/"))
        return path if path.is_file() and not path.is_symlink() else None

    def convert(self, path: Path) -> subprocess.Popen:
        """Formats que le navigateur ne lit pas (MXF, HEVC…) : petite version faite à la volée, si FFmpeg est sur le poste."""
        return subprocess.Popen(
            [self.ffmpeg, "-nostdin", "-loglevel", "error", "-i", f"file:{path}", "-map", "0:v:0?", "-map", "0:a:0?", "-vf", "scale=-2:360,format=yuv420p",
             "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-c:a", "aac", "-ac", "2", "-movflags", "frag_keyframe+empty_moov+default_base_moof",
             "-f", "mp4", "pipe:1"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)


def byte_range(header: str | None, size: int) -> tuple[int, int] | None:
    """« bytes=A-B » : premier et dernier octet, ou None si la demande est absente ou inutilisable."""
    if not header or not header.startswith("bytes=") or "," in header:
        return None
    first, sep, last = header[6:].strip().partition("-")
    if not sep or not (first + last).isdigit():
        return None
    start = int(first) if first else max(size - int(last), 0)
    end = min(int(last), size - 1) if first and last else size - 1
    return (start, end) if start <= end else None

