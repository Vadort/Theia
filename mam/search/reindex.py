"""Reconstruction de l'index Elasticsearch depuis PostgreSQL (source de vérité).

Deux modes :
- `rebuild` (complet, sans interruption) : nouvel index physique rempli depuis PostgreSQL, bascule
  atomique de l'alias, puis rattrapage des changements survenus pendant la construction, et
  suppression des anciens index. À utiliser après un changement de mapping ou une perte d'index.
- `repair` (différentiel, en place) : compare les versions indexées à celles de PostgreSQL ;
  indexe les manquants et les périmés, supprime les documents d'assets disparus. Usage périodique
  (tâche planifiée, cron du nœud) : répare les synchronisations abandonnées (Elasticsearch indisponible, etc.).

Les versions externes (`assets.version`, `external_gte`) garantissent qu'aucune de ces opérations
ne peut écraser un document plus récent écrit en parallèle par search-sync.
"""
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from mam.models import Asset, Folder
from mam.search.index import MAPPING_VERSION, SearchIndex, build_document, field_definitions

log = logging.getLogger("mam.search.reindex")
LOCK_KEY = "mam:lock:reindex"


class ReindexError(Exception):
    """Reconstruction interrompue ; l'alias n'a pas été modifié."""


@dataclass
class ReindexReport:
    mode: str
    indexed: int = 0
    updated: int = 0
    deleted: int = 0
    unchanged: int = 0
    errors: list[str] = field(default_factory=list)
    new_index: str | None = None
    removed_indices: list[str] = field(default_factory=list)
    seconds: float = 0.0

    def summary(self) -> str:
        parts = [f"mode={self.mode}", f"indexés={self.indexed}", f"mis à jour={self.updated}",
                 f"supprimés={self.deleted}", f"inchangés={self.unchanged}", f"erreurs={len(self.errors)}",
                 f"durée={self.seconds:.1f}s"]
        if self.new_index:
            parts.append(f"index={self.new_index}")
        return " ".join(parts)


def iter_batches(db: Session, batch_size: int):
    """Assets par lots, pagination par clé (stable, mémoire bornée), dérivés préchargés."""
    folders = {f.id: f for f in db.scalars(select(Folder))}
    last = None
    while True:
        query = select(Asset).options(selectinload(Asset.derivatives)).order_by(Asset.id).limit(batch_size)
        if last is not None:
            query = query.where(Asset.id > last)
        assets = list(db.scalars(query))
        if not assets:
            return
        yield [(a, folders.get(a.folder_id)) for a in assets]
        last = assets[-1].id
        db.expunge_all()  # libère la mémoire entre deux lots


def repair(session_factory, index: SearchIndex, batch_size: int = 500, target: str | None = None) -> ReindexReport:
    """Remet l'index (ou `target`) en accord avec PostgreSQL, sans le recréer."""
    started = time.monotonic()
    report = ReindexReport(mode="repair")
    indexed = index.scan_versions(target)
    seen: set[str] = set()
    with session_factory() as db:
        defs = field_definitions(db)
        for batch in iter_batches(db, batch_size):
            docs = []
            for asset, folder in batch:
                key = str(asset.id)
                seen.add(key)
                current = indexed.get(key)
                if current is not None and current >= asset.version:
                    report.unchanged += 1
                    continue
                docs.append(build_document(asset, folder, defs))
                if current is None:
                    report.indexed += 1
                else:
                    report.updated += 1
            report.errors += index.bulk(target or index.alias, docs)
    extra = sorted(set(indexed) - seen)
    for i in range(0, len(extra), batch_size):
        report.errors += index.bulk(target or index.alias, [], extra[i:i + batch_size])
    report.deleted = len(extra)
    report.seconds = time.monotonic() - started
    return report


def rebuild(session_factory, index: SearchIndex, batch_size: int = 500, keep_old: bool = False) -> ReindexReport:
    """Reconstruction complète sans interruption de la recherche."""
    started = time.monotonic()
    report = ReindexReport(mode="rebuild")
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    new = f"{index.alias}-v{MAPPING_VERSION}-{stamp}-{uuid.uuid4().hex[:6]}"  # unique même à la seconde près
    index.create_physical(new)
    try:
        with session_factory() as db:
            defs = field_definitions(db)
            for batch in iter_batches(db, batch_size):
                errors = index.bulk(new, [build_document(a, f, defs) for a, f in batch])
                if errors:
                    raise ReindexError(f"{len(errors)} erreur(s) d'indexation, ex. : {errors[0]}")
                report.indexed += len(batch)
        index.refresh(new)
    except Exception:
        # Index incomplet : jamais exposé. L'alias continue de servir l'ancien index.
        index.delete_index(new)
        raise
    old = [name for name in index.alias_targets() if name != new]
    index.swap_alias(old, new)
    report.new_index = new
    # Rattrapage : search-sync a écrit dans l'ancien index pendant la construction.
    catch_up = repair(session_factory, index, batch_size, target=new)
    report.updated, report.deleted, report.errors = catch_up.updated + catch_up.indexed, catch_up.deleted, catch_up.errors
    if not keep_old:
        for name in old:
            index.delete_index(name)
        report.removed_indices = old
    report.seconds = time.monotonic() - started
    return report


def run_locked(redis_client, fn, ttl: int = 3600):
    """Empêche deux reconstructions simultanées (tâche planifiée + commande manuelle, plusieurs réplicas)."""
    if not redis_client.set(LOCK_KEY, "1", nx=True, ex=ttl):
        return None
    try:
        return fn()
    finally:
        redis_client.delete(LOCK_KEY)
