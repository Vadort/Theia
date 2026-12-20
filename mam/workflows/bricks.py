"""Briques des workflows : déclencheurs (quand un workflow démarre) et actions (ce qu'il fait), avec leurs paramètres.

Un workflow est un GRAPHE : des briques posées sur un canevas (nœuds) reliées par des liens. Un seul déclencheur ;
chaque action a une entrée et zéro, une ou plusieurs sorties (« out » ; plus tard « conforme » / « non conforme »
pour un QC…). Quand une étape se termine, les briques reliées à la sortie qu'elle a choisie deviennent prêtes
(branches parallèles possibles). Pas de boucle : le graphe est validé sans cycle à l'enregistrement.

Chaque brique décrit ses paramètres (catalogue lu par l'interface pour construire ses formulaires) et les valide à
l'enregistrement, avec les droits de la personne qui enregistre. Les actions revérifient les droits du propriétaire
du workflow à chaque exécution : un droit retiré entre-temps fait échouer l'étape, avec la raison.

Les actions n'écrivent qu'en base, dans la session de l'étape : l'action et « étape terminée » sont validées dans la
même transaction. Les traitements lourds (Send to : transcodage) sont seulement mis en file pour les services
existants (worker FFmpeg), jamais exécutés par le moteur.
"""
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from mam.auth import Principal
from mam.models import Asset, Folder
from mam.permissions import Right, effective_rights

log = logging.getLogger("mam.workflows")

MAX_NODES = 50
MAX_WAIT_SECONDS = 86400
NODE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
MEDIA_KINDS = {"any": "Tous les médias", "video": "Vidéos", "audio": "Sons", "image": "Images"}
LOG_LEVELS = {"info": "Information", "warning": "Avertissement", "error": "Erreur"}
END_OUTCOMES = {"success": "Terminé", "failure": "En échec"}
CATEGORIES = ["Déclencheurs", "Métadonnées", "Médias", "Contrôle", "Journal"]


class BrickInvalid(Exception):
    """Paramètres refusés à l'enregistrement : {paramètre: message}."""

    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(f"{k} : {v}" for k, v in errors.items()))
        self.errors = errors


class BrickError(Exception):
    """Échec d'une action. permanent=True : inutile de réessayer (droit manquant, média supprimé…)."""

    def __init__(self, message: str, permanent: bool = True):
        super().__init__(message)
        self.permanent = permanent


class Postpone(Exception):
    """L'étape reprendra plus tard ; ce n'est pas un échec. status « on_hold » : en pause (brique « Attendre », attente
    d'une personne…) ; « running » : en action, un travail confié à un autre service (transcodage…) est en cours."""

    def __init__(self, until: datetime, output: dict, status: str = "on_hold"):
        super().__init__("étape reportée")
        self.until, self.output, self.status = until, output, status


@dataclass(frozen=True)
class Param:
    key: str
    type: str            # folder | bool | choice | fields | storage | text | template | number
    label: str
    required: bool = False
    help: str | None = None
    default: object = None
    choices: dict | None = None
    min: int | None = None
    max: int | None = None


@dataclass
class StepContext:
    db: Session
    principal: Principal
    asset: Asset | None
    params: dict
    output: dict | None = None          # sortie d'une exécution précédente de l'étape (reprise après Postpone)
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    workflow_name: str = ""
    run_id: str = ""


@dataclass(frozen=True)
class Brick:
    key: str
    kind: str            # trigger | action
    label: str
    description: str
    icon: str
    category: str
    params: tuple[Param, ...] = ()
    needs_asset: bool = True
    outputs: tuple[tuple[str, str], ...] = (("out", ""),)     # (clé, libellé) ; aucune : brique de fin

    def public(self) -> dict:
        return {"key": self.key, "kind": self.kind, "label": self.label, "description": self.description,
                "icon": self.icon, "category": self.category, "needs_asset": self.needs_asset,
                "outputs": [{"key": k, "label": lbl} for k, lbl in self.outputs],
                "params": [{k: v for k, v in p.__dict__.items() if v is not None} for p in self.params]}


