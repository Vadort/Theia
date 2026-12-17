"""Limite d'espace des médias dans le stockage objet (MinIO) : MINIO_MAX_SIZE (ex. 500g, 2t ; 0 ou vide : sans limite).

Volume occupé = originaux déposés ou reçus par l'ingest (hors médias indexés sur un stockage SMB/NFS, jamais copiés),
anciennes versions conservées et dérivés produits (vignettes, proxys, formes d'onde, pivots). Calculé en SQL (sommes
des tailles enregistrées, aucune liste d'objets), mis en cache QUOTA_TTL_SECONDS par processus.

Limite atteinte : nouveaux dépôts, nouvelles versions et nouveaux enregistrements d'ingest vers le stockage objet
refusés avec un message clair (HTTP 507 pour l'API ; « REC impossible » sur la source). Les médias déjà acceptés
gardent leurs traitements (vignettes, proxys) : jamais de média à moitié traité. Un enregistrement en cours va
jusqu'au bout. Alerte Prometheus à 80 % (MamObjectStorageNearlyFull, mam_object_storage_*_bytes)."""
import re
import threading
import time

from sqlalchemy import func, select

UNITS = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4}
SIZE_RE = re.compile(r"^\s*(\d{1,9})\s*([kmgt]?)(?:i?b)?\s*$", re.IGNORECASE)
QUOTA_TTL_SECONDS = 30

_lock = threading.Lock()
_cache: tuple[float, int] | None = None


def parse_size(value: str | None) -> int:
    """« 500g » → octets ; 0, vide ou None : sans limite (0). ValueError si la valeur est illisible."""
    if value is None or not str(value).strip():
        return 0
    m = SIZE_RE.match(str(value))
    if not m:
        raise ValueError(f"MINIO_MAX_SIZE illisible : « {value} » (ex. 500g, 2t ; 0 : sans limite)")
    return int(m.group(1)) * UNITS[m.group(2).lower()]


def human(n: int) -> str:
    for unit, size in (("To", 1024 ** 4), ("Go", 1024 ** 3), ("Mo", 1024 ** 2)):
        if n >= size:
            return f"{n / size:.1f} {unit}".replace(".", ",")
    return f"{n} octets"


def used_bytes(db) -> int:
    """Octets occupés dans le stockage objet, d'après les tailles enregistrées en base."""
    from mam.models import Asset, AssetVersion, Derivative
    originals = db.scalar(select(func.coalesce(func.sum(Asset.size_bytes), 0)).where(Asset.storage_id.is_(None)))
    versions = db.scalar(select(func.coalesce(func.sum(AssetVersion.size_bytes), 0)))
    derived = db.scalar(select(func.coalesce(func.sum(Derivative.size_bytes), 0))
                        .where(Derivative.uses_original.is_(False)))
    return int(originals or 0) + int(versions or 0) + int(derived or 0)


def cached_used(db, clock=time.monotonic) -> int:
    global _cache
    with _lock:
        now = clock()
        if _cache is None or now - _cache[0] >= QUOTA_TTL_SECONDS:
            _cache = (now, used_bytes(db))
        return _cache[1]


def note(n: int) -> None:
    """Ajoute un dépôt accepté au volume en cache : une rafale de dépôts ne dépasse pas la limite en attendant le
    prochain calcul."""
    global _cache
    with _lock:
        if _cache is not None:
            _cache = (_cache[0], _cache[1] + max(0, int(n)))


def reset() -> None:
    global _cache
    with _lock:
        _cache = None


def limit_bytes() -> int:
    from mam.config import get_settings
    return get_settings().minio_max_bytes


def refusal(db, incoming: int = 0, limit: int | None = None) -> str | None:
    """Message de refus si `incoming` octets de plus dépasseraient la limite (MINIO_MAX_SIZE par défaut) ; None si
    c'est possible (ou sans limite)."""
    limit = limit_bytes() if limit is None else limit
    if not limit:
        return None
    used = cached_used(db)
    if used + max(0, int(incoming)) <= limit:
        return None
    return (f"espace des médias plein : {human(used)} utilisés sur {human(limit)} autorisés (MINIO_MAX_SIZE)"
            + (f", ce fichier fait {human(incoming)}" if incoming else "")
            + ". Supprimer des médias ou augmenter la limite (scripts/install.sh --minio-max-size).")
