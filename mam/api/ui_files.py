"""Interface web : fichiers servis sous une adresse qui porte leur version (/ui/v/<empreinte>/…). Le navigateur les garde
sans les revérifier ; après une mise à jour, l'adresse change et il prend les nouveaux. Seule la page d'entrée est
revérifiée à chaque ouverture. Une page restée ouverte pendant une mise à jour (ancienne empreinte) reçoit les fichiers
actuels, sans mise en cache.

Les fichiers texte sont compressés une seule fois, puis gardés en mémoire (environ 0,5 Mo) : les recompresser à chaque envoi
occupait tout le processeur quand beaucoup de navigateurs s'ouvraient juste après une mise à jour."""
import gzip
import hashlib
import mimetypes
import re
from pathlib import Path

from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.responses import HTMLResponse, Response

IMMUTABLE = "public, max-age=31536000, immutable"
COMPRESSED = (".js", ".css", ".svg", ".json")


def fingerprint(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()[:16]


class UiFiles(StaticFiles):
    def __init__(self, directory: Path):
        super().__init__(directory=directory, html=True)
        self.version = fingerprint(directory)
        self.compressed = {p.relative_to(directory).as_posix(): None for p in directory.rglob("*")
                           if p.is_file() and p.suffix in COMPRESSED}        # chemin → contenu gzip, au premier envoi
        self.root = directory
        self.index = re.sub(r'(href|src)="((?:css|js)/)', rf'\1="v/{self.version}/\2',
                            (directory / "index.html").read_text(encoding="utf-8"))

    async def get_response(self, path: str, scope):
        if path in (".", "", "index.html") and scope["method"] in ("GET", "HEAD"):
            return HTMLResponse(self.index)
        versioned = re.fullmatch(r"v/([0-9a-f]{16})/(.+)", path.replace("\\", "/"))
        if versioned and versioned[1] == self.version and versioned[2] in self.compressed and scope["method"] in ("GET", "HEAD"):
            headers = Headers(scope=scope)
            # Navigateur qui a déjà le fichier (If-None-Match) ou qui n'accepte pas gzip : chemin habituel.
            if "gzip" in headers.get("accept-encoding", "") and not {"if-none-match", "if-modified-since", "range"} & set(headers.keys()):
                return self.from_memory(versioned[2])
        response = await super().get_response(versioned[2] if versioned else path, scope)
        if versioned and versioned[1] == self.version and response.status_code in (200, 304):
            response.headers["Cache-Control"] = IMMUTABLE
        return response

    def from_memory(self, name: str) -> Response:
        data = self.compressed[name]
        if data is None:
            data = self.compressed[name] = gzip.compress((self.root / name).read_bytes(), 9, mtime=0)
        kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
        return Response(data, media_type=kind, headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding", "Cache-Control": IMMUTABLE})