# --- Outils communs -------------------------------------------------------------------------------------------------

_RIGHT_NAMES = {Right.READ: "lecture", Right.UPLOAD: "dépôt", Right.EDIT: "modification", Right.DELETE: "suppression",
                Right.ADMIN: "gestion du dossier"}


def _folder(db: Session, principal: Principal, value, right: Right = Right.READ) -> Folder:
    if not value:
        raise ValueError("choisissez un dossier")
    try:
        folder = db.get(Folder, uuid.UUID(str(value)))
    except ValueError:
        folder = None
    rights = effective_rights(db, principal, folder) if folder else frozenset()
    if Right.READ not in rights:
        raise ValueError("dossier introuvable ou inaccessible")
    if right not in rights:
        raise ValueError(f"droit « {_RIGHT_NAMES.get(right, right.value)} » requis sur ce dossier")
    return folder


def asset_kind(asset: Asset) -> str:
    detected = (asset.media_metadata or {}).get("detected_kind")
    if detected in ("video", "audio", "image"):
        return detected
    family = (asset.mime_type or "").split("/")[0]
    return family if family in ("video", "audio", "image") else "other"


def _require_asset(ctx: StepContext) -> Asset:
    if ctx.asset is None:
        raise BrickError("aucun média : cette brique agit sur le média qui a déclenché le workflow")
    return ctx.asset


def _check_right(ctx: StepContext, folder: Folder | None, right: Right, what: str) -> None:
    rights = effective_rights(ctx.db, ctx.principal, folder) if folder else frozenset()
    if right not in rights:
        raise BrickError(f"le propriétaire du workflow n'a plus le droit « {_RIGHT_NAMES[right]} » sur {what}")


# --- Gabarits de texte : {asset.code}, {asset.fields.programme}, {date}… (sans évaluation de code) ------------------

PLACEHOLDER_RE = re.compile(r"\{([a-z_]+(?:\.[a-z0-9_]+){0,2})\}")
TEMPLATE_VARS = {"asset.code": "ID court du média", "asset.title": "titre", "asset.filename": "nom du fichier",
                 "asset.id": "identifiant complet", "asset.kind": "type (video, audio, image)",
                 "workflow.name": "nom du workflow", "run.id": "identifiant de l'exécution",
                 "date": "date du jour (AAAA-MM-JJ)", "time": "heure (HH:MM:SS)"}


def template_errors(text: str) -> list[str]:
    """Variables inconnues d'un gabarit (vérifiées à l'enregistrement)."""
    bad = []
    for name in PLACEHOLDER_RE.findall(text or ""):
        if name in TEMPLATE_VARS or (name.startswith("asset.fields.") and name.count(".") == 2):
            continue
        bad.append("{" + name + "}")
    return bad


def render_template(text: str, ctx: StepContext) -> str:
    asset = ctx.asset

    def value(m: re.Match) -> str:
        name = m.group(1)
        if name.startswith("asset.") and asset is None:
            return ""
        if name.startswith("asset.fields."):
            v = (asset.fields or {}).get(name.split(".", 2)[2])
            return ", ".join(map(str, v)) if isinstance(v, list) else ("" if v is None else str(v))
        getters = {"asset.code": lambda: asset.code, "asset.title": lambda: asset.title,
                   "asset.filename": lambda: asset.filename, "asset.id": lambda: asset.id,
                   "asset.kind": lambda: asset_kind(asset), "workflow.name": lambda: ctx.workflow_name,
                   "run.id": lambda: ctx.run_id, "date": lambda: ctx.now.strftime("%Y-%m-%d"),
                   "time": lambda: ctx.now.strftime("%H:%M:%S")}
        if name not in getters:
            return m.group(0)
        v = getters[name]()
        return "" if v is None else str(v)
    return PLACEHOLDER_RE.sub(value, text or "")


# --- Déclencheurs ---------------------------------------------------------------------------------------------------

