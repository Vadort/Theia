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

ID court de l'asset (`code`, 6 caractères A-Z et 0-9) : quand `q` a exactement cette forme (« ab12cd », « AB12CD »,
espaces autour ignorés), l'asset portant cet ID est trouvé et classé en tête, en plus des noms correspondants ;
ID partiel : une saisie d'un seul mot de 3 à 5 lettres ou chiffres (« K5L », « 5L5W », « L5WP ») trouve aussi les
assets dont l'ID la CONTIENT, à n'importe quelle position, classés après l'ID exact et avant les noms. À 3
caractères, il faut au moins un chiffre (« reu », « jour » ne remontent pas d'ID au hasard). Repli SQL : mêmes
résultats, sans classement ; droits inchangés.

Métadonnées descriptives (mam.metadata_fields) : `q` cherche aussi, en mots entiers racinisés, dans la description,
les mots-clés, l'émission, l'auteur, le lieu, les droits et le texte des champs ajoutés (classement moindre que
le titre). Filtres exacts, casse et accents indifférents : `tag` (un mot-clé), `programme`, `author`, `location`,
`field` (« clé=valeur », répétable, tout champ du schéma) ; `shot_from` / `shot_to` : date de tournage incluse.

Repli SQL (Elasticsearch indisponible) : chaque mot doit apparaître n'importe où dans le titre ou le nom
(sous-chaîne, donc aussi un début de mot) ; casse et accents indifférents sous PostgreSQL ; pas de
racinisation ni de classement par pertinence ; mêmes filtres de métadonnées, `q` cherche aussi dans les valeurs
des champs descriptifs (sous-chaîne).
"""
import logging
import re
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Literal

from datetime import date

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from mam.mediatypes import MXF_TYPE, PROJECT_TYPES
from mam.models import ASSET_CODE_RE, Asset, AssetStatus
from mam.permissions import in_folders
from mam.search.criteria import Criterion, es_filters, sql_conditions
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
    tag: str | None = None
    programme: str | None = None
    author: str | None = None
    location: str | None = None
    shot_from: date | None = None
    shot_to: date | None = None
    fields: tuple[tuple[str, str, str], ...] = ()   # (clé, type du champ, valeur)
    text_keys: tuple[str, ...] = ()                 # champs texte cherchés par `q` en repli SQL
    exclude_tag: str | None = None                  # SQL seulement : médias SANS ce mot-clé (anti-boucle des workflows)
    media_only: bool = False                        # SQL seulement : sans les projets de montage (workflows)
    where: tuple[Criterion, ...] = ()               # recherche avancée (mam/search/criteria.py)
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


PARTIAL_CODE_RE = re.compile(r"[A-Z0-9]{3,5}")


def as_partial_code(text: str | None) -> str | None:
    """Saisie pouvant être un morceau d'ID court (un mot de 3 à 5 lettres ou chiffres ; à 3, au moins un chiffre) :
    le morceau en majuscules, sinon None."""
    candidate = (text or "").strip().upper()
    if not PARTIAL_CODE_RE.fullmatch(candidate) or (len(candidate) == 3 and not any(c.isdigit() for c in candidate)):
        return None
    return candidate


def as_asset_code(text: str | None) -> str | None:
    """Saisie ayant la forme d'un ID court d'asset (6 lettres ou chiffres, casse et espaces autour indifférents) :
    l'ID en majuscules, sinon None."""
    candidate = (text or "").strip().upper()
    return candidate if ASSET_CODE_RE.fullmatch(candidate) else None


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

META_WORD_FIELDS = ["description", "tags.text", "programme", "author", "location", "rights", "meta_text", "transcript"]
ES_FIELD_FOR = {"tags": "tags", "programme": "programme.keyword", "author": "author.keyword",
                "location": "location.keyword", "shot_date": "shot_date"}


def type_clause(t: str) -> dict:
    """Type exact (« video/mp4 »), famille (« video », MXF compris), « subclip » ou « project » (Premiere Pro, After Effects, Resolve)."""
    if t == "project":
        return {"terms": {"mime_type": list(PROJECT_TYPES)}}
    if t == "video":
        return {"bool": {"should": [{"term": {"media_type": "video"}}, {"term": {"mime_type": MXF_TYPE}}], "minimum_should_match": 1}}
    return {"term": {"mime_type": t}} if "/" in t else {"term": {"media_type": t}}


def _meta_filters(p: SearchParams) -> list[dict]:
    filters = []
    for value, field in ((p.tag, "tags"), (p.programme, "programme.keyword"), (p.author, "author.keyword"),
                         (p.location, "location.keyword")):
        if value and value.strip():
            filters.append({"term": {field: " ".join(value.split())}})
    if p.shot_from or p.shot_to:
        rng = {}
        if p.shot_from:
            rng["gte"] = p.shot_from.isoformat()
        if p.shot_to:
            rng["lte"] = p.shot_to.isoformat()
        filters.append({"range": {"shot_date": rng}})
    for key, kind, value in p.fields:
        if key in ES_FIELD_FOR:
            filters.append({"term": {ES_FIELD_FOR[key]: value}})
        elif key in ("description", "rights"):
            filters.append({"match": {key: {"query": value, "operator": "and"}}})
        elif kind == "bool" and value == "false":        # « non » = pas coché : décoché ou jamais renseigné
            filters.append({"bool": {"must_not": {"term": {"meta_kv": f"{key}=true"}}}})
        else:
            filters.append({"term": {"meta_kv": f"{key}={value}"}})
    return filters


def build_es_query(p: SearchParams, readable: set[uuid.UUID] | None) -> dict:
    """Corps de requête. `readable` = dossiers lisibles ; None = aucun filtre (admin en session)."""
    must, filters, should = [], [], []
    for text, prefix_fields, word_fields, sort_fields, with_code in (
            (p.q, ["title.prefix^3", "filename.prefix"], ["title^3", "filename", *META_WORD_FIELDS], [("title.sort", 10.0), ("filename.sort", 4.0)], True),
            (p.title, ["title.prefix"], ["title"], [("title.sort", 10.0)], False),
            (p.filename, ["filename.prefix"], ["filename"], [("filename.sort", 10.0)], False)):
        if text and text.strip():
            required, boosts = _text_query(text.strip(), prefix_fields, word_fields, sort_fields)
            code = as_asset_code(text) if with_code else None
            if code:   # ID court saisi : l'asset portant cet ID, classé en tête, en plus des noms correspondants
                required["bool"]["should"].append({"term": {"code": {"value": code, "boost": 100.0}}})
            part = as_partial_code(text) if with_code else None
            if part:   # morceau d'ID : les assets dont l'ID le contient, après l'ID exact, avant les noms
                required["bool"]["should"].append({"wildcard": {"code": {"value": f"*{part.lower()}*", "boost": 20.0,
                                                                         "case_insensitive": True}}})
            must.append(required)
            should += boosts
    if p.type:
        filters.append(type_clause(p.type.lower()))
    if p.status:
        filters.append({"term": {"status": p.status.value}})
    if p.folder_id:
        filters.append({"term": {"folder_id": str(p.folder_id)}})
    filters += _meta_filters(p) + es_filters(p.where)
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


def sql_type_clause(t: str):
    if t == "subclip":
        return Asset.subclip_id.is_not(None)
    if t == "project":
        return Asset.mime_type.in_(PROJECT_TYPES)
    if t == "video":
        return or_(Asset.mime_type.startswith("video/"), Asset.mime_type == MXF_TYPE)
    return Asset.mime_type == t if "/" in t else Asset.mime_type.startswith(f"{t}/", autoescape=True)


def _sql_filters(p: SearchParams, readable: set[uuid.UUID] | None, dialect: str = "postgresql") -> list:
    conds = []
    if readable is not None:
        conds.append(in_folders(dialect, Asset.folder_id, readable))
    if p.folder_id:
        conds.append(Asset.folder_id == p.folder_id)
    if p.media_only:
        from mam.projects import media_only
        conds.append(media_only())
    title, filename = _folded(Asset.title, dialect), _folded(Asset.filename, dialect)
    meta = tuple(_folded(Asset.fields[k].as_string(), dialect) for k in p.text_keys)
    for raw, columns, with_code in ((p.q, (title, filename, *meta), True), (p.title, (title,), False), (p.filename, (filename,), False)):
        if not raw or not raw.strip():
            continue
        # Chaque mot doit figurer dans l'une des colonnes. Saisie sans aucun mot (« % », « _ ») : recherche
        # littérale échappée, jamais un joker qui renverrait tout.
        by_words = and_(*(or_(*(c.contains(term, autoescape=True) for c in columns)) for term in words(raw) or [fold(raw)]))
        code = as_asset_code(raw) if with_code else None
        part = as_partial_code(raw) if with_code else None
        if code:
            conds.append(or_(Asset.code == code, by_words))
        elif part:
            conds.append(or_(Asset.code.contains(part, autoescape=True), by_words))
        else:
            conds.append(by_words)
    if p.type:
        conds.append(sql_type_clause(p.type.lower()))
    if p.status:
        conds.append(Asset.status == p.status)
    conds += _sql_meta_filters(p, dialect) + sql_conditions(p.where, dialect)
    return conds


def _sql_meta_filters(p: SearchParams, dialect: str) -> list:
    """Mêmes filtres de métadonnées qu'Elasticsearch (égalité casse et accents indifférents sous PostgreSQL)."""
    conds = []

    def equals(key: str, value: str):
        return _folded(Asset.fields[key].as_string(), dialect) == fold(value)

    def has_tag(key: str, value: str):          # valeur JSON d'une liste : '["Sport", "JT"]'
        return _folded(Asset.fields[key].as_string(), dialect).contains(f'"{fold(value)}"', autoescape=True)
    if p.tag and p.tag.strip():
        conds.append(has_tag("tags", p.tag))
    for key, value in (("programme", p.programme), ("author", p.author), ("location", p.location)):
        if value and value.strip():
            conds.append(equals(key, value))
    if p.shot_from:
        conds.append(Asset.fields["shot_date"].as_string() >= p.shot_from.isoformat())
    if p.shot_to:
        conds.append(Asset.fields["shot_date"].as_string() <= p.shot_to.isoformat())
    unchecked = []                                       # « non » : vrai aussi sans fiche descriptive, hors du filtre ci-dessous
    for key, kind, value in p.fields:
        if kind == "tags":
            conds.append(has_tag(key, value))
        elif kind == "bool" and value == "false":
            flag = Asset.fields[key].as_boolean()
            unchecked.append(or_(Asset.fields.is_(None), flag.is_(None), flag.is_(False)))
        elif kind == "bool":                             # JSON true/false (pas de comparaison de texte : SQLite rend 1/0)
            conds.append(Asset.fields[key].as_boolean().is_(True))
        elif kind in ("description", "textarea"):
            conds += [_folded(Asset.fields[key].as_string(), dialect).contains(w, autoescape=True) for w in words(value)]
        else:
            conds.append(equals(key, value))
    if conds:
        conds.insert(0, Asset.fields.is_not(None))
    conds += unchecked
    if p.exclude_tag and p.exclude_tag.strip():          # sans fiche descriptive : aucun mot-clé, donc candidat
        tags = Asset.fields["tags"].as_string()          # NULL sans mot-clé : « ne contient pas » doit être vrai
        conds.append(or_(Asset.fields.is_(None), tags.is_(None), ~has_tag("tags", p.exclude_tag)))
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
            log.warning("recherche dégradée : Elasticsearch injoignable, recherche faite dans PostgreSQL (sans pertinence ni racinisation)", extra={"action": "vérifier le service Elasticsearch", 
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
