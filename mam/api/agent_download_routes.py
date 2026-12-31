"""Installeurs de l'agent d'ingest (/integrations/ingest-agent), livrés avec Theia (mam/integrations/ingest-agent). Publics, comme les panneaux Adobe :
ni compte, ni jeton, ni adresse de ce serveur. Les refaire : ingest-agent/docs/installation.md."""
import re
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

router = APIRouter(prefix="/integrations/ingest-agent", tags=["integrations"])
SOURCE = Path(__file__).resolve().parent.parent / "integrations" / "ingest-agent"
NAME = re.compile(r"theia-ingest-(\d+\.\d+\.\d+)-(windows|macos|linux)-(x64|x86_64|arm64)(-setup\.exe|(-beta)?(\.pkg|\.tar\.gz))")
SYSTEMS = ("windows", "macos", "linux")


class InstallerOut(BaseModel):
    system: str = Field(description="windows, macos ou linux")
    arch: str = Field(description="x64, x86_64 ou arm64")
    version: str
    beta: bool = Field(description="bêta : macOS")
    filename: str
    size_bytes: int


@lru_cache
def installers() -> dict[str, InstallerOut]:
    found = [(NAME.fullmatch(p.name), p) for p in SOURCE.iterdir()] if SOURCE.is_dir() else []
    rows = [InstallerOut(system=m[2], arch=m[3], version=m[1], beta=m[2] == "macos", filename=p.name, size_bytes=p.stat().st_size) for m, p in found if m]
    return {r.filename: r for r in sorted(rows, key=lambda r: (SYSTEMS.index(r.system), r.arch))}


@router.get("", response_model=list[InstallerOut])
def list_installers() -> list[InstallerOut]:
    """Installeurs de l'agent d'ingest fournis par ce Theia."""
    return list(installers().values())


@router.get("/{filename}", response_class=FileResponse)
def download_installer(filename: str) -> FileResponse:
    """Télécharge un installeur de la liste."""
    if filename not in installers():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "installeur introuvable")
    return FileResponse(SOURCE / filename, filename=filename, media_type="application/octet-stream",
                        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})
