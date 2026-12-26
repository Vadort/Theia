"""Fichiers des assets indexés en place sur un stockage SMB/NFS.

Clé d'un tel original : « storages/<storage_id>/<chemin relatif> ». `RoutingStorage` se place devant le
stockage objet : ces clés sont lues sur le montage (STORAGE_MOUNT_ROOT/<storage_id>/…), les autres dans S3.
Garanties : jamais d'écriture ni de suppression sur un stockage réseau par cette voie (supprimer un asset
ne supprime pas le fichier physique) ; aucun chemin ne peut sortir du montage (« .. », liens symboliques) ;
un stockage non monté est signalé comme indisponible, jamais lu comme un dossier vide."""
import logging
import os
import re
import shutil
import uuid
from typing import BinaryIO

from mam.storage import ObjectNotFound, RangeNotSatisfiable, StorageError, StoredObject

log = logging.getLogger("mam.storages")
PREFIX = "storages/"
CHUNK = 256 * 1024
RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")


class StorageUnavailable(StorageError):
    """Stockage réseau non monté ou injoignable."""


def archived_in_place(storage, rel: str, size: int | None) -> dict | None:
    """État « archivé » d'un média trouvé sur un stockage déclaré comme archive : l'original y reste, « Restaurer » le copie dans Theia."""
    if not storage.archived:
        return None
    from datetime import datetime, timezone
    return {"kind": "storage", "storage_id": str(storage.id), "target": storage.name, "path": rel, "size": size,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "run_id": None}


def external_key(storage_id: uuid.UUID, rel_path: str) -> str:
    return f"{PREFIX}{storage_id}/{rel_path}"


def parse_key(key: str) -> tuple[uuid.UUID, str] | None:
    if not key.startswith(PREFIX):
        return None
    sid, _, rel = key[len(PREFIX):].partition("/")
    try:
        return uuid.UUID(sid), rel
    except ValueError:
        raise ObjectNotFound(key) from None


def mount_dir(root: str, storage_id: uuid.UUID) -> str:
    return os.path.join(root, str(storage_id))


def is_mounted(root: str, storage_id: uuid.UUID, require_mount: bool = True) -> bool:
    path = mount_dir(root, storage_id)
    return os.path.isdir(path) and (os.path.ismount(path) or not require_mount)


def resolve(root: str, storage_id: uuid.UUID, rel_path: str, require_mount: bool = True) -> str:
    """Chemin absolu d'un fichier du stockage, vérifié : dans le montage, sans échappement."""
    base = mount_dir(root, storage_id)
    if not is_mounted(root, storage_id, require_mount):
        raise StorageUnavailable("stockage réseau non monté")
    if not rel_path or rel_path.startswith("/") or "\x00" in rel_path:
        raise ObjectNotFound(rel_path)
    real_base = os.path.realpath(base)
    path = os.path.realpath(os.path.join(base, rel_path))
    if os.path.commonpath([real_base, path]) != real_base or path == real_base:
        raise ObjectNotFound(rel_path)                            # « .. » ou lien sortant du montage
    return path


class RoutingStorage:
    """Stockage objet + stockages réseau, même interface que S3Storage."""

    def __init__(self, s3, mount_root: str, require_mount: bool = True):
        self.s3 = s3
        self.mount_root = mount_root
        self.require_mount = require_mount

    def __getattr__(self, name):                                  # ping, ensure_bucket… : stockage objet
        return getattr(self.s3, name)

    def _path(self, key: str) -> str | None:
        parsed = parse_key(key)
        if parsed is None:
            return None
        return resolve(self.mount_root, parsed[0], parsed[1], self.require_mount)

    def put(self, key: str, fileobj: BinaryIO, content_type: str) -> None:
        if key.startswith(PREFIX):
            raise StorageError("écriture sur un stockage réseau interdite par cette voie")
        self.s3.put(key, fileobj, content_type)

    def probe_source(self, key: str, expires: int = 300) -> str:
        """Source lisible directement par ffprobe : chemin du fichier sur le stockage réseau monté (aucune
        copie), sinon URL signée du stockage objet."""
        path = self._path(key)
        if path is None:
            return self.s3.probe_source(key, expires)
        if not os.path.isfile(path):
            raise ObjectNotFound(key)
        return path

    def version(self, key: str) -> tuple[str, int]:
        """Version et taille : ETag du stockage objet ; date, taille et numéro du fichier sur un stockage réseau."""
        path = self._path(key)
        if path is None:
            return self.s3.version(key)
        try:
            st = os.stat(path)
        except FileNotFoundError as exc:
            raise ObjectNotFound(key) from exc
        except OSError as exc:
            raise StorageUnavailable(f"lecture impossible sur le stockage réseau : {exc.strerror}") from exc
        return f"{st.st_mtime_ns}-{st.st_size}-{st.st_ino}", st.st_size

    def download(self, key: str, fileobj: BinaryIO) -> None:
        path = self._path(key)
        if path is None:
            return self.s3.download(key, fileobj)
        try:
            with open(path, "rb") as src:
                shutil.copyfileobj(src, fileobj, CHUNK)
        except FileNotFoundError as exc:
            raise ObjectNotFound(key) from exc
        except OSError as exc:
            raise StorageUnavailable(f"lecture impossible sur le stockage réseau : {exc.strerror}") from exc

    def open(self, key: str, byte_range: str | None = None) -> StoredObject:
        path = self._path(key)
        if path is None:
            return self.s3.open(key, byte_range)
        try:
            fh = open(path, "rb")
            total = os.fstat(fh.fileno()).st_size
        except FileNotFoundError as exc:
            raise ObjectNotFound(key) from exc
        except OSError as exc:
            raise StorageUnavailable(f"lecture impossible sur le stockage réseau : {exc.strerror}") from exc
        start, end, content_range = 0, total - 1, None
        if byte_range:
            m = RANGE_RE.fullmatch(byte_range)
            if not m or (m.group(1) == "" and m.group(2) == ""):
                fh.close()
                raise RangeNotSatisfiable(byte_range)
            if m.group(1) == "":
                start, end = max(total - int(m.group(2)), 0), total - 1
            else:
                start, end = int(m.group(1)), min(int(m.group(2)) if m.group(2) else total - 1, total - 1)
            if start >= total or start > end:
                fh.close()
                raise RangeNotSatisfiable(byte_range)
            content_range = f"bytes {start}-{end}/{total}"
        fh.seek(start)
        remaining = end - start + 1 if total else 0

        def chunks():
            nonlocal remaining
            while remaining > 0:
                data = fh.read(min(CHUNK, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data
        return StoredObject(chunks(), end - start + 1 if total else 0, content_range, fh.close)

    def delete(self, key: str) -> None:
        if key.startswith(PREFIX):
            log.info("asset indexé en place supprimé : fichier physique conservé", extra={"key_prefix": key.split("/")[1]})
            return
        self.s3.delete(key)
