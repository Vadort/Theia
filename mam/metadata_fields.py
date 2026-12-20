"""Champs de métadonnées descriptives (schéma configurable) et champs TV standards.

- Les administrateurs définissent les champs dans Paramètres : clé, libellé, type, choix, obligatoire, aide, ordre.
- Sept champs TV standards sont fournis (`builtin`) : ni supprimables ni modifiables dans leur clé ou leur type ;
  on peut changer leur libellé, leur aide, leur ordre, les rendre obligatoires ou les archiver.
- Valeurs dans `assets.fields` ({clé: valeur}), validées selon le type ; un champ archivé n'est plus affiché ni
  modifiable, mais ses valeurs sont conservées (le réactiver les fait réapparaître).
- « Obligatoire » est vérifié quand on enregistre la fiche (dépôt, ingest et scans ne sont jamais bloqués).
- Indexation Elasticsearch : champs standards mappés explicitement (recherche et filtres) ; champs ajoutés
  regroupés dans `meta_text` (recherche plein texte) et `meta_kv` (« clé=valeur », filtres exacts), sans créer de
  champ Elasticsearch par champ ajouté (mapping strict, pas d'explosion du nombre de champs).

Les métadonnées libres clé/valeur (`assets.custom_metadata`) restent disponibles à côté.
"""
import math
import re
from dataclasses import dataclass
from datetime import date

TYPES = ("text", "textarea", "number", "date", "choice", "tags", "bool")
TYPE_LABELS = {"text": "Texte court", "textarea": "Texte long", "number": "Nombre", "date": "Date",
               "choice": "Liste de choix", "tags": "Mots-clés", "bool": "Oui / non"}
BOOL_TRUE = {"oui", "o", "true", "vrai", "yes", "y", "1"}
BOOL_FALSE = {"non", "n", "false", "faux", "no", "0"}


def field_text(value) -> str:
    """Valeur sous forme de texte pour l'index et les filtres : booléens en « true » / « false » (comme PostgreSQL)."""
    return ("true" if value else "false") if isinstance(value, bool) else str(value)
KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
MAX_FIELDS = 60
MAX_TEXT, MAX_TEXTAREA = 500, 5000
MAX_TAGS, MAX_TAG_LEN = 30, 50
MAX_CHOICES, MAX_CHOICE_LEN = 100, 100
MAX_LABEL, MAX_HELP = 80, 200

# Champs TV standards : (clé, libellé, type, aide). Clés stables (API, index de recherche, filtres).
BUILTIN = (
    ("description", "Description", "textarea", "Résumé du contenu : sujet, intervenants, séquences."),
    ("tags", "Mots-clés", "tags", "Mots-clés de recherche, séparés par des virgules."),
    ("programme", "Émission", "text", "Émission ou programme de destination (ex. JT 20h)."),
    ("author", "Journaliste / auteur", "text", "Journaliste, réalisateur ou auteur du sujet."),
    ("shot_date", "Date de tournage", "date", None),
    ("location", "Lieu de tournage", "text", "Ville, lieu ou adresse."),
    ("rights", "Droits / copyright", "text", "Ayant droit, conditions de diffusion, date de fin de droits."),
)
BUILTIN_KEYS = {b[0] for b in BUILTIN}
# Champs standards indexés sous leur propre nom dans Elasticsearch (texte + mot-clé pour les filtres).
ES_KEYWORD_FIELDS = ("programme", "author", "location")


@dataclass(frozen=True)
class FieldDef:
    key: str
    label: str
    type: str
    choices: tuple[str, ...] = ()
    required: bool = False
    active: bool = True


def _no_control(text: str, newlines: bool) -> bool:
    allowed = {"\n", "\t"} if newlines else set()
    return not any((ord(c) < 32 and c not in allowed) or ord(c) == 127 for c in text)


def clean_label(label: str) -> str:
    label = " ".join((label or "").split())
    if not label:
        raise ValueError("libellé obligatoire")
    if len(label) > MAX_LABEL or not _no_control(label, False):
        raise ValueError(f"libellé : {MAX_LABEL} caractères au plus, sans caractère de contrôle")
    return label


def clean_choices(choices: list[str] | None) -> list[str]:
    out, seen = [], set()
    for c in choices or []:
        c = " ".join(str(c).split())
        if not c:
            continue
        if len(c) > MAX_CHOICE_LEN or not _no_control(c, False):
            raise ValueError(f"choix « {c[:30]} » : {MAX_CHOICE_LEN} caractères au plus")
        if c.casefold() in seen:
            raise ValueError(f"choix en double : « {c} »")
        seen.add(c.casefold())
        out.append(c)
    if len(out) > MAX_CHOICES:
        raise ValueError(f"{MAX_CHOICES} choix au plus")
    return out


