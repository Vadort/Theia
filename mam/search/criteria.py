"""Critères de la recherche avancée : « est », « n'est pas », « contient », « plus grand que »…

Écrits en un seul texte, le même dans l'adresse de la page, l'API (`GET /assets?where=`) et les recherches enregistrées :
`champ:opérateur:valeur`, séparés par « ; » et tous obligatoires. Une valeur contenant « ; » ou « % » est encodée comme dans
une adresse (%3B, %25). Exemple : `type:not:subclip;resolution:gte:1080;f.antenne:is:oui`.

Champs : type, status (is, not) ; title, filename (contains, lacks) ; resolution (lignes), duration (secondes), size (octets),
created et shot_date (dates) : eq, ne, gt, gte, lt, lte ; tag, programme, author, location et `f.<clé>` pour les autres champs
du schéma (is, not).

« N'est pas » et « ne contient pas » gardent les médias où le champ est vide. Les comparaisons, même « différent de »,
écartent ceux dont la valeur est inconnue (un son n'a pas de résolution)."""
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from urllib.parse import unquote

from sqlalchemy import Integer, and_, false, func, literal_column, not_

from mam.metadata_fields import FieldDef, clean_value, field_text
from mam.models import Asset, AssetStatus

MAX_LENGTH = 2000
MAX_CRITERIA = 20
IS = ("is", "not")
TEXT = ("contains", "lacks")
COMPARE = ("eq", "ne", "gt", "gte", "lt", "lte")
OPERATORS = {"type": IS, "status": IS, "title": TEXT, "filename": TEXT, "resolution": COMPARE, "duration": COMPARE,
             "size": COMPARE, "created": COMPARE, "shot_date": COMPARE}
FIELD_ALIASES = {"tag": "tags", "programme": "programme", "author": "author", "location": "location"}
NEGATIVE = {"not": "is", "lacks": "contains", "ne": "eq"}
ES_COLUMNS = {"resolution": "height", "duration": "duration_seconds", "size": "size_bytes", "created": "created_at",
              "shot_date": "shot_date"}
MAX_NUMBER = 10 ** 15


@dataclass(frozen=True)
class Criterion:
    key: str                       # champ (ou clé du schéma si kind est renseigné)
    op: str
    value: object                  # str, nombre, date ou datetime
    kind: str | None = None        # type du champ du schéma

    @property
    def negative(self) -> bool:
        return self.op in NEGATIVE


def _number(text: str, *, whole: bool):
    try:
        number = float(text.replace(",", "."))
    except ValueError:
        raise ValueError("nombre attendu") from None
    if not 0 <= number <= MAX_NUMBER:                    # écarte aussi « nan » et « inf »
        raise ValueError("nombre positif attendu")
    if whole and not number.is_integer():
        raise ValueError("nombre entier attendu")
    return int(number) if number.is_integer() else number


def _moment(text: str) -> date | datetime:
    """Jour (AAAA-MM-JJ, en UTC) ou instant ISO avec fuseau."""
    try:
        if len(text) == 10:
            return date.fromisoformat(text)
        moment = datetime.fromisoformat(text)
        if moment.tzinfo is None:
            raise ValueError
        return moment.astimezone(UTC)
    except (ValueError, OverflowError):
        raise ValueError("date attendue (AAAA-MM-JJ)") from None


def _parse_one(raw: str, defs: dict[str, FieldDef]) -> Criterion:
    key, op, value = (raw.split(":", 2) + ["", ""])[:3]
    key, op, value = key.strip(), op.strip(), unquote(value).strip()
    schema_key = key[2:] if key.startswith("f.") else FIELD_ALIASES.get(key)
    allowed = IS if schema_key else OPERATORS.get(key)
    if allowed is None:
        raise ValueError("champ inconnu")
    if op not in allowed:
        raise ValueError(f"opérateur inconnu (possibles : {', '.join(allowed)})")
    if not value:
        raise ValueError("valeur manquante")
    if "\x00" in value or len(value) > 500:
        raise ValueError("valeur invalide")
    if schema_key:
        f = defs.get(schema_key)
        if f is None:
            raise ValueError("champ inconnu ou archivé")
        clean = clean_value(FieldDef(f.key, f.label, "text" if f.type == "textarea" else f.type, f.choices), value)
        if isinstance(clean, list):
            if len(clean) != 1:
                raise ValueError("un seul mot-clé par critère")
            clean = clean[0]
        return Criterion(schema_key, op, field_text(clean), f.type)
    if key == "status":
        if value not in {s.value for s in AssetStatus}:
            raise ValueError("statut inconnu")
    elif key == "type":
        value = value.lower()
    elif key in ("resolution", "size", "duration"):
        value = _number(value, whole=key != "duration")
    elif key == "created":
        value = _moment(value)
    elif key == "shot_date":
        try:
            value = date.fromisoformat(value)
        except ValueError:
            raise ValueError("date attendue (AAAA-MM-JJ)") from None
    return Criterion(key, op, value)


