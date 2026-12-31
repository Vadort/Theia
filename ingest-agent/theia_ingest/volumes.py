"""Cartes et disques amovibles branchés sur le poste."""
import os
import re
import string
import sys
from pathlib import Path

from theia_ingest import cards


def _linux(table: str) -> list[Path]:
    found = []
    for line in table.splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        mount = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[1])    # espaces notés \040
        if mount.startswith(("/run/media/", "/media/")):
            found.append(Path(mount))
    return found


def _windows() -> list[tuple[Path, str]]:
    import ctypes
    kernel, removable, fixed = ctypes.windll.kernel32, 2, 3
    kernel.SetErrorMode(1)                     # un lecteur de cartes vide ne doit pas ouvrir de fenêtre « insérez un disque »
    system, mask, found = os.environ.get("SystemDrive", "C:").upper(), kernel.GetLogicalDrives(), []
    for i, letter in enumerate(string.ascii_uppercase):
        root = f"{letter}:\\"
        kind = kernel.GetDriveTypeW(root) if mask >> i & 1 else 0
        if kind not in (removable, fixed) or not os.path.isdir(root):
            continue
        # Certains lecteurs rapides (CFexpress, XQD) et les SSD de tournage se déclarent « fixes » : montrés si une caméra est reconnue.
        if kind == fixed and (letter + ":" == system or not cards.detect(Path(root))):
            continue
        label = ctypes.create_unicode_buffer(261)
        kernel.GetVolumeInformationW(root, label, 261, None, None, None, None, 0)
        found.append((Path(root), f"{label.value} ({letter}:)" if label.value else root))
    return found


def plugged() -> list[tuple[Path, str]]:
    """Chemin et nom de chaque volume."""
    try:
        if sys.platform == "linux":
            return [(p, p.name) for p in _linux(Path("/proc/mounts").read_text(encoding="utf-8", errors="surrogateescape"))]
        if sys.platform == "darwin":
            return [(p, p.name) for p in Path("/Volumes").iterdir() if os.path.ismount(p) and not p.is_symlink()]
        if sys.platform == "win32":
            return _windows()
    except (OSError, cards.CardError):
        pass                                   # carte retirée pendant la lecture : revue à la prochaine demande
    return []