def is_empty(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip()) or (isinstance(value, list) and not value)


def clean_value(f: FieldDef, value):
    """Valeur normalisée selon le type ; ValueError avec un message en français sinon."""
    if f.type in ("text", "textarea"):
        if not isinstance(value, str):
            raise ValueError("texte attendu")
        value = value.strip() if f.type == "textarea" else " ".join(value.split())
        limit = MAX_TEXT if f.type == "text" else MAX_TEXTAREA
        if len(value) > limit:
            raise ValueError(f"{limit} caractères au plus")
        if not _no_control(value, f.type == "textarea"):
            raise ValueError("caractère de contrôle interdit")
        return value
    if f.type == "number":
        if isinstance(value, bool):
            raise ValueError("nombre attendu")
        if isinstance(value, str):
            value = value.strip().replace(",", ".").replace(" ", "").replace(" ", "")
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError("nombre attendu (ex. 12 ou 3,5)") from None
        if not math.isfinite(number) or abs(number) > 1e15:
            raise ValueError("nombre hors limites")
        return int(number) if number.is_integer() else number
    if f.type == "date":
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
            raise ValueError("date attendue au format AAAA-MM-JJ")
        try:
            return date.fromisoformat(value.strip()).isoformat()
        except ValueError:
            raise ValueError("date invalide") from None
    if f.type == "bool":
        if isinstance(value, bool):
            return value
        text = str(value).strip().casefold() if isinstance(value, (str, int)) else None
        if text in BOOL_TRUE:
            return True
        if text in BOOL_FALSE:
            return False
        raise ValueError("oui ou non attendu")
    if f.type == "choice":
        if not isinstance(value, str):
            raise ValueError("choix attendu")
        match = next((c for c in f.choices if c.casefold() == " ".join(value.split()).casefold()), None)
        if match is None:
            raise ValueError("valeur hors de la liste de choix")
        return match
    if f.type == "tags":
        items = value.split(",") if isinstance(value, str) else value
        if not isinstance(items, list):
            raise ValueError("liste de mots-clés attendue")
        out, seen = [], set()
        for t in items:
            if not isinstance(t, str):
                raise ValueError("mot-clé : texte attendu")
            t = " ".join(t.split())
            if not t:
                continue
            if len(t) > MAX_TAG_LEN or not _no_control(t, False):
                raise ValueError(f"mot-clé « {t[:20]}… » : {MAX_TAG_LEN} caractères au plus")
            if t.casefold() not in seen:
                seen.add(t.casefold())
                out.append(t)
        if len(out) > MAX_TAGS:
            raise ValueError(f"{MAX_TAGS} mots-clés au plus")
        return out
    raise ValueError(f"type inconnu : {f.type}")


def validate_values(defs: list[FieldDef], payload: dict, current: dict | None) -> tuple[dict, dict[str, str]]:
    """Nouvelles valeurs de l'asset : celles des champs actifs remplacées par `payload` (champ absent ou vide :
    valeur retirée), celles des champs archivés ou inconnus du schéma conservées telles quelles.
    Retour : (valeurs, erreurs par clé)."""
    active = {f.key: f for f in defs if f.active}
    errors: dict[str, str] = {}
    for key in payload:
        if key not in active:
            errors[key] = "champ inconnu ou archivé"
    kept = {k: v for k, v in (current or {}).items() if k not in active}
    out = dict(kept)
    for key, f in active.items():
        raw = payload.get(key)
        if is_empty(raw):
            if f.required:
                errors[key] = "champ obligatoire"
            continue
        try:
            value = clean_value(f, raw)
        except ValueError as exc:
            errors[key] = str(exc)
            continue
        if is_empty(value):
            if f.required:
                errors[key] = "champ obligatoire"
            continue
        out[key] = value
    return out, errors


def es_fields(values: dict | None, defs: list[FieldDef]) -> dict:
    """Partie « métadonnées descriptives » du document Elasticsearch (champs actifs seulement)."""
    values = values or {}
    active = {f.key: f for f in defs if f.active}
    doc = {"description": None, "tags": [], "programme": None, "author": None, "location": None, "rights": None,
           "shot_date": None, "meta_text": [], "meta_kv": []}
    for key, value in values.items():
        f = active.get(key)
        if f is None or is_empty(value):
            continue
        if key in BUILTIN_KEYS and f.type == dict((b[0], b[2]) for b in BUILTIN)[key]:
            doc[key] = value
            continue
        parts = value if isinstance(value, list) else [value]
        for part in parts:
            text = field_text(part)
            doc["meta_kv"].append(f"{key}={text}"[:256])
            if f.type in ("text", "textarea", "choice", "tags"):
                doc["meta_text"].append(text)
    return doc
