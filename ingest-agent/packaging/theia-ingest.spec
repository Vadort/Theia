# PyInstaller : l'agent avec son propre Python. À lancer par les scripts build de chaque système.
import sys
from pathlib import Path

sys.path.insert(0, str(Path(SPECPATH).parent))
from theia_ingest import __version__

root = Path(SPECPATH).parent
a = Analysis([str(root / "packaging/entry.py")], pathex=[str(root)], datas=[(str(root / "theia_ingest/ui"), "theia_ingest/ui"), (str(root / "LICENSE"), ".")],
             excludes=["tkinter", "unittest", "pydoc"])
pyz = PYZ(a.pure)


def exe(name, console):
    return EXE(pyz, a.scripts, exclude_binaries=True, name=name, console=console, upx=False)


if sys.platform == "win32":
    # Deux programmes : sans fenêtre noire pour l'agent, avec console pour la ligne de commande.
    programs = [exe("theia-ingest-agent", False), exe("theia-ingest", True)]
else:
    programs = [exe("theia-ingest", True)]
COLLECT(*programs, a.binaries, a.datas, name="theia-ingest", upx=False)
