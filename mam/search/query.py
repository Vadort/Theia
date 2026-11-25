"""Recherche d'assets : Elasticsearch, avec repli SQL sur PostgreSQL.

Les deux moteurs appliquent les mêmes filtres et le même filtrage par droits (identifiants des
dossiers lisibles). Les résultats sont toujours relus dans PostgreSQL : statut à jour, assets
supprimés écartés, droits revérifiés.

Comportement de la recherche texte (`q`, `title`, `filename`), identique pour le titre et le nom de fichier :
- chaque mot saisi doit être le **début d'un mot** du nom (« reu » trouve « Réunion », « réunion éq »
  trouve « Réunion équipe »), dans n'importe quel ordre ; les mots entiers sont aussi cherchés avec
  la racinisation française (« vidéos » trouve « vidéo ») ;
- les noms qui **commencent** par la saisie sont classés en premier ;
- casse et accents indifférents (é = e, ç = c, œ = oe) ;
- espaces multiples, en début ou en fin : ignorés ; espaces, apostrophes et ponctuation (. _ - —)
  séparent les mots ;
- `q` cherche dans le titre et le nom de fichier (un mot peut être dans l'un, le suivant dans l'autre).

Repli SQL (Elasticsearch indisponible) : chaque mot doit apparaître n'importe où dans le titre ou le nom
(sous-chaîne, donc aussi un début de mot) ; casse et accents indifférents sous PostgreSQL ; pas de
racinisation ni de classement par pertinence.
"""
import logging
import re
import unicodedata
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


# --- Normalisation (identique au normaliseur lower_ascii d'Elasticsearch) ----------------------------

_LIGATURES = str.maketrans({"œ": "oe", "Œ": "OE", "æ": "ae", "Æ": "AE", "ß": "ss"})


def fold(text: str) -> str:
    """Minuscules, sans accents ni ligatures, espaces réduits : « ÉtÉ  Cœur » → « ete coeur »."""
    decomposed = unicodedata.normalize("NFKD", text.translate(_LIGATURES))
    return " ".join("".join(c for c in decomposed if not unicodedata.combining(c)).lower().split())


def words(text: str | None) -> list[str]:
    """Mots de la saisie, découpés comme dans l'index : espaces, apostrophes et ponctuation séparent."""
    return re.findall(r"[^\W_]+", fold(text or ""))


# --- Elasticsearch ------------------------------------------------------------------------------

def _text_query(text: str, prefix_fields: list[str], word_fields: list[str], sort_fields: list[tuple[str, float]]) -> tuple[dict, list[dict]]:
    """Clause obligatoire (début de mot OU mot entier racinisé) et bonus « le nom commence par »."""
    required = {"bool": {"should": [
        {"multi_match": {"query": text, "type": "cross_fields", "fields": prefix_fields, "operator": "and"}},
        {"multi_match": {"query": text, "fields": word_fields, "operator": "and"}},
    ], "minimum_should_match": 1}}
    folded = fold(text)
    boosts = [{"prefix": {field: {"value": folded, "boost": boost}}} for field, boost in sort_fields] if folded else []
    return required, boosts

def build_es_query(p: SearchParams, readable: set[uuid.UUID] | None) -> dict:
    """Corps de requête. `readable` = dossiers lisibles ; None = aucun filtre (admin en session)."""
    must, filters, should = [], [], []
    for text, prefix_fields, word_fields, sort_fields in (
            (p.q, ["title.prefix^3", "filename.prefix"], ["title^3", "filename"], [("title.sort", 10.0), ("filename.sort", 4.0)]),
            (p.title, ["title.prefix"], ["title"], [("title.sort", 10.0)]),
            (p.filename, ["filename.prefix"], ["filename"], [("filename.sort", 10.0)])):
        if text and text.strip():
            required, boosts = _text_query(text.strip(), prefix_fields, word_fields, sort_fields)
            must.append(required)
            should += boosts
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
    query = {"must": must or [{"match_all": {}}], "filter": filters}
    if should:
        query["should"] = should  # bonus de classement seulement (une clause must est présente)
    return {"query": {"bool": query},
            "sort": sort, "from_": p.offset, "size": p.limit, "track_total_hits": MAX_WINDOW}


# --- PostgreSQL ---------------------------------------------------------------------------------

_ACCENTED = "àáâãäåāçćčèéêëēėęìíîïīñńòóôõöøōùúûüūýÿž"
_PLAIN = "aaaaaaaccceeeeeeeiiiiinnoooooooouuuuuyyz"


def _folded(column, dialect: str):
    """Colonne en minuscules sans accents (PostgreSQL) ; minuscules seules ailleurs (SQLite des tests)."""
    lowered = func.lower(column)
    if dialect != "postgresql":
        return lowered
    return func.translate(func.replace(func.replace(lowered, "œ", "oe"), "æ", "ae"), _ACCENTED, _PLAIN)


def _sql_filters(p: SearchParams, readable: set[uuid.UUID] | None, dialect: str = "postgresql") -> list:
    conds = []
    if readable is not None:
        conds.append(Asset.folder_id.in_(readable))
    if p.folder_id:
        conds.append(Asset.folder_id == p.folder_id)
    title, filename = _folded(Asset.title, dialect), _folded(Asset.filename, dialect)
    for raw, columns in ((p.q, (title, filename)), (p.title, (title,)), (p.filename, (filename,))):
        if not raw or not raw.strip():
            continue
        # Chaque mot doit figurer dans l'une des colonnes. Saisie sans aucun mot (« % », « _ ») : recherche
        # littérale échappée, jamais un joker qui renverrait tout.
        for term in words(raw) or [fold(raw)]:
            conds.append(or_(*(c.contains(term, autoescape=True) for c in columns)))
    if p.type:
        t = p.type.lower()
        conds.append(Asset.mime_type == t if "/" in t else Asset.mime_type.startswith(f"{t}/", autoescape=True))
    if p.status:
        conds.append(Asset.status == p.status)
    return conds


def sql_search(db: Session, p: SearchParams, readable: set[uuid.UUID] | None) -> tuple[list[Asset], int]:
    conds = _sql_filters(p, readable, db.get_bind().dialect.name)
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