def _validate_asset_ready(db: Session, principal: Principal, params: dict) -> dict:
    errors, out = {}, {}
    try:
        out["folder_id"] = str(_folder(db, principal, params.get("folder_id")).id)
    except ValueError as exc:
        errors["folder_id"] = str(exc)
    out["include_subfolders"] = bool(params.get("include_subfolders", True))
    kind = params.get("media_kind") or "any"
    if kind not in MEDIA_KINDS:
        errors["media_kind"] = "type de média inconnu"
    out["media_kind"] = kind
    if errors:
        raise BrickInvalid(errors)
    return out


def trigger_matches(db: Session, trigger: dict, asset: Asset) -> bool:
    """Le média qui vient d'être indexé correspond-il au déclencheur « Média prêt » ?"""
    params = trigger.get("params") or {}
    if trigger.get("brick") != "asset.ready" or asset.folder_id is None:
        return False
    kind = params.get("media_kind") or "any"
    if kind != "any" and asset_kind(asset) != kind:
        return False
    if str(asset.folder_id) == params.get("folder_id"):
        return True
    if not params.get("include_subfolders", True):
        return False
    try:
        watched = db.get(Folder, uuid.UUID(params.get("folder_id") or ""))
    except ValueError:
        return False
    here = db.get(Folder, asset.folder_id)
    return bool(watched and here and here.path.startswith(watched.path))


# --- Actions --------------------------------------------------------------------------------------------------------

def _validate_metadata(db: Session, principal: Principal, params: dict) -> dict:
    from mam.api.metadata_field_routes import definitions
    from mam.metadata_fields import is_empty, validate_values
    values = params.get("fields")
    if not isinstance(values, dict) or not any(not is_empty(v) for v in values.values()):
        raise BrickInvalid({"fields": "renseignez au moins un champ"})
    values = {k: v for k, v in values.items() if not is_empty(v)}
    defs = definitions(db)
    active = {f.key for f in defs if f.active}
    unknown = [k for k in values if k not in active]
    if unknown:
        raise BrickInvalid({"fields": f"champ inconnu ou archivé : {', '.join(unknown)}"})
    # Validation de chaque valeur (type, liste de choix, date…), sans exiger les champs obligatoires non concernés.
    cleaned, errors = validate_values([f for f in defs if f.key in values], values, None)
    if errors:
        raise BrickInvalid({"fields": "; ".join(f"{k} : {v}" for k, v in errors.items())})
    return {"fields": cleaned}


def _run_metadata(ctx: StepContext) -> dict:
    from mam.api.metadata_field_routes import definitions
    from mam.metadata_fields import validate_values
    asset = _require_asset(ctx)
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.EDIT, "le dossier du média")
    defs = definitions(ctx.db)
    active = {f.key for f in defs if f.active}
    current = asset.fields or {}
    payload = {k: v for k, v in current.items() if k in active}
    mine = ctx.params.get("fields") or {}
    payload.update(mine)                                     # seuls les champs de la brique sont remplacés
    values, errors = validate_values(defs, payload, current)
    # Un champ obligatoire vide ailleurs sur la fiche n'empêche pas la brique d'écrire les siens.
    errors = {k: v for k, v in errors.items() if k in mine or v != "champ obligatoire"}
    if errors:
        raise BrickError("métadonnées refusées : " + "; ".join(f"{k} : {v}" for k, v in errors.items()))
    changed = sorted(k for k in mine if current.get(k) != values.get(k))
    if changed:
        asset.fields = values or None
    return {"changed": changed}


def _validate_move(db: Session, principal: Principal, params: dict) -> dict:
    from mam.api.deps import has_capability
    try:
        folder = _folder(db, principal, params.get("folder_id"))
    except ValueError as exc:
        raise BrickInvalid({"folder_id": str(exc)}) from None
    if Right.EDIT not in effective_rights(db, principal, folder) and not has_capability(db, principal, "assets.classify"):
        raise BrickInvalid({"folder_id": "droit « modification » requis sur le dossier cible"})
    return {"folder_id": str(folder.id)}


