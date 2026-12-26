"""Projets de montage Premiere Pro, After Effects et DaVinci Resolve.

Un projet est un asset ordinaire (dossier, droits, versions, téléchargement). `asset_links` garde la fiche d'où il a été
déposé et les fichiers de son dossier ; rien n'est relié automatiquement. Les LUT d'un projet Resolve sont des pièces jointes
du projet, sans fiche. À l'indexation, les noms des médias utilisés sont lus pour information. Le projet n'est jamais exécuté
ni modifié : lecture d'octets seulement, bornée en taille (fichier venu de l'extérieur, éventuellement compressé)."""
from __future__ import annotations

import logging
import re
import tempfile
import uuid
import zipfile
import zlib
from datetime import datetime
from urllib.parse import unquote

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.orm import Session

from mam.mediatypes import EXTRA_TYPES, extension, is_media_name
from mam.models import Asset, AssetLink

log = logging.getLogger(__name__)

# Extension → logiciel affiché.
PROJECT_KINDS = {"prproj": "Premiere Pro", "aep": "After Effects", "aepx": "After Effects", "drp": "DaVinci Resolve"}
LUT_KINDS = {"cube", "3dl", "cdl", "ale"}       # étalonnage et liste de plans Avid (ALE) : pièces jointes d'un projet Resolve (`source` = LUT_SOURCE)
LUT_SOURCE = "LUT"
MAX_PATH = 1000
MAX_FILE = 2 * 1024 ** 3                 # au-delà : projet gardé, médias non cherchés
MAX_READ = 512 * 1024 ** 2               # octets lus après décompression, tout compris
MAX_MEMBERS = 5000
MAX_NAMES = 2000
CHUNK = 1024 * 1024
OVERLAP = 1024                           # un nom coupé entre deux blocs est retrouvé
_EXTS = "|".join(sorted((e for e in EXTRA_TYPES if is_media_name(f"x.{e}")), key=len, reverse=True)) + "|jpg|jpeg|png|gif|bmp|psd|ai"
_MEDIA = re.compile(rf"\.(?:{_EXTS})(?![\w.])", re.IGNORECASE)
_CUT = re.compile(r"[/\\<>\"|:*?\x00-\x1f\x7f\ufffd]")      # séparateurs de chemin, balises, guillemets, octets de contrôle
MAX_NAME = 200


def kind_of(filename: str | None) -> str | None:
    """Logiciel d'un fichier de projet, d'après son extension ; None : pas un projet."""
    return PROJECT_KINDS.get(extension(filename or ""))


def not_sendable(asset) -> str | None:
    """Raison de refuser « Send to » ou un workflow : un projet de montage n'est pas un média ; sinon None."""
    software = kind_of(asset.filename) if asset is not None else None
    return f"« {asset.filename} » est un projet {software} : ni « Send to » ni workflow" if software else None


SELFTEST_FILE = "theia-selftest.y4m"     # vidéo du test d'installation (mam.selftest) : ne déclenche aucun workflow


def media_only():
    """Condition SQL : tout asset sauf les projets de montage et la vidéo du test d'installation (candidats des workflows)."""
    return and_(Asset.filename != SELFTEST_FILE, *(~Asset.filename.ilike(f"%.{ext}") for ext in PROJECT_KINDS))


def names_in(chunks) -> list[str]:
    """Noms de fichiers médias cités dans un flux d'octets, dans l'ordre, sans doublon (casse indifférente)."""
    found: dict[str, str] = {}
    tail = b""
    for data in chunks:
        first, data = not tail, tail + data
        for text in _texts(data):
            for m in _MEDIA.finditer(text):
                start = max(0, m.start() - MAX_NAME)
                name = _CUT.split(text[start:m.end()])[-1]
                if not first and m.end() - len(name) < 8:        # peut-être coupé : déjà lu entier dans le bloc précédent
                    continue
                name = _CUT.split(unquote(name))[-1].strip()
                if not name.startswith(".") and len(found) < MAX_NAMES:
                    found.setdefault(name.lower(), name)
        tail = data[-OVERLAP:]
    return list(found.values())


