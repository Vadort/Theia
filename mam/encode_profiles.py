"""Profils d'encodage de l'utilisateur (Paramètres → Profils d'encodage) : mêmes réglages que la brique « Transcoder »,
proposés à côté des profils fournis dans toutes les briques qui encodent. Un workflow en garde l'identifiant (`u_…`) : ses
valeurs sont copiées dans l'exécution au lancement, une modification s'applique donc aux jobs suivants."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from mam.models import AppSetting, Workflow

SETTING_KEY = "encode_profiles"
PREFIX = "u_"
MAX_PROFILES = 100
NOT_SAVED = ("source", "profile", "trim_start", "trim_duration", "filename")      # propres à chaque brique
VALUES = "output_values"                          # réglages d'un « Format de sortie » personnel, pour la durée d'un job
UNKNOWN = "profil introuvable : choisissez-en un autre (Paramètres → Profils d'encodage)"


def get_profiles(db: Session) -> list[dict]:
    row = db.get(AppSetting, SETTING_KEY)
    return list((row.value or {}).get("items") or []) if row else []


def is_own(key) -> bool:
    return isinstance(key, str) and key.startswith(PREFIX)


def usable_as_output(values: dict) -> bool:
    """Peut servir de « Format de sortie » (incrustation, conversion, slate, sous-titres) : image réencodée, rien de recopié."""
    from mam.workflows.media import CONTAINERS
    return (not CONTAINERS[values.get("container", "mp4")][4] and values.get("video_codec") not in ("none", "copy")
            and values.get("audio_codec") != "copy")


def expand(params: dict, known: dict[str, dict]) -> dict:
    """Paramètres d'une brique avec les valeurs de son profil personnel (`known` : {id: valeurs}) ; inchangés sinon."""
    out = params
    if is_own(params.get("profile")) and params["profile"] in known:
        out = {**out, **known[params["profile"]]}
    if is_own(params.get("output")) and params["output"] in known:
        out = {**out, VALUES: known[params["output"]]}
    return out


def known(db: Session) -> dict[str, dict]:
    return {p["id"]: p["values"] for p in get_profiles(db)}


def expand_graph(db: Session, graph: dict) -> dict:
    """Copie du graphe pour une exécution : valeurs actuelles des profils personnels."""
    nodes = (graph or {}).get("nodes") or []
    if not any(is_own((n.get("params") or {}).get(k)) for n in nodes for k in ("profile", "output")):
        return graph
    values = known(db)
    return {**graph, "nodes": [{**n, "params": expand(n.get("params") or {}, values)} for n in nodes]}


def usage(db: Session) -> dict[str, list[str]]:
    """Workflows qui emploient chaque profil."""
    out: dict[str, list[str]] = {}
    for wf in db.scalars(select(Workflow).order_by(Workflow.name)):
        for key in {v for n in (wf.graph or {}).get("nodes") or [] for k in ("profile", "output") if is_own(v := (n.get("params") or {}).get(k))}:
            out.setdefault(key, []).append(wf.name)
    return out


def add_to_catalog(db: Session, bricks: list[dict]) -> list[dict]:
    """Catalogue des briques avec les profils personnels dans leurs listes « Profil » et « Format de sortie »."""
    from mam.workflows.media_ops import OUTPUT_PROFILES
    own = get_profiles(db)
    if not own:
        return bricks
    outputs = {p["id"]: p["name"] for p in own if usable_as_output(p["values"])}
    for brick in bricks:
        for i, p in enumerate(brick["params"]):
            if p.get("presets") and p["key"] == "profile":
                brick["params"][i] = {**p, "choices": {**p["choices"], **{x["id"]: x["name"] for x in own}},
                                      "presets": {**p["presets"], **{x["id"]: {"label": x["name"], "values": x["values"]} for x in own}}}
            elif p["key"] == "output" and p.get("choices") == OUTPUT_PROFILES:
                brick["params"][i] = {**p, "choices": {**p["choices"], **outputs}}
    return bricks
