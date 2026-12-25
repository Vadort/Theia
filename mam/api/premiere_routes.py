"""Panneau Premiere Pro (/integrations/premiere.ccx) : extension UXP préparée pour ce serveur. Son manifeste n'autorise que l'adresse
de ce Theia ; elle ne contient ni compte ni jeton (chaque monteur colle le sien)."""
import io
import json
import re
import zipfile
from pathlib import Path

from fastapi import APIRouter, Request, Response

from mam.config import get_settings

router = APIRouter(tags=["integrations"])
SOURCE = Path(__file__).resolve().parent.parent / "integrations" / "premiere"
ORIGIN = re.compile(r"https?://[A-Za-z0-9.\-]{1,253}(:\d{1,5})?")


def build(origins: list[str]) -> bytes:
    manifest = json.loads((SOURCE / "manifest.json").read_text())
    manifest["requiredPermissions"]["network"]["domains"] = origins
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(p for p in SOURCE.iterdir() if p.is_file()):
            body = path.read_text()
            if path.name == "manifest.json":
                body = json.dumps(manifest, ensure_ascii=False, indent=2)
            elif path.name == "config.js":
                body = f"module.exports = {{ server: {json.dumps(origins[0])} }};\n"
            z.writestr(path.name, body)
    return out.getvalue()


@router.get("/integrations/premiere.ccx")
def premiere_panel(request: Request) -> Response:
    """Extension à installer d'un double-clic (Premiere Pro 25.6 ou plus récent)."""
    here = f"{request.url.scheme}://{request.url.netloc}"
    origins = list(dict.fromkeys(o for o in (get_settings().public_url, here) if ORIGIN.fullmatch(o)))
    return Response(build(origins or ["http://localhost:8000"]), media_type="application/octet-stream",
                    headers={"Content-Disposition": 'attachment; filename="theia-premiere.ccx"', "Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})
