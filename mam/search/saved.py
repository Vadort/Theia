"""Recherches enregistrées : critères acceptés, validation, conversion en SearchParams.

Les critères sont ceux de la bibliothèque (mêmes clés que son adresse) : texte, type, statut, dossier, mots-clé,
émission, auteur, lieu, dates de tournage, autre champ (« clé=valeur »), recherche avancée (`where`). Ils sont revalidés à chaque usage : un
champ archivé depuis l'enregistrement rend la recherche invalide (message clair) plutôt que plus large."""
import re
import uuid
from datetime import date

from sqlalchemy.orm import Session

from mam.models import AssetStatus
from mam.search.criteria import MAX_LENGTH, parse_where
from mam.search.query import SearchParams

BOOL_RE = re.compile(r"^[a-z0-9_]{1,64}=(oui|non)$")
KEYS = ("q", "type", "status", "folder", "tag", "programme", "author", "location", "shot_from", "shot_to", "field", "bools", "where")
TEXT_MAX = {"q": 255, "type": 127, "tag": 50, "programme": 500, "author": 500, "location": 500, "field": 600, "bools": 600, "where": MAX_LENGTH}


class SavedSearchInvalid(ValueError):
    pass


def clean_params(raw: dict) -> dict:
    """Critères nettoyés (clés connues, valeurs texte non vides) ; lève SavedSearchInvalid."""
    if not isinstance(raw, dict):
        raise SavedSearchInvalid("critères invalides")
    out = {}
    for key, value in raw.items():
        if key not in KEYS:
            raise SavedSearchInvalid(f"critère inconnu : {key}")
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if not isinstance(value, str):
            raise SavedSearchInvalid(f"{key} : texte attendu")
        value = value.strip()
        if len(value) > TEXT_MAX.get(key, 64):
            raise SavedSearchInvalid(f"{key} : trop long")
        if key == "status" and value not in {s.value for s in AssetStatus}:
            raise SavedSearchInvalid("statut inconnu")
        if key == "folder":
            try:
                value = str(uuid.UUID(value))
            except ValueError:
                raise SavedSearchInvalid("dossier invalide") from None
        if key in ("shot_from", "shot_to"):
            try:
                date.fromisoformat(value)
            except ValueError:
                raise SavedSearchInvalid(f"{key} : date AAAA-MM-JJ attendue") from None
        if key == "field" and "=" not in value:
            raise SavedSearchInvalid("autre champ : « clé=valeur » attendu")
        if key == "bools" and not all(BOOL_RE.match(x.strip()) for x in value.split(";")):
            raise SavedSearchInvalid("champs Oui / non : « clé=oui;clé=non » attendu")
        out[key] = value
    if not out:
        raise SavedSearchInvalid("aucun critère : une recherche enregistrée doit filtrer quelque chose")
    return out


def to_search_params(db: Session, params: dict, *, exclude_tag: str | None = None, limit: int = 50,
                     only_ready: bool = False) -> SearchParams:
    """SearchParams d'une recherche enregistrée (champs du schéma actuel ; SavedSearchInvalid si l'un a disparu)."""
    from mam.metadata_fields import FieldDef, clean_value, field_text
    from mam.search.index import field_definitions
    p = clean_params(params)
    defs = {f.key: f for f in field_definitions(db) if f.active}
    fields = []
    for pair in ([p["field"]] if "field" in p else []) + (p["bools"].split(";") if "bools" in p else []):
        key, _, value = pair.partition("=")
        key, value = key.strip(), value.strip()
        f = defs.get(key)
        if f is None or not value:
            raise SavedSearchInvalid(f"champ « {key} » inconnu ou archivé")
        try:
            normalized = clean_value(FieldDef(f.key, f.label, "text" if f.type == "textarea" else f.type, f.choices), value)
        except ValueError as exc:
            raise SavedSearchInvalid(f"{key} : {exc}") from None
        fields.append((key, f.type, normalized[0] if isinstance(normalized, list) else field_text(normalized)))
    try:
        where = parse_where(p.get("where"), defs)
    except ValueError as exc:
        raise SavedSearchInvalid(f"recherche avancée : {exc}") from None
    status = AssetStatus(p["status"]) if "status" in p else (AssetStatus.INDEXED if only_ready else None)
    if only_ready and status is not AssetStatus.INDEXED:
        status = AssetStatus.INDEXED                     # un workflow ne part que sur un média prêt
    return SearchParams(
        q=p.get("q"), type=p.get("type"), status=status, folder_id=uuid.UUID(p["folder"]) if "folder" in p else None,
        tag=p.get("tag"), programme=p.get("programme"), author=p.get("author"), location=p.get("location"),
        shot_from=date.fromisoformat(p["shot_from"]) if "shot_from" in p else None,
        shot_to=date.fromisoformat(p["shot_to"]) if "shot_to" in p else None, fields=tuple(fields),
        text_keys=tuple(k for k, f in defs.items() if f.type in ("text", "textarea", "choice", "tags")),
        sort="oldest", limit=limit, offset=0, exclude_tag=exclude_tag, media_only=only_ready, where=where)