def _run_move(ctx: StepContext) -> dict:
    from mam.api.deps import has_capability
    asset = _require_asset(ctx)
    target = ctx.db.get(Folder, uuid.UUID(ctx.params["folder_id"]))
    if target is None:
        raise BrickError("dossier cible supprimé")
    if asset.folder_id == target.id:
        return {"moved": False}
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.EDIT, "le dossier du média")
    rights = effective_rights(ctx.db, ctx.principal, target)
    if Right.READ not in rights or (Right.EDIT not in rights and not has_capability(ctx.db, ctx.principal, "assets.classify")):
        raise BrickError("le propriétaire du workflow n'a plus le droit « modification » sur le dossier cible")
    source = asset.folder_id
    asset.folder_id = target.id
    return {"moved": True, "from_folder": str(source) if source else None, "to_folder": str(target.id)}


def _validate_send(db: Session, principal: Principal, params: dict) -> dict:
    from mam.api.deps import has_capability
    from mam.api.send_routes import _targets
    from mam.storages.spec import SpecError, validate_subdir
    errors = {}
    if not has_capability(db, principal, "assets.send"):
        raise BrickInvalid({"storage_id": "droit « Send to » requis"})
    allowed = {str(s.id) for s in _targets(db, principal)}
    if str(params.get("storage_id") or "") not in allowed:
        errors["storage_id"] = "choisissez un stockage de playout autorisé"
    try:
        subdir = validate_subdir(params.get("storage_subdir") or None, "storage_subdir")
    except SpecError as exc:
        errors["storage_subdir"] = str(exc)
        subdir = None
    if errors:
        raise BrickInvalid(errors)
    return {"storage_id": str(params["storage_id"]), "storage_subdir": subdir, "overwrite": bool(params.get("overwrite", False))}


def _run_send(ctx: StepContext) -> dict:
    from fastapi import HTTPException

    from mam.api.deps import has_capability
    from mam.api.send_routes import _check_name, _target
    from mam.models import SendJob
    from mam.send import default_filename, describe_delivery, validate_filename
    asset = _require_asset(ctx)
    if not has_capability(ctx.db, ctx.principal, "assets.send"):
        raise BrickError("le propriétaire du workflow n'a plus le droit « Send to »")
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.READ, "le dossier du média")
    try:
        storage = _target(ctx.db, ctx.principal, uuid.UUID(ctx.params["storage_id"]))
        filename = validate_filename(default_filename(asset.title, describe_delivery()["extension"]))
        _check_name(ctx.db, storage, ctx.params.get("storage_subdir"), filename, ctx.params.get("overwrite", False), False)
    except HTTPException as exc:
        detail = exc.detail
        message = detail.get("message") if isinstance(detail, dict) else detail
        if isinstance(message, list):
            message = "; ".join(str(m.get("msg", m)) for m in message)
        raise BrickError(f"Send to refusé : {message}") from None
    job = SendJob(asset_id=asset.id, storage_id=storage.id, storage_subdir=ctx.params.get("storage_subdir"), filename=filename,
                  overwrite=ctx.params.get("overwrite", False), status="pending", created_by=ctx.principal.user.id,
                  detail="en attente")
    ctx.db.add(job)
    ctx.db.flush()
    return {"send_id": str(job.id), "storage": storage.name, "filename": filename}


def _validate_wait(db: Session, principal: Principal, params: dict) -> dict:
    try:
        seconds = int(params.get("seconds"))
    except (TypeError, ValueError):
        raise BrickInvalid({"seconds": "nombre de secondes attendu"}) from None
    if not 1 <= seconds <= MAX_WAIT_SECONDS:
        raise BrickInvalid({"seconds": f"entre 1 et {MAX_WAIT_SECONDS} secondes (24 h)"})
    return {"seconds": seconds}


