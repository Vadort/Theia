"""Lecture d'une carte : type de caméra, liste des fichiers, et médias à envoyer à Theia."""
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

MEDIA = {".mxf", ".mp4", ".mov", ".m4v", ".mts", ".m2ts", ".avi", ".mkv", ".mpg", ".mpeg", ".braw", ".r3d", ".wav", ".bwf", ".aif", ".aiff"}
# Fichiers du système, sans intérêt pour le tournage.
JUNK_DIRS = {".trashes", ".spotlight-v100", ".fseventsd", ".temporaryitems", "system volume information", "$recycle.bin", "lost+found"}
JUNK_FILES = {".ds_store", "thumbs.db", "desktop.ini"}
# Proxys faits par la caméra : copiés avec la carte, mais pas envoyés (Theia fait les siens).
PROXY_DIRS = {"sub", "proxy", "proxies"}


class CardError(Exception):
    pass


@dataclass(frozen=True)
class Entry:
    path: str                # relatif à la carte, avec des « / »
    size: int
    mtime_ns: int
    media: bool


@dataclass
class Card:
    root: Path
    kind: str | None
    files: list[Entry]
    skipped: list[str]       # liens symboliques et fichiers spéciaux, jamais suivis

    @property
    def size(self) -> int:
        return sum(f.size for f in self.files)

    @property
    def fingerprint(self) -> str:
        """Même contenu (noms, tailles, dates) : même carte, déjà déchargée."""
        h = hashlib.sha256()
        for f in self.files:
            h.update(f"{f.path}\0{f.size}\0{f.mtime_ns}\n".encode())
        return h.hexdigest()


def detect(root: Path) -> str | None:
    def has(*parts: str) -> bool:
        return root.joinpath(*parts).is_dir()
    if has("BPAV"):
        return "Sony XDCAM EX"
    if has("XDROOT"):
        return "Sony XDCAM"
    if has("PRIVATE", "M4ROOT") or has("M4ROOT"):
        return "Sony XAVC S"
    if has("CONTENTS", "CLIP") and has("CONTENTS", "VIDEO"):
        return "Panasonic P2"
    if has("CONTENTS", "CLIPS001"):
        return "Canon XF"
    if has("PRIVATE", "AVCHD") or has("AVCHD"):
        return "AVCHD"
    try:
        if any(p.suffix.lower() in (".rdm", ".rdc") for p in root.iterdir()):
            return "RED"
    except OSError as exc:
        raise CardError(f"dossier illisible : {exc}") from exc
    return "DCIM" if has("DCIM") else None


def scan(root: Path) -> Card:
    if not root.is_dir():
        raise CardError(f"dossier introuvable : {root}")

    def fail(exc: OSError):
        # Un dossier illisible ne doit jamais donner une copie incomplète annoncée comme bonne.
        raise CardError(f"lecture impossible : {exc}")

    files, skipped = [], []
    for folder, dirs, names in os.walk(root, onerror=fail):
        base = Path(folder)
        kept = []
        for d in sorted(dirs):
            if d.lower() in JUNK_DIRS:
                continue
            if (base / d).is_symlink():
                skipped.append((base / d).relative_to(root).as_posix())
            else:
                kept.append(d)
        dirs[:] = kept
        for name in sorted(names):
            if name.lower() in JUNK_FILES or name.startswith("._"):
                continue
            path = base / name
            rel = path.relative_to(root).as_posix()
            try:
                rel.encode()
            except UnicodeEncodeError:
                raise CardError(f"nom de fichier illisible : {rel!a}") from None
            if path.is_symlink() or not path.is_file():
                skipped.append(rel)
                continue
            try:
                st = path.stat()
            except OSError as exc:
                fail(exc)
            proxy = any(p.lower() in PROXY_DIRS for p in Path(rel).parts[:-1])
            files.append(Entry(rel, st.st_size, st.st_mtime_ns, st.st_size > 0 and path.suffix.lower() in MEDIA and not proxy))
    files.sort(key=lambda f: f.path)
    return Card(root, detect(root), files, skipped)
