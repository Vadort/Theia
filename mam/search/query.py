"""Recherche d'assets : Elasticsearch, avec repli SQL sur PostgreSQL.

Les deux moteurs appliquent les mêmes filtres et le même filtrage par droits (identifiants des
dossiers lisibles). Les résultats sont toujours relus dans PostgreSQL : statut à jour, assets
supprimés écartés, droits revérifiés.

Différence assumée : Elasticsearch cherche par mots analysés en français (« vidéos » trouve
« vidéo »), le repli SQL par sous-chaîne (« terv » trouve « interview »).
"""
import logging
import uuid
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from mam.models import Asset, AssetStatus
from mam.search.index import SearchIndex

log = logging.getLogger("mam.search.query")
MAX_WINDOW = 10_000  # offset + limit (= index.max_result_window d'Elasticsearch)
Sort = Literal["relevance", "newest", "oldest", "title"]


@dataclass(frozen=True)
class SearchParams:
    q: str | None = None
    title: str | None = None
    filename: str | None = None
    type: str | None = None
    status: AssetStatus | None = None
    folder_id: uuid.UUID | None = None
    sort: Sort | None = None
    limit: int = 50
    offset: int = 0

    @property
    def effective_sort(self) -> Sort:
        if self.sort:
            return self.sort
        return "relevance" if (self.q or self.title or self.filename) else "newest"


@dataclass
class SearchResult:
    items: list[Asset]
    total: int
    backend: str          # elasticsearch | postgres
    degraded: bool        # True : Elasticsearch attendu mais indisponible, repli SQL


# --- Elasticsearch ------------------------------------------------------------------------------

def build_es_query(p: SearchParams, readable: set[uuid.UUID] | None) -> dict:
    """Corps de requête. `readable` = dossiers lisibles ; None = aucun filtre (admin en session)."""
    must, filters = [], []
    if p.q:
        must.append({"multi_match": {"query": p.q, "fields": ["title^3", "filename"], "operator": "and"}})
    if p.title:
        must.append({"match": {"title": {"query": p.title, "operator": "and"}}})
    if p.filename:
        must.append({"match": {"filename": {"query": p.filename, "operator": "and"}}})
    if p.type:
        t = p.type.lower()
        filters.append({"term": {"mime_type": t}} if "/" in t else {"term": {"media_type": t}})
    if p.status:
        filters.append({"term": {"status": p.status.value}})
    if p.folder_id:
        filters.append({"term": {"folder_id": str(p.folder_id)}})
    if readable is not None:
        filters.append({"terms": {"folder_id": sorted(str(f) for f in readable)}})
    sort = {
        "relevance": ["_score", {"created_at": "desc"}],
        "newest": [{"created_at": "desc"}],
        "oldest": [{"created_at": "asc"}],
        "title": [{"title.sort": "asc"}],
    }[p.effective_sort] + [{"id": "asc"}]  # départage stable pour la pagination
    return {"query": {"bool": {"must": must or [{"match_all": {}}], "filter": filters}},
            "sort": sort, "from_": p.offset, "size": p.limit, "track_total_hits": MAX_WINDOW}


# --- PostgreSQL ---------------------------------------------------------------------------------

def _sql_filters(p: SearchParams, readable: set[uuid.UUID] | None) -> list:
    conds = []
    if readable is not None:
        conds.append(Asset.folder_id.in_(readable))
    if p.folder_id:
        conds.append(Asset.folder_id == p.folder_id)
    if p.q:
        conds.append(or_(Asset.title.icontains(p.q, autoescape=True), Asset.filename.icontains(p.q, autoescape=True)))
    if p.title:
        conds.append(Asset.title.icontains(p.title, autoescape=True))
    if p.filename:
        conds.append(Asset.filename.icontains(p.filename, autoescape=True))
    if p.type:
        t = p.type.lower()
        conds.append(Asset.mime_type == t if "/" in t else Asset.mime_type.startswith(f"{t}/", autoescape=True))
    if p.status:
        conds.append(Asset.status == p.status)
    return conds


def sql_search(db: Session, p: SearchParams, readable: set[uuid.UUID] | None) -> tuple[list[Asset], int]:
    conds = _sql_filters(p, readable)
    order = {
        "relevance": [Asset.created_at.desc()],  # pas de pertinence en SQL : plus récents d'abord
        "newest": [Asset.created_at.desc()],
        "oldest": [Asset.created_at.asc()],
        "title": [func.lower(Asset.title).asc()],
    }[p.effective_sort] + [Asset.id]
    items = list(db.scalars(select(Asset).where(*conds).order_by(*order).limit(p.limit).offset(p.offset)))
    total = db.scalar(select(func.count()).select_from(Asset).where(*conds))
    return items, total


# --- Orchestration ------------------------------------------------------------------------------

def search(db: Session, index: SearchIndex | None, p: SearchParams, readable: set[uuid.UUID] | None,
           timeout_ms: int, retry_after: float) -> SearchResult:
    if readable is not None and not readable:
        return SearchResult([], 0, "elasticsearch" if index else "postgres", False)
    if index is not None and index.available():
        try:
            ids, total = index.search(build_es_query(p, readable), timeout_ms)
        except Exception as exc:
            index.mark_down(retry_after)
            log.warning("Elasticsearch indisponible : repli SQL", extra={
                "event": "search_degraded", "error": repr(exc)[:300], "retry_after_s": retry_after})
        else:
            return SearchResult(_hydrate(db, ids, readable), total, "elasticsearch", False)
    items, total = sql_search(db, p, readable)
    return SearchResult(items, total, "postgres", index is not None)


def _hydrate(db: Session, ids: list[str], readable: set[uuid.UUID] | None) -> list[Asset]:
    """Relit les assets dans PostgreSQL en gardant l'ordre d'Elasticsearch ; écarte les supprimés
    et revérifie les droits (défense en profondeur si l'index était en retard)."""
    if not ids:
        return []
    uuids = [uuid.UUID(i) for i in ids]
    rows = {a.id: a for a in db.scalars(select(Asset).where(Asset.id.in_(uuids)))}
    return [rows[i] for i in uuids
            if i in rows and (readable is None or rows[i].folder_id in readable)]