def _run_wait(ctx: StepContext) -> dict:
    if ctx.output and ctx.output.get("until"):
        until = datetime.fromisoformat(ctx.output["until"])
        if ctx.now >= until:
            return {"waited_seconds": ctx.params["seconds"]}
    else:
        until = ctx.now + timedelta(seconds=ctx.params["seconds"])
    raise Postpone(until, {"until": until.isoformat()})


def _text_param(params: dict, key: str, required: bool, max_len: int) -> str:
    text = str(params.get(key) or "").strip()
    if required and not text:
        raise BrickInvalid({key: "texte requis"})
    if len(text) > max_len:
        raise BrickInvalid({key: f"{max_len} caractères au plus"})
    bad = template_errors(text)
    if bad:
        raise BrickInvalid({key: f"variable inconnue : {', '.join(bad)}"})
    return text


def _validate_log(db: Session, principal: Principal, params: dict) -> dict:
    level = params.get("level") or "info"
    if level not in LOG_LEVELS:
        raise BrickInvalid({"level": "niveau inconnu"})
    return {"level": level, "message": _text_param(params, "message", True, 1000)}


def _run_log(ctx: StepContext) -> dict:
    message = render_template(ctx.params["message"], ctx)
    level = {"info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}[ctx.params.get("level", "info")]
    log.log(level, message, extra={"event": "workflow_log", "workflow": ctx.workflow_name, "run_id": ctx.run_id,
                                   "asset_id": str(ctx.asset.id) if ctx.asset else None})
    return {"message": message, "level": ctx.params.get("level", "info")}


def _validate_end(db: Session, principal: Principal, params: dict) -> dict:
    outcome = params.get("outcome") or "success"
    if outcome not in END_OUTCOMES:
        raise BrickInvalid({"outcome": "issue inconnue"})
    return {"outcome": outcome, "message": _text_param(params, "message", False, 500)}


def _run_end(ctx: StepContext) -> dict:
    return {"_end": ctx.params.get("outcome", "success"), "message": render_template(ctx.params.get("message") or "", ctx)}


# --- Catalogue ------------------------------------------------------------------------------------------------------

TRIGGERS: dict[str, tuple[Brick, object]] = {
    "asset.ready": (Brick("asset.ready", "trigger", "Média prêt",
                          "Quand un média déposé, enregistré ou indexé dans un dossier est prêt (indexation terminée).",
                          "media", "Déclencheurs",
                          (Param("folder_id", "folder", "Dossier surveillé", required=True),
                           Param("include_subfolders", "bool", "Inclure les sous-dossiers", default=True),
                           Param("media_kind", "choice", "Type de média", default="any", choices=MEDIA_KINDS))),
                    _validate_asset_ready),
    "manual": (Brick("manual", "trigger", "Lancement manuel",
                     "Uniquement à la demande, sur un média choisi (bouton « Lancer » de la page Workflows).", "play",
                     "Déclencheurs"),
               lambda db, principal, params: {}),
}

TEMPLATE_HELP = "Variables : {asset.code}, {asset.title}, {asset.filename}, {asset.fields.<clé>}, {workflow.name}, {date}, {time}."

ACTIONS: dict[str, tuple[Brick, object, object]] = {
    "metadata.set": (Brick("metadata.set", "action", "Écrire des métadonnées",
                           "Remplit les champs choisis du média (les autres champs ne changent pas).", "edit", "Métadonnées",
                           (Param("fields", "fields", "Valeurs", required=True,
                                  help="Champs de métadonnées descriptives (Paramètres) ; vide : champ non modifié."),)),
                     _validate_metadata, _run_metadata),
    "asset.move": (Brick("asset.move", "action", "Déplacer le média",
                         "Classe le média dans un autre dossier.", "move", "Médias",
                         (Param("folder_id", "folder", "Dossier cible", required=True),)),
                   _validate_move, _run_move),
    "send.to": (Brick("send.to", "action", "Send to",
                      "Envoie le média vers un stockage de playout (format pivot, conformité vérifiée), comme le bouton "
                      "Send to de la fiche ; le transcodage se fait sur le worker.", "send", "Médias",
                      (Param("storage_id", "storage", "Destination", required=True),
                       Param("storage_subdir", "text", "Sous-dossier", help="Facultatif, sur le stockage de playout."),
                       Param("overwrite", "bool", "Remplacer un fichier du même nom", default=False))),
                _validate_send, _run_send),
    "wait": (Brick("wait", "action", "Attendre", "Met le job en pause un certain temps avant la brique suivante.", "clock",
                   "Contrôle",
                   (Param("seconds", "number", "Délai (secondes)", required=True, default=60, min=1, max=MAX_WAIT_SECONDS),),
                   needs_asset=False),
             _validate_wait, _run_wait),
    "log": (Brick("log", "action", "Logs", "Écrit un message dans les logs (Loki, service workflow) et dans l'historique "
                  "de l'exécution.", "list", "Journal",
                  (Param("level", "choice", "Niveau", default="info", choices=LOG_LEVELS),
                   Param("message", "template", "Message", required=True, help=TEMPLATE_HELP)),
                  needs_asset=False),
            _validate_log, _run_log),
    "end": (Brick("end", "action", "Fin", "Termine l'exécution ici : les autres branches encore en cours sont abandonnées.",
                  "check", "Contrôle",
                  (Param("outcome", "choice", "Issue", default="success", choices=END_OUTCOMES),
                   Param("message", "template", "Message", help=TEMPLATE_HELP)),
                  needs_asset=False, outputs=()),
            _validate_end, _run_end),
}


def catalog() -> list[dict]:
    return [b.public() for b, _ in TRIGGERS.values()] + [b.public() for b, _, _ in ACTIONS.values()]


def brick_of(key: str) -> Brick | None:
    if key in TRIGGERS:
        return TRIGGERS[key][0]
    return ACTIONS[key][0] if key in ACTIONS else None


def _num(v, default=0) -> int:
    try:
        return max(-100000, min(100000, int(round(float(v)))))
    except (TypeError, ValueError):
        return default


def successors(graph: dict, node_id: str, port: str | None = None) -> list[str]:
    return [e["to"] for e in graph.get("edges", []) if e["from"] == node_id and (port is None or e["port"] == port)]


def incoming(graph: dict, node_id: str) -> list[dict]:
    return [e for e in graph.get("edges", []) if e["to"] == node_id]


def reachable(graph: dict, src: str, dst: str) -> bool:
    """Un job sur `src` peut-il encore arriver sur `dst` (src == dst compris) ?"""
    seen, todo = set(), [src]
    while todo:
        n = todo.pop()
        if n == dst:
            return True
        if n not in seen:
            seen.add(n)
            todo.extend(successors(graph, n))
    return False


def has_cycle(graph: dict) -> bool:
    state: dict[str, int] = {}

    def visit(n: str) -> bool:
        state[n] = 1
        for m in successors(graph, n):
            if state.get(m) == 1 or (m not in state and visit(m)):
                return True
        state[n] = 2
        return False
    return any(n["id"] not in state and visit(n["id"]) for n in graph.get("nodes", []))


def steps_to_end(graph: dict, node_id: str, done: set[str] | frozenset = frozenset()) -> int:
    """Nombre de briques restant au plus, celle-ci comprise, jusqu'à une brique sans suite ; les briques déjà
    passées (`done`, jonction de branches) ne comptent pas."""
    memo: dict[str, int] = {}

    def depth(n: str) -> int:
        if n not in memo:
            memo[n] = 1          # garde-fou (le graphe est sans cycle)
            memo[n] = (0 if n in done else 1) + max((depth(m) for m in successors(graph, n)), default=0)
        return memo[n]
    return depth(node_id)


def trigger_node(graph: dict) -> dict | None:
    return next((n for n in (graph or {}).get("nodes", []) if n.get("brick") in TRIGGERS), None)


def node_of(graph: dict, node_id: str) -> dict | None:
    return next((n for n in (graph or {}).get("nodes", []) if n.get("id") == node_id), None)


def validate_graph(db: Session, principal: Principal, graph: dict) -> tuple[dict, dict[str, str]]:
    """Graphe nettoyé et erreurs par emplacement (« nodes.2.folder_id », « edges.0 », « graph »)."""
    errors: dict[str, str] = {}
    raw_nodes = (graph or {}).get("nodes") or []
    raw_edges = (graph or {}).get("edges") or []
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
        return {"nodes": [], "edges": []}, {"graph": "graphe invalide"}
    if len(raw_nodes) > MAX_NODES:
        errors["graph"] = f"{MAX_NODES} briques au plus"
    nodes, ids = [], set()
    for i, node in enumerate(raw_nodes[:MAX_NODES]):
        node = node if isinstance(node, dict) else {}
        nid, key = str(node.get("id") or ""), node.get("brick")
        if not NODE_ID_RE.match(nid) or nid in ids:
            errors[f"nodes.{i}.id"] = "identifiant de brique invalide ou en double"
            continue
        ids.add(nid)
        if brick_of(key) is None:
            errors[f"nodes.{i}.brick"] = "brique inconnue"
            continue
        validator = TRIGGERS[key][1] if key in TRIGGERS else ACTIONS[key][1]
        try:
            params = validator(db, principal, node.get("params") or {})
        except BrickInvalid as exc:
            errors.update({f"nodes.{i}.{k}": v for k, v in exc.errors.items()})
            params = node.get("params") or {}
        nodes.append({"id": nid, "brick": key, "params": params, "x": _num(node.get("x")), "y": _num(node.get("y"))})
    by_id = {n["id"]: n for n in nodes}
    triggers = [n for n in nodes if n["brick"] in TRIGGERS]
    if len(triggers) != 1:
        errors["graph"] = "un déclencheur, et un seul, est requis"
    edges, seen = [], set()
    for i, edge in enumerate(raw_edges):
        edge = edge if isinstance(edge, dict) else {}
        src, dst, port = by_id.get(edge.get("from")), by_id.get(edge.get("to")), edge.get("port") or "out"
        if src is None or dst is None:
            errors[f"edges.{i}"] = "lien vers une brique absente"
            continue
        if port not in {k for k, _ in brick_of(src["brick"]).outputs}:
            errors[f"edges.{i}"] = "sortie inconnue"
            continue
        if dst["brick"] in TRIGGERS or src["id"] == dst["id"]:
            errors[f"edges.{i}"] = "lien impossible vers un déclencheur ou vers la même brique"
            continue
        sig = (src["id"], port, dst["id"])
        if sig not in seen:
            seen.add(sig)
            edges.append({"from": src["id"], "port": port, "to": dst["id"]})
    clean = {"nodes": nodes, "edges": edges}
    if has_cycle(clean):
        errors["graph"] = "boucle interdite : un lien revient vers une brique déjà passée"
    elif len(triggers) == 1 and not successors(clean, triggers[0]["id"]):
        errors["graph"] = "reliez le déclencheur à au moins une brique d'action"
    return clean, errors


def linear_graph(trigger: dict, steps: list[dict]) -> dict:
    """Ancienne forme (déclencheur + liste d'étapes) → graphe en ligne."""
    nodes = [{"id": "t", "brick": trigger.get("brick"), "params": trigger.get("params") or {}, "x": 40, "y": 80}]
    edges, prev = [], "t"
    for i, step in enumerate(steps or []):
        nid = f"s{i}"
        nodes.append({"id": nid, "brick": step.get("brick"), "params": step.get("params") or {}, "x": 320 + 280 * i, "y": 80})
        edges.append({"from": prev, "port": "out", "to": nid})
        prev = nid
    return {"nodes": nodes, "edges": edges}


def run_action(brick: str, ctx: StepContext) -> dict:
    if brick not in ACTIONS:
        raise BrickError(f"brique inconnue : {brick}")
    return ACTIONS[brick][2](ctx) or {}
