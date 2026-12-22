"""Fichier d'accompagnement (sidecar) XML ou JSON livré avec un média dans un dossier surveillé (« Watch folder »).

Le fichier est reconnu à son nom : « sujet.xml » ou « sujet.mxf.xml » à côté de « sujet.mxf » (majuscules ignorées). Il
n'est jamais importé comme média : ses données vont dans les métadonnées de l'asset, dès sa création, donc avant la
première brique du workflow.

Correspondances : une ligne « champ = chemin » par information (même écriture que la brique « Métadonnées depuis un
fichier compagnon »), le champ spécial « title » étant le titre du média. Sans correspondance, elles sont trouvées
seules : balises ou clés qui portent la clé ou le libellé d'un champ (accents, majuscules et ponctuation ignorés), et
fichiers écrits par Theia (« Envoyer vers », « Écrire un fichier compagnon »). Une valeur refusée par un champ (date
illisible, choix inconnu…) est laissée de côté et signalée ; elle n'empêche jamais l'import.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
import xml.etree.ElementTree as ET

from mam.metadata_fields import FieldDef, clean_value, is_empty
from mam.workflows.delivery_ops import SIDECAR_MAX, _local, parse_mapping, sidecar_values

EXTENSIONS = ("xml", "json")
MODES = {"none": "Non", "auto": "Oui, s'il est là", "required": "Oui, attendre qu'il arrive (pas d'import sans lui)"}
TITLE = "title"
TITLE_NAMES = {"title", "titre"}
MAX_LEAVES = 5000


def is_sidecar(rel: str) -> bool:
    return os.path.splitext(rel)[1].lstrip(".").lower() in EXTENSIONS


def index(files) -> dict[str, str]:
    """{chemin en minuscules : chemin réel} des fichiers d'accompagnement présents."""
    return {rel.lower(): rel for rel in files if is_sidecar(rel)}


def find(media: str, sidecars: dict[str, str]) -> str | None:
    """Fichier d'accompagnement d'un média : « nom.xml », « nom.json », puis « nom.ext.xml », « nom.ext.json »."""
    media = media.lower()
    for stem in (os.path.splitext(media)[0], media):
        for ext in EXTENSIONS:
            if (found := sidecars.get(f"{stem}.{ext}")) is not None:
                return found
    return None


def decode(data: bytes) -> str:
    if len(data) > SIDECAR_MAX:
        raise ValueError("fichier trop gros (5 Mo au plus)")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")       # anciens logiciels Windows


def _norm(name: str) -> str:
    text = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "", text)


def _parse_xml(text: str):
    if "<!ENTITY" in text or "<!DOCTYPE" in text:
        raise ValueError("XML refusé : déclarations DOCTYPE / ENTITY interdites")
    try:
        # Texte déjà décodé : la déclaration d'encodage ne s'applique plus.
        return ET.fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", text, count=1))
    except ET.ParseError as exc:
        raise ValueError(f"XML illisible : {exc}") from None


def _pairs(text: str, fmt: str) -> list[tuple[str, object]]:
    """[(nom, valeur)] de toutes les informations simples du fichier, dans l'ordre."""
    out: list[tuple[str, object]] = []
    if fmt == "json":
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"JSON illisible : {exc}") from None
        stack = [("", data)]
        while stack and len(out) < MAX_LEAVES:
            name, v = stack.pop(0)
            if isinstance(v, dict):
                # {"key": "programme", "value": "JT"} : écriture courante des listes de champs
                if {"key", "value"} <= set(v) or {"name", "value"} <= set(v):
                    out.append((str(v.get("key") or v.get("name")), v["value"]))
                else:
                    stack.extend((str(k), x) for k, x in v.items())
            elif isinstance(v, list):
                if v and all(isinstance(x, (str, int, float)) for x in v):
                    out.append((name, [str(x) for x in v]))
                else:
                    stack.extend((name, x) for x in v)
            elif v is not None:
                out.append((name, v))
        return out
    for e in _parse_xml(text).iter():
        if len(out) >= MAX_LEAVES:
            break
        attrs = {_local(k): v for k, v in e.attrib.items()}
        kids = list(e)
        items = [("".join(c.itertext())).strip() for c in kids if _local(c.tag) == "item"]
        value: object = items if kids and len(items) == len(kids) else (e.text or "").strip() if not kids else None
        label = attrs.get("key") or attrs.get("name")
        if label:                                             # <field key="programme">JT</field>, <meta name="…" value="…"/>
            out.append((label, value if value else attrs.get("value")))
        if value:
            out.append((_local(e.tag), value))
        out.extend((k, v) for k, v in attrs.items() if k not in ("key", "name", "value", "label"))
    return out


def _clean(f: FieldDef, value):
    """Valeur acceptée par le champ. Dates : aussi AAAAMMJJ, JJ/MM/AAAA et date suivie d'une heure."""
    if f.type == "date" and isinstance(value, (str, int)):
        text = str(value).strip()
        if m := re.match(r"^(\d{4})-?(\d{2})-?(\d{2})(?:[T ].*)?$", text):
            value = "-".join(m.groups())
        elif m := re.match(r"^(\d{1,2})[/.](\d{1,2})[/.](\d{4})(?: .*)?$", text):
            value = f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
    elif isinstance(value, list) and f.type != "tags":
        value = ", ".join(str(x) for x in value)
    elif f.type == "tags" and isinstance(value, str):
        value = value.replace(";", ",")
    elif f.type in ("text", "textarea", "choice", "tags") and not isinstance(value, (str, list)):
        value = str(value)
    return clean_value(f, value)


def read(data: bytes, name: str, defs: list[FieldDef], mapping: str = "") -> tuple[dict, str | None, list[str]]:
    """(valeurs par champ, titre ou None, remarques). ValueError : fichier illisible."""
    fmt = os.path.splitext(name)[1].lstrip(".").lower()
    text = decode(data)
    active = {f.key: f for f in defs if f.active}
    raw: dict[str, object] = {}
    lines, _ = parse_mapping(mapping)
    if lines:
        if fmt == "xml":
            _parse_xml(text)
            text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text, count=1)
        raw = {k: v for k, v in sidecar_values(text, fmt, lines).items() if v not in (None, "")}
    else:
        names = {_norm(f.key): f.key for f in active.values()}
        for f in active.values():
            names.setdefault(_norm(f.label), f.key)
        for label, value in _pairs(text, fmt):
            n = _norm(label)
            key = names.get(n) or (TITLE if n in TITLE_NAMES else None)
            if key and key not in raw and value not in (None, "", []):
                raw[key] = value
    title = " ".join(str(raw.pop(TITLE)).split())[:255] if TITLE in raw and TITLE not in active else None
    values, notes = {}, []
    for key, value in raw.items():
        if key not in active:
            notes.append(f"{key} : champ inconnu ou archivé")
            continue
        try:
            cleaned = _clean(active[key], value)
        except ValueError as exc:
            notes.append(f"{active[key].label} : {exc}")
            continue
        if not is_empty(cleaned):
            values[key] = cleaned
    return values, title or None, notes


def check_mapping(text: str, defs: list[FieldDef]) -> str | None:
    """Message d'erreur des correspondances saisies, ou None."""
    lines, errors = parse_mapping(text)
    if errors:
        return "; ".join(list(errors.values())[:3])
    known = {f.key for f in defs if f.active} | {TITLE}
    if unknown := [k for k, _ in lines if k not in known]:
        return "champs inconnus ou inactifs : " + ", ".join(unknown[:5])
    return None