def parse_where(text: str | None, defs: dict[str, FieldDef]) -> tuple[Criterion, ...]:
    """Critères lus et contrôlés ; ValueError (message en français) sinon. `defs` : champs actifs du schéma."""
    if not text or not text.strip():
        return ()
    if len(text) > MAX_LENGTH:
        raise ValueError(f"critères trop longs ({MAX_LENGTH} caractères au plus)")
    parts = [p.strip() for p in text.split(";") if p.strip()]
    if len(parts) > MAX_CRITERIA:
        raise ValueError(f"{MAX_CRITERIA} critères au plus")
    out = []
    for raw in parts:
        try:
            out.append(_parse_one(raw, defs))
        except ValueError as exc:
            raise ValueError(f"« {raw[:60]} » : {exc}") from None
    return tuple(out)


def _bounds(c: Criterion) -> list[tuple[str, object]]:
    """Comparaison en bornes (gt, gte, lt, lte). « Égal » : la seconde entière pour une durée, le jour entier pour une date
    d'ajout ; « après le » et « jusqu'au » tiennent compte du jour entier."""
    op, v = NEGATIVE.get(c.op, c.op), c.value
    if c.key == "created":
        whole_day = not isinstance(v, datetime)
        if whole_day:
            v = datetime(v.year, v.month, v.day, tzinfo=UTC)
        try:
            after = v + timedelta(days=1 if whole_day else 0, seconds=0 if whole_day else 1)
        except OverflowError:
            after = v
        return {"eq": [("gte", v), ("lt", after)], "gt": [("gte", after)], "lte": [("lt", after)]}.get(op, [(op, v)])
    if op == "eq":
        return [("gte", v), ("lt", v + 1)] if c.key == "duration" else [("gte", v), ("lte", v)]
    return [(op, v)]


# --- Elasticsearch --------------------------------------------------------------------------------------------------

def es_filters(criteria) -> list[dict]:
    from mam.search.query import SearchParams, _meta_filters, _text_query, type_clause
    out = []
    for c in criteria:
        if c.kind:
            clause = _meta_filters(SearchParams(fields=((c.key, c.kind, str(c.value)),)))[0]
        elif c.key == "type":
            clause = type_clause(c.value)
        elif c.key == "status":
            clause = {"term": {"status": c.value}}
        elif c.key in ("title", "filename"):
            clause = _text_query(c.value, [f"{c.key}.prefix"], [c.key], [])[0]
        else:
            column = ES_COLUMNS[c.key]
            clause = {"range": {column: {op: v.isoformat() if hasattr(v, "isoformat") else v for op, v in _bounds(c)}}}
            if c.negative:
                out.append({"exists": {"field": column}})
        out.append({"bool": {"must_not": clause}} if c.negative else clause)
    return out


# --- PostgreSQL (repli de la recherche, workflows) --------------------------------------------------------------------

# Hauteur de la première piste vidéo, comme dans l'index (mam/search/index.py).
PG_HEIGHT = """(SELECT CASE WHEN s->>'height' ~ '^[0-9]{1,6}$' THEN (s->>'height')::int END
 FROM json_array_elements(CASE WHEN json_typeof(assets.media_metadata->'streams') = 'array'
                               THEN assets.media_metadata->'streams' ELSE '[]'::json END) AS s
 WHERE s->>'codec_type' = 'video' LIMIT 1)"""
SQLITE_HEIGHT = """(SELECT json_extract(s.value, '$.height') FROM json_each(assets.media_metadata, '$.streams') AS s
 WHERE json_extract(s.value, '$.codec_type') = 'video' LIMIT 1)"""


def sql_conditions(criteria, dialect: str) -> list:
    from mam.search.query import SearchParams, _folded, _sql_meta_filters, fold, sql_type_clause, words
    columns = {"duration": Asset.duration_seconds, "size": Asset.size_bytes, "created": Asset.created_at,
               "shot_date": Asset.fields["shot_date"].as_string(),
               "resolution": literal_column(PG_HEIGHT if dialect == "postgresql" else SQLITE_HEIGHT, Integer)}
    out = []
    for c in criteria:
        if c.kind:
            cond = and_(*_sql_meta_filters(SearchParams(fields=((c.key, c.kind, str(c.value)),)), dialect))
        elif c.key == "type":
            cond = sql_type_clause(c.value)
        elif c.key == "status":
            cond = Asset.status == AssetStatus(c.value)
        elif c.key in ("title", "filename"):
            column = _folded(getattr(Asset, c.key), dialect)
            cond = and_(*(column.contains(w, autoescape=True) for w in words(c.value) or [fold(c.value)]))
        else:
            column = columns[c.key]
            if c.negative:
                out.append(column.is_not(None))
            compare = {"gt": column.__gt__, "gte": column.__ge__, "lt": column.__lt__, "lte": column.__le__}
            cond = and_(*(compare[op](v.isoformat() if c.key == "shot_date" else v) for op, v in _bounds(c)))
        out.append(not_(func.coalesce(cond, false())) if c.negative else cond)
    return out
