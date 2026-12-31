"""Copie vérifiée d'un fichier vers plusieurs dossiers.

La source est lue une seule fois. Chaque copie est écrite sous un nom provisoire, forcée sur le disque, puis relue et comparée ; elle ne
prend son vrai nom qu'ensuite. Un fichier qui porte son vrai nom est donc toujours complet et vérifié. Rien n'est jamais écrasé."""
import hashlib
import os
from collections.abc import Callable
from pathlib import Path

BLOCK = 4 * 1024 * 1024
Progress = Callable[[str, int], None]          # (« copy » ou « verify », octets traités)


class CopyError(Exception):
    pass


class Stopped(Exception):
    """Arrêt demandé (annulation ou fermeture de l'agent)."""


def _drop_cache(fd: int) -> None:
    """Relecture depuis le disque et non depuis la mémoire, quand le système le permet (Linux)."""
    if hasattr(os, "posix_fadvise"):
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass                               # certains montages réseau ne le permettent pas


def _sync_dir(path: Path) -> None:
    if os.name != "posix":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError:
        pass                                   # refusé par certains systèmes de fichiers (SMB, FUSE)
    finally:
        os.close(fd)


def digest(path: Path, stop: Callable[[], bool], progress: Callable[[int], None] = lambda n: None) -> str:
    h = hashlib.sha256()
    with open(path, "rb", buffering=0) as f:
        _drop_cache(f.fileno())
        while block := f.read(BLOCK):
            if stop():
                raise Stopped
            h.update(block)
            progress(len(block))
    return h.hexdigest()


def copy_verified(source: Path, targets: list[Path], size: int, mtime_ns: int, stop: Callable[[], bool] = lambda: False,
                  progress: Progress = lambda phase, n: None) -> str:
    """Copie `source` vers chaque cible et rend son SHA-256. `size` et `mtime_ns` : état du fichier à la lecture de la carte."""
    def unchanged(st: os.stat_result) -> None:
        if st.st_size != size or st.st_mtime_ns != mtime_ns:
            raise CopyError(f"la source a changé depuis la lecture de la carte : {source.name}")

    for t in targets:
        t.parent.mkdir(parents=True, exist_ok=True)
    present = [t for t in targets if t.exists()]           # copie finie juste avant une coupure : relue, pas refaite
    temp = {t: t.with_name(f".{t.name}.theia-ingest-part") for t in targets if t not in present}
    outs = []
    try:
        h, got = hashlib.sha256(), 0
        with open(source, "rb", buffering=0) as src:
            unchanged(os.fstat(src.fileno()))
            outs = [open(p, "wb") for p in temp.values()]
            while block := src.read(BLOCK):
                if stop():
                    raise Stopped
                h.update(block)
                got += len(block)
                for out in outs:
                    out.write(block)
                progress("copy", len(block))
            unchanged(os.fstat(src.fileno()))
        if got != size:
            raise CopyError(f"lecture incomplète : {source.name} ({got} octets sur {size})")
        for out in outs:
            out.flush()
            os.fsync(out.fileno())
            out.close()
        expected = h.hexdigest()
        for t in targets:
            if digest(temp.get(t, t), stop, lambda n: progress("verify", n)) != expected:
                raise CopyError(f"un fichier différent existe déjà : {t}" if t in present else f"copie différente de la source : {t}")
        for t, p in temp.items():
            os.utime(p, ns=(mtime_ns, mtime_ns))
            os.rename(p, t)
            _sync_dir(t.parent)
        return expected
    finally:
        for out in outs:
            try:
                out.close()
            except OSError:
                pass                           # disque plein ou débranché : l'erreur d'origine est déjà en route
        for p in temp.values():
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def manifest(folder: str, entries: list[tuple[str, str]]) -> str:
    """Liste au format de `sha256sum -c`, à lancer depuis le dossier qui contient `folder`."""
    lines = []
    for sha, rel in entries:
        name = f"{folder}/{rel}"
        escaped = name.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")
        lines.append(f"{chr(92) if escaped != name else ''}{sha}  {escaped}\n")
    return "".join(lines)