def _texts(data: bytes) -> list[str]:
    texts = [data.decode("utf-8", "replace").replace("&amp;", "&").replace("&apos;", "'")]
    if data.count(b"\x00") > len(data) // 8:                     # texte sur deux octets (projets écrits sous Windows)
        texts += [data[i:].decode(enc, "replace") for enc in ("utf-16-le", "utf-16-be") for i in (0, 1)]
    return texts


def _bounded(read, budget: list[int]):
    while budget[0] > 0:
        data = read(min(CHUNK, budget[0]))
        if not data:
            return
        budget[0] -= len(data)
        yield data


def _gunzip(f):
    d = zlib.decompressobj(31)
    pending = b""

    def read(n: int) -> bytes:
        nonlocal pending
        while not d.eof:
            pending = pending or f.read(CHUNK)
            if not pending:
                return b""
            out = d.decompress(pending, n)
            pending = d.unconsumed_tail
            if out:
                return out
        return b""
    return read


def cited_media(f) -> list[str]:
    """Médias cités par un fichier de projet ouvert en lecture : .prproj (XML compressé), .drp (archive ZIP), .aep, XML…"""
    head = f.read(4)
    f.seek(0)
    budget = [MAX_READ]
    if head[:2] == b"\x1f\x8b":
        return names_in(_bounded(_gunzip(f), budget))
    if head == b"PK\x03\x04":
        out: dict[str, str] = {}
        with zipfile.ZipFile(f) as z:
            for info in z.infolist()[:MAX_MEMBERS]:
                if budget[0] <= 0 or info.is_dir() or info.flag_bits & 1:      # bit 1 : membre chiffré
                    continue
                with z.open(info) as member:
                    for name in names_in(_bounded(member.read, budget)):
                        out.setdefault(name.lower(), name)
        return list(out.values())[:MAX_NAMES]
    return names_in(_bounded(f.read, budget))


def read_project(storage, asset: Asset) -> dict | None:
    """{software, media} d'un projet, pour sa fiche technique ; `media` None : fichier illisible ou trop gros."""
    kind = kind_of(asset.filename)
    if kind is None:
        return None
    media = None
    if asset.size_bytes <= MAX_FILE:
        with tempfile.NamedTemporaryFile(prefix="mam-projet-") as tmp:
            storage.download(asset.storage_key, tmp)             # erreur de stockage : tâche retentée
            tmp.flush()
            tmp.seek(0)
            try:
                media = cited_media(tmp)
            except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError, ValueError, OSError) as exc:
                log.warning("projet illisible : médias utilisés inconnus", extra={"event": "project_unreadable", "asset_id": str(asset.id),
                                                                           "error": " ".join(str(exc).split())[:200]})
    return {"software": kind, "media": media}


# --- Arborescence du projet -----------------------------------------------------------------------------------------

def clean_path(raw: str) -> str:
    """Place d'un fichier dans le dossier du projet (« Audio/voix.wav »). Lève ValueError : chemin absolu, remontée, trop long."""
    parts = raw.replace("\\", "/").split("/")
    if not raw or len(raw) > MAX_PATH or any(p.strip() in ("", ".", "..") or re.search(r'[\x00-\x1f\x7f:*?"<>|]', p) for p in parts):
        raise ValueError("chemin invalide dans le dossier du projet")
    return "/".join(p.strip() for p in parts)


def tree(project: Asset, rows: list[tuple], own: str | None) -> list[tuple]:
    """[(chemin, asset ou LUT)] du dossier du projet : chemins gardés au dépôt ; sinon médias dans « Médias »."""
    out: list[tuple] = []
    used: set[str] = set()
    for asset, path in [(project, own), *rows]:
        if not path:
            name = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]', "_", asset.filename).strip(". ") or str(asset.id)
            root = asset.id == project.id or extension(name) in PROJECT_KINDS
            path = name if root else f"Médias/{name}"
        stem, dot, ext = path.rpartition(".")
        candidate, n = path, 2
        while candidate.lower() in used:
            candidate = f"{stem} ({n}){dot}{ext}" if dot and "/" not in ext else f"{path} ({n})"
            n += 1
        used.add(candidate.lower())
        out.append((candidate, asset))
    return out


