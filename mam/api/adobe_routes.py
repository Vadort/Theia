"""Panneaux Premiere Pro et After Effects (/integrations/*.ccx) : extensions UXP préparées pour ce serveur. Son manifeste n'autorise que l'adresse
de ce Theia ; elle ne contient ni compte ni jeton (chaque monteur colle le sien)."""
import io
import json
import re
import zipfile
from pathlib import Path

from fastapi import APIRouter, Request, Response

from mam.config import get_settings

router = APIRouter(tags=["integrations"])
SOURCE = Path(__file__).resolve().parent.parent / "integrations" / "adobe"
# Même panneau pour les deux : seuls changent le fichier du logiciel (désigné par host.js) et le manifeste.
APPS = {"premiere": {"app": "premierepro", "minVersion": "25.6.0"}, "aftereffects": {"app": "aftereffects", "minVersion": "27.1.0"}}
ORIGIN = re.compile(r"https?://[A-Za-z0-9.\-]{1,253}(:\d{1,5})?")


def build(origins: list[str], name: str = "premiere") -> bytes:
    manifest = json.loads((SOURCE / "manifest.json").read_text())
    manifest.update(id=f"org.theia.{name}", host=APPS[name])
    manifest["requiredPermissions"]["network"]["domains"] = origins
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(p for p in SOURCE.iterdir() if p.is_file()):
            if path.stem in APPS and path.stem != name:
                continue
            body = path.read_text()
            if path.name == "manifest.json":
                body = json.dumps(manifest, ensure_ascii=False, indent=2)
            elif path.name == "config.js":
                body = f"module.exports = {{ server: {json.dumps(origins[0])} }};\n"
            elif path.name == "host.js":
                body = f"module.exports = require('./{name}.js').host;\n"
            z.writestr(path.name, body)
    return out.getvalue()


def _panel(request: Request, name: str) -> Response:
    here = f"{request.url.scheme}://{request.url.netloc}"
    origins = list(dict.fromkeys(o for o in (get_settings().public_url, here) if ORIGIN.fullmatch(o)))
    return Response(build(origins or ["http://localhost:8000"], name), media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="theia-{name}.ccx"', "Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})


@router.get("/integrations/premiere.ccx")
def premiere_panel(request: Request) -> Response:
    """Extension à installer d'un double-clic (Premiere Pro 25.6 ou plus récent)."""
    return _panel(request, "premiere")


@router.get("/integrations/aftereffects.ccx")
def aftereffects_panel(request: Request) -> Response:
    """Extension à installer d'un double-clic (After Effects 27.1 ou plus récent ; bêta tant qu'Adobe n'ouvre pas les panneaux UXP ailleurs)."""
    return _panel(request, "aftereffects")