class _Pipe:
    """Fichier en écriture seule dont le contenu part au fur et à mesure (archive ZIP jamais écrite sur disque)."""

    def __init__(self):
        self.parts: list[bytes] = []

    def write(self, data) -> int:
        self.parts.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        data, self.parts = b"".join(self.parts), []
        return data


def zip_stream(storage, files: list[tuple[str, str, datetime | None]]):
    """Archive ZIP (sans compression) de [(chemin, clé de stockage, date)], produite en flux. Un fichier absent du stockage
    n'interrompt pas l'envoi : il est nommé dans « FICHIERS MANQUANTS.txt », à la fin de l'archive."""
    from mam.storage import StorageError
    pipe, missing = _Pipe(), []
    with zipfile.ZipFile(pipe, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
        for path, key, when in files:
            try:
                obj = storage.open(key)
            except StorageError:
                missing.append(path)
                log.warning("fichier absent de l'archive d'un projet", extra={"event": "project_zip_missing", "key": key})
                continue
            try:
                info = zipfile.ZipInfo(path, (when.timetuple()[:6] if when and when.year >= 1980 else (1980, 1, 1, 0, 0, 0)))
                with z.open(info, "w", force_zip64=True) as f:
                    for chunk in obj.chunks:
                        f.write(chunk)
                        yield pipe.take()
            finally:
                obj.close()
        if missing:
            z.writestr("FICHIERS MANQUANTS.txt", "\n".join(missing) + "\n")
    yield pipe.take()


# --- Liens ----------------------------------------------------------------------------------------------------------

def pair(a: Asset, b: Asset) -> tuple[uuid.UUID, uuid.UUID]:
    """(document, média) : le projet d'abord s'il y en a un seul ; sinon l'ordre des identifiants (jamais deux liens)."""
    pa, pb = kind_of(a.filename) is not None, kind_of(b.filename) is not None
    if pa != pb:
        return (a.id, b.id) if pa else (b.id, a.id)
    return (a.id, b.id) if str(a.id) < str(b.id) else (b.id, a.id)


def link(db: Session, a: Asset, b: Asset, path: str | None = None) -> bool:
    """Relie deux assets ; False si rien n'a changé. `path` : place de `b` dans le dossier du projet `a` (de `a` lui-même si
    b est a : seul lien d'un asset vers lui-même, jamais affiché)."""
    doc, media = (a.id, b.id) if path else pair(a, b)
    row = db.get(AssetLink, (doc, media))
    if row is None and path:
        unlink(db, a.id, b.id)
    if row is None:
        db.add(AssetLink(document_id=doc, media_id=media, path=path))
        return True
    if path and row.path != path:
        row.path = path
        return True
    return False


def unlink(db: Session, a: uuid.UUID, b: uuid.UUID) -> bool:
    return db.execute(delete(AssetLink).where(or_((AssetLink.document_id == a) & (AssetLink.media_id == b),
                                                  (AssetLink.document_id == b) & (AssetLink.media_id == a)))).rowcount > 0


def linked(db: Session, asset: Asset) -> list[tuple[Asset, AssetLink]]:
    """Projet : fichiers de son dossier (liens avec un chemin ; la fiche d'où il a été déposé n'en fait pas partie). Autre
    asset : projets déposés depuis sa fiche ou dont il est un fichier."""
    if kind_of(asset.filename):
        on = (AssetLink.document_id == asset.id) & (AssetLink.media_id == Asset.id) & AssetLink.path.is_not(None)
    else:
        on = (AssetLink.media_id == asset.id) & (AssetLink.document_id == Asset.id)
    out = [(a, ln) for a, ln in db.execute(select(Asset, AssetLink).join(AssetLink, on).where(Asset.id != asset.id))]
    return sorted(out, key=lambda r: (kind_of(r[0].filename) is None, (r[0].title or "").lower()))

