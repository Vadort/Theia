"""Briques des workflows : déclencheurs (quand un workflow démarre) et actions (ce qu'il fait), avec leurs paramètres.

Un workflow est un GRAPHE : des briques posées sur un canevas (nœuds) reliées par des liens. Un seul déclencheur ;
chaque action a une entrée et zéro, une ou plusieurs sorties (« out » ; plus tard « conforme » / « non conforme »
pour un QC…). Quand une étape se termine, les briques reliées à la sortie qu'elle a choisie deviennent prêtes
(branches parallèles possibles). Pas de boucle : le graphe est validé sans cycle à l'enregistrement.

Chaque brique décrit ses paramètres (catalogue lu par l'interface pour construire ses formulaires) et les valide à
l'enregistrement, avec les droits de la personne qui enregistre. Les actions revérifient les droits du propriétaire
du workflow à chaque exécution : un droit retiré entre-temps fait échouer l'étape, avec la raison.

Les actions n'écrivent qu'en base, dans la session de l'étape : l'action et « étape terminée » sont validées dans la
même transaction. Ce qui ne peut pas être annulé (mise en file d'une tâche, suppression d'un fichier du stockage
objet) est fait APRÈS la validation (`StepContext.after_commit`) : un échec avant validation ne laisse aucune trace.
Les traitements lourds (Send to, proxys : transcodage) sont seulement mis en file pour les services existants
(worker FFmpeg), jamais exécutés par le moteur.
"""
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from mam.auth import Principal
from mam.models import Asset, AssetStatus, Folder, Workflow
from mam.permissions import Right, effective_rights

log = logging.getLogger("mam.workflows")

MAX_NODES = 50
MAX_WAIT_SECONDS = 86400
NODE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
MEDIA_KINDS = {"any": "Tous les médias", "video": "Vidéos", "audio": "Sons", "image": "Images"}
LOG_LEVELS = {"info": "Information", "warning": "Avertissement", "error": "Erreur"}
END_OUTCOMES = {"success": "Terminé", "failure": "En échec"}
# Rangement de la palette : sections dans l'ordre d'un workflow, briques de la plus courante à la plus rare. La couleur d'une
# section vient de son rang (.wf-tone-N, css/app.css). Seule source : une brique oubliée ici fait échouer les tests.
PALETTE = {
    "Déclencheurs": ("asset.ready", "folder.watch", "search.match", "schedule.interval", "webhook.receive", "workflow.call", "manual"),
    "Fichiers et médias": ("asset.create", "asset.copy", "asset.link", "asset.move", "folder.move", "asset.archive", "asset.restore", "asset.restore_part",
                           "derivatives.regenerate", "asset.delete"),
    "Métadonnées": ("metadata.set", "metadata.read", "metadata.wait", "tags.remove", "asset.rename", "metadata.sidecar",
                    "metadata.write", "markers.add"),
    "Conversion": ("media.transcode", "media.rewrap", "media.convert", "media.upscale", "media.downscale", "media.audiomap",
                   "media.loudness", "media.timecode", "media.assemble", "media.master"),
    "Habillage et sous-titres": ("media.overlay", "media.slate", "media.transcribe", "media.subtitles"),
    "Analyse et contrôle": ("media.qc", "media.compare", "media.conform", "media.analyze", "media.detect", "media.pse", "media.ocr", "media.checksum",
                            "report.create"),
    "Livraison et échanges": ("send.to", "media.deposit", "delivery.send", "tams.send", "tams.import", "http.request", "notify.send"),
    "Logique et variables": ("flow.condition", "flow.split", "flow.join", "flow.foreach", "flow.call", "user.approve", "wait",
                             "event.wait", "flow.schedule", "var.set", "var.regex", "script.run", "log", "end"),
}
CATEGORIES = list(PALETTE)
# Briques pointues, réunies dans « Avancé » en bas de la palette, replié : elles gardent leur section (couleur, documentation).
ADVANCED = frozenset({
    "media.master", "media.convert", "media.upscale", "media.compare", "media.conform", "media.pse", "media.ocr", "media.checksum",
    "asset.restore_part", "derivatives.regenerate", "metadata.sidecar", "metadata.write", "tams.send", "tams.import", "http.request",
    "flow.foreach", "flow.schedule", "event.wait", "var.regex", "script.run"})
_PLACE = {key: (section, i) for section, keys in PALETTE.items() for i, key in enumerate(keys)}
CONDITIONS = {"equals": "est égal à", "contains": "contient", "not_empty": "est renseigné", "empty": "est vide"}
DELETE_MODES = {"asset": "L'asset seulement (l'original reste sur son stockage SMB/NFS)",
                "media": "L'asset et ses fichiers (purge, y compris sur le stockage SMB/NFS)"}
FOLDER_SOURCES = {"media": "Le dossier du média", "fixed": "Un dossier choisi"}
MAX_HOLD_HOURS = 720                     # attente d'une métadonnée ou d'une décision : 30 jours au plus
RECHECK_SECONDS = 15                     # attente d'une métadonnée : relecture toutes les 15 s
TAG_RE = re.compile(r"^[A-Za-z0-9_.-]{1,50}$")   # ASCII : comparé tel quel dans le JSON des mots-clés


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
    type: str            # folder | bool | choice | fields | field | storage | deposit_storage | api_endpoint | saved_search | naming | logo | text | template | code | number
    label: str
    required: bool = False
    help: str | None = None
    default: object = None
    choices: dict | None = None
    min: int | None = None
    max: int | None = None
    when: tuple | None = None        # (clé, (valeurs…)) : affiché seulement si l'autre paramètre a l'une de ces valeurs
    when_also: tuple | None = None    # 2e condition, même forme que `when` : les deux doivent être vraies
    choices_when: tuple | None = None    # (clé, {valeur: [choix permis]}) : choix proposés selon l'autre paramètre
    presets: dict | None = None          # profils : {clé: {"label", "values"}} appliqués d'un coup par l'éditeur
    field_types: tuple | None = None     # type « field » : seulement les champs de ces types (ex. ("bool",))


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
    step_id: str = ""
    linked_ports: frozenset = frozenset()     # sorties de cette brique reliées à une autre brique
    vars: dict = field(default_factory=dict)  # variables de l'exécution ({var.<alias>.<clé>}, {var.<nom>}, {error.*})
    node_id: str = ""
    graph: dict = field(default_factory=dict)
    after_commit: list = field(default_factory=list)     # appelés par le moteur une fois l'étape validée
    clip: dict | None = None            # exécution sur un subclip : {id, title, tc_in, tc_out} (secondes de l'original)


@dataclass(frozen=True)
class Brick:
    key: str
    kind: str            # trigger | action
    label: str
    description: str
    icon: str
    category: str        # ancien rangement ; la section affichée vient de PALETTE
    params: tuple[Param, ...] = ()
    needs_asset: bool = True
    outputs: tuple[tuple[str, str], ...] = (("out", ""),)     # (clé, libellé) ; aucune : brique de fin
    produces: tuple[tuple[str, str], ...] = ()                # variables proposées dans l'éditeur : (clé, description)

    def public(self) -> dict:
        return {"key": self.key, "kind": self.kind, "label": self.label, "description": self.description,
                "icon": self.icon, "category": _PLACE[self.key][0] if self.key in _PLACE else CATEGORIES[-1],
                "advanced": self.key in ADVANCED, "needs_asset": self.needs_asset,
                "outputs": [{"key": k, "label": lbl} for k, lbl in self.outputs],
                "produces": [{"key": k, "label": lbl} for k, lbl in self.produces],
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


INDEX_WAIT_SECONDS = 30
INDEX_WAIT_MAX = timedelta(hours=2)


def require_indexed(ctx: StepContext, asset: Asset) -> None:
    """Média pas encore indexé (indexer en retard, nouvel asset créé par une brique) : l'étape attend, « en attente »
    (rien n'est fait), jusqu'à 2 h ; indexation en échec, ou toujours pas finie au bout de 2 h : échec avec la raison."""
    from mam.models import AssetStatus
    if asset.status is AssetStatus.INDEXED:
        return
    if asset.status is AssetStatus.FAILED:
        raise BrickError("l'indexation du média a échoué : relancez-la depuis sa fiche, puis relancez le job")
    out = dict(ctx.output or {})
    since = out.get("index_wait_since")
    started = datetime.fromisoformat(since) if since else ctx.now
    if ctx.now - started > INDEX_WAIT_MAX:
        raise BrickError("l'indexation du média n'est pas terminée au bout de 2 h")
    out.update(index_wait_since=started.isoformat(), waiting=True, detail="en attente de l'indexation du média")
    raise Postpone(ctx.now + timedelta(seconds=INDEX_WAIT_SECONDS), out, status="running")


def _check_right(ctx: StepContext, folder: Folder | None, right: Right, what: str) -> None:
    rights = effective_rights(ctx.db, ctx.principal, folder) if folder else frozenset()
    if right not in rights:
        raise BrickError(f"le propriétaire du workflow n'a plus le droit « {_RIGHT_NAMES[right]} » sur {what}")


# --- Gabarits de texte : {asset.code}, {asset.fields.programme}, {date}… (sans évaluation de code) ------------------

PLACEHOLDER_RE = re.compile(r"\{([a-z_]+(?:\.[a-z0-9_]+){0,2})\}")
TEMPLATE_VARS = {"asset.code": "ID court du média", "asset.title": "titre", "asset.filename": "nom du fichier",
                 "asset.id": "identifiant complet", "asset.kind": "type (video, audio, image)",
                 "asset.ext": "extension du fichier (mxf, mp4…)",
                 "workflow.name": "nom du workflow", "run.id": "identifiant de l'exécution",
                 "date": "date du jour (AAAA-MM-JJ)", "time": "heure (HH:MM:SS)",
                 "subclip.title": "titre du subclip (exécution sur un subclip, sinon vide)",
                 "subclip.in": "point d'entrée du subclip (HH:MM:SS.mmm)", "subclip.out": "point de sortie du subclip",
                 "subclip.duration": "durée du subclip (s)"}


ERROR_VARS = ("error.message", "error.brick", "error.node")


def template_errors(text: str) -> list[str]:
    """Variables inconnues d'un gabarit (vérifiées à l'enregistrement ; les noms {var.…} le sont avec le graphe)."""
    bad = []
    for name in PLACEHOLDER_RE.findall(text or ""):
        if name in TEMPLATE_VARS or name in ERROR_VARS or (name.startswith("asset.fields.") and name.count(".") == 2):
            continue
        if name.startswith("var.") and name.count(".") in (1, 2):
            continue
        if name.startswith("hook.") and name.count(".") == 1:
            continue
        if name.startswith("const.") and name.count(".") == 1:     # existence vérifiée avec le graphe (Paramètres)
            continue
        bad.append("{" + name + "}")
    return bad


def _clock(s: float) -> str:
    return f"{int(s // 3600):02d}:{int(s // 60 % 60):02d}:{s % 60:06.3f}"


def render_template(text: str, ctx: StepContext, escape=None) -> str:
    """Variables remplacées par leur valeur ; `escape` (JSON, URL…) appliqué à chaque valeur insérée."""
    asset = ctx.asset

    def value(m: re.Match) -> str:
        out = raw(m)
        return escape(out) if escape and out != m.group(0) else out

    def raw(m: re.Match) -> str:
        name = m.group(1)
        if name.startswith(("var.", "error.", "hook.", "const.")):
            from mam.workflows.flow import lookup
            v = lookup(ctx.vars or {}, name if name.startswith("var.") else "x." + name)
            return "" if v is None else _shown(v)
        if name.startswith("asset.") and asset is None:
            return ""
        if name.startswith("asset.fields."):
            return _shown((asset.fields or {}).get(name.split(".", 2)[2]))
        getters = {"asset.code": lambda: asset.code, "asset.title": lambda: asset.title,
                   "asset.filename": lambda: asset.filename, "asset.id": lambda: asset.id,
                   "asset.kind": lambda: asset_kind(asset), "workflow.name": lambda: ctx.workflow_name,
                   "asset.ext": lambda: asset.filename.rsplit(".", 1)[1].lower() if "." in asset.filename else "",
                   "run.id": lambda: ctx.run_id, "date": lambda: ctx.now.strftime("%Y-%m-%d"),
                   "time": lambda: ctx.now.strftime("%H:%M:%S"),
                   "subclip.title": lambda: (ctx.clip or {}).get("title"),
                   "subclip.in": lambda: _clock(ctx.clip["tc_in"]) if ctx.clip else None,
                   "subclip.out": lambda: _clock(ctx.clip["tc_out"]) if ctx.clip else None,
                   "subclip.duration": lambda: f"{ctx.clip['tc_out'] - ctx.clip['tc_in']:.3f}" if ctx.clip else None}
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
    from mam.projects import SELFTEST_FILE, kind_of
    if trigger.get("brick") != "asset.ready" or asset.folder_id is None or asset.filename == SELFTEST_FILE or kind_of(asset.filename):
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


SCHEDULE_UNITS = {"minutes": "Minutes", "hours": "Heures", "days": "Jours"}
SCHEDULE_UNIT_SECONDS = {"minutes": 60, "hours": 3600, "days": 86400}
SCHEDULE_MIN_SECONDS = 600                # 10 min au plus souvent : la base n'est pas une horloge fine
SCHEDULE_MAX_SECONDS = 30 * 86400
SCHEDULE_TARGETS = {"none": "Sans média (une exécution par échéance)",
                    "folder": "Chaque média prêt d'un dossier (une exécution par média)"}
SCHEDULE_MAX_ASSETS = 500                 # médias traités par échéance (mode dossier)


def schedule_period(params: dict) -> int:
    """Intervalle du déclencheur « Planifié », en secondes."""
    return int(params.get("every") or 1) * SCHEDULE_UNIT_SECONDS.get(params.get("unit") or "hours", 3600)


def _validate_schedule(db: Session, principal: Principal, params: dict) -> dict:
    errors, out = {}, {}
    unit = params.get("unit") or "hours"
    if unit not in SCHEDULE_UNITS:
        errors["unit"] = "unité inconnue"
        unit = "hours"
    try:
        every = int(params.get("every") if params.get("every") not in (None, "") else 1)
    except (TypeError, ValueError):
        every = 0
    out.update(every=every, unit=unit)
    seconds = every * SCHEDULE_UNIT_SECONDS[unit]
    if every < 1 or seconds < SCHEDULE_MIN_SECONDS:
        errors["every"] = "toutes les 10 minutes au plus souvent"
    elif seconds > SCHEDULE_MAX_SECONDS:
        errors["every"] = "tous les 30 jours au plus"
    target = params.get("target") or "none"
    if target not in SCHEDULE_TARGETS:
        errors["target"] = "choix inconnu"
        target = "none"
    out["target"] = target
    if target == "folder":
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


def scheduled_assets(db: Session, params: dict, readable, limit: int = SCHEDULE_MAX_ASSETS) -> list[Asset]:
    """Mode dossier du déclencheur « Planifié » : médias prêts du dossier (sous-dossiers selon le réglage), du type
    choisi, lisibles par le propriétaire du workflow ; les plus anciens d'abord, `limit` au plus."""
    try:
        watched = db.get(Folder, uuid.UUID(params.get("folder_id") or ""))
    except ValueError:
        return []
    if watched is None:
        return []
    if params.get("include_subfolders", True):
        folder_ids = [f for f in db.scalars(select(Folder.id).where(Folder.path.startswith(watched.path)))]
    else:
        folder_ids = [watched.id]
    if readable is not None:
        folder_ids = [f for f in folder_ids if f in readable]
    if not folder_ids:
        return []
    kind = params.get("media_kind") or "any"
    out = []
    from mam.projects import media_only
    query = select(Asset).where(Asset.folder_id.in_(folder_ids), Asset.status == AssetStatus.INDEXED, media_only()) \
        .order_by(Asset.created_at, Asset.id)
    for asset in db.scalars(query.limit(limit * 5)):
        if kind == "any" or asset_kind(asset) == kind:
            out.append(asset)
            if len(out) >= limit:
                break
    return out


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
    # Valeur avec des variables ({var.…}, {asset.title}…) : vérifiée à l'exécution, une fois les variables remplacées.
    dynamic = {k: v for k, v in values.items() if any(PLACEHOLDER_RE.search(t) for t in _strings(v))}
    bad = [b for v in dynamic.values() for t in _strings(v) for b in template_errors(t)]
    if bad:
        raise BrickInvalid({"fields": "variable inconnue : " + ", ".join(sorted(set(bad)))})
    static = {k: v for k, v in values.items() if k not in dynamic}
    # Validation de chaque valeur (type, liste de choix, date…), sans exiger les champs obligatoires non concernés.
    cleaned, errors = validate_values([f for f in defs if f.key in static], static, None)
    if errors:
        raise BrickInvalid({"fields": "; ".join(f"{k} : {v}" for k, v in errors.items())})
    return {"fields": {k: (cleaned.get(k) if k in static else dynamic[k]) for k in values}}


def _rendered(value, ctx: StepContext):
    if isinstance(value, str):
        return render_template(value, ctx) if PLACEHOLDER_RE.search(value) else value
    if isinstance(value, list):
        return [_rendered(v, ctx) for v in value]
    return value


def _run_metadata(ctx: StepContext) -> dict:
    from mam.api.metadata_field_routes import definitions
    from mam.metadata_fields import validate_values
    asset = _require_asset(ctx)
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.EDIT, "le dossier du média")
    defs = definitions(ctx.db)
    active = {f.key for f in defs if f.active}
    current = asset.fields or {}
    payload = {k: v for k, v in current.items() if k in active}
    mine = {k: _rendered(v, ctx) for k, v in (ctx.params.get("fields") or {}).items()}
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
    sidecar = params.get("sidecar") or "none"
    if sidecar not in SIDECARS:
        raise BrickInvalid({"sidecar": "choix inconnu"})
    report = params.get("report") or "none"
    if report not in SEND_REPORTS:
        raise BrickInvalid({"report": "choix inconnu"})
    subtitles = params.get("subtitles") or "none"
    if subtitles not in SEND_SUBTITLES:
        raise BrickInvalid({"subtitles": "choix inconnu"})
    source = params.get("source") or "original"            # absent (import, API d'avant) : l'original, comme avant
    if source not in SEND_SOURCES:
        raise BrickInvalid({"source": "choix inconnu"})
    pad = bool(params.get("pad", True))
    return {"storage_id": str(params["storage_id"]), "source": source, "storage_subdir": subdir, "overwrite": bool(params.get("overwrite", False)),
            "pad": pad, "sidecar": sidecar, "subtitles": subtitles, "report": report if pad else "none"}


SEND_SOURCES = {"last": "Le dernier fichier produit par le workflow, sinon l'original", "original": "L'original"}

SEND_REPORTS = {"none": "Non", "pdf": "PDF (même nom, _rapport.pdf)", "html": "HTML (même nom, _rapport.html)"}


SEND_SUBTITLES = {"none": "Aucun", "srt": "SRT (même nom, .srt)", "vtt": "WebVTT (même nom, .vtt)",
                  "stl": "EBU-STL (même nom, .stl)", "scc": "SCC (même nom, .scc)",
                  "all": "Tous les formats produits"}

SIDECARS = {"none": "Aucun", "json": "JSON (même nom, .json)", "xml": "XML (même nom, .xml)"}


def sidecar_content(asset: Asset, fmt: str, filename: str, ctx: StepContext, labels: dict[str, str]) -> bytes:
    """Métadonnées du média à côté du fichier envoyé : identité, technique, informations de production."""
    data = {"theia": {"asset_id": str(asset.id), "code": asset.code, "workflow": ctx.workflow_name, "run_id": ctx.run_id,
                      "sent_at": ctx.now.isoformat()},
            "media": {"title": asset.title, "file": filename, "source_filename": asset.filename, "mime_type": asset.mime_type,
                      "duration_seconds": asset.duration_seconds, "size_bytes": asset.size_bytes},
            "fields": {k: v for k, v in (asset.fields or {}).items()}}
    if fmt == "json":
        import json
        return json.dumps(data, ensure_ascii=False, indent=2, default=str).encode("utf-8")
    from xml.sax.saxutils import escape, quoteattr

    def value(v) -> str:
        if isinstance(v, list):
            return "".join(f"<item>{escape(str(x))}</item>" for x in v)
        if isinstance(v, bool):
            return "true" if v else "false"
        return escape("" if v is None else str(v))
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<theia-metadata version="1">']
    for section in ("theia", "media"):
        lines.append(f"  <{section}>")
        lines += [f"    <{k}>{value(v)}</{k}>" for k, v in data[section].items()]
        lines.append(f"  </{section}>")
    lines.append("  <fields>")
    lines += [f"    <field key={quoteattr(k)} label={quoteattr(labels.get(k, k))}>{value(v)}</field>" for k, v in data["fields"].items()]
    lines += ["  </fields>", "</theia-metadata>"]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _run_send(ctx: StepContext) -> dict:
    from fastapi import HTTPException

    from mam.api.deps import has_capability
    from mam.api.send_routes import _check_name, _target
    from mam.models import SendJob
    from mam.send import default_filename, describe_delivery, file_plan, pivot_plan, validate_filename
    from mam.workflows.media_bricks import produced_media
    asset = _require_asset(ctx)
    pad = ctx.params.get("pad", True)
    if (ctx.output or {}).get("media_job"):             # sidecar / rapport en cours de dépôt (2e passage)
        from mam.workflows.media_bricks import await_job
        await_job(ctx, "deposit", {})
        out = {k: v for k, v in ctx.output.items() if k not in ("media_job", "progress", "detail")}
        out["message"] = " + ".join(x for x in (out.get("filename"), *(out.get("subtitle_names") or []), out.get("sidecar_name"),
                                               out.get("report_name")) if x)
        return out
    if not has_capability(ctx.db, ctx.principal, "assets.send"):
        raise BrickError("le propriétaire du workflow n'a plus le droit « Send to »")
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.READ, "le dossier du média")
    # Sous-titres cherchés avant de créer l'envoi : absents, rien ne part (jamais une livraison sans ses sous-titres).
    subs: dict = {}
    if (wanted := ctx.params.get("subtitles", "none")) != "none":
        from mam.workflows.media_bricks import produced_subtitles
        subs = {k: f for k, f in produced_subtitles(ctx).items() if wanted in ("all", k)}
        if not subs:
            raise BrickError("aucun sous-titre dans le format demandé avant ce Send to : placez une brique « Transcription » ou "
                             "« Sous-titres » avant")
    # Fichier des briques d'avant (transcodé, incrusté…) ; sur un subclip, c'est déjà le segment seul.
    made = produced_media(ctx) if ctx.params.get("source") == "last" else None
    try:
        storage = _target(ctx.db, ctx.principal, uuid.UUID(ctx.params["storage_id"]))
        # Sans PAD (contrôle qualité fait par une brique « Contrôle qualité ») : comme « Envoyer quand même », format
        # pivot déjà produit, ou produit pendant l'envoi, ou original tel quel ; ni transcodage PAD ni contrôle PAD.
        plan = None if pad else file_plan(made) if made else pivot_plan(ctx.db, asset, clip=bool(ctx.clip))
        if ctx.clip and not made and plan is not None and plan["mode"] == "original":
            raise BrickError("subclip sans PAD : aucun format pivot configuré (jamais l'original entier pour un subclip)")
        title = ctx.clip["title"] if ctx.clip and ctx.clip.get("title") else asset.title
        filename = validate_filename(default_filename(title, plan["extension"] if plan else describe_delivery()["extension"]))
        _check_name(ctx.db, storage, ctx.params.get("storage_subdir"), filename, ctx.params.get("overwrite", False), False)
    except HTTPException as exc:
        detail = exc.detail
        message = detail.get("message") if isinstance(detail, dict) else detail
        if isinstance(message, list):
            message = "; ".join(str(m.get("msg", m)) for m in message)
        raise BrickError(f"Send to refusé : {message}") from None
    job = SendJob(asset_id=asset.id, storage_id=storage.id, storage_subdir=ctx.params.get("storage_subdir"), filename=filename,
                  overwrite=ctx.params.get("overwrite", False), status="pending", created_by=ctx.principal.user.id,
                  source_file=made, kind="pad" if pad else "pivot", detail="en attente" if pad else f"en attente : {plan['label']}")
    if ctx.clip and made:
        job.clip_title, job.subclip_id = ctx.clip.get("title"), uuid.UUID(ctx.clip["id"]) if ctx.clip.get("id") else None
    elif ctx.clip:
        # Exécution sur un subclip : seul le segment est livré (même traitement que le Send to d'un subclip).
        job.clip_in, job.clip_out, job.clip_title = ctx.clip["tc_in"], ctx.clip["tc_out"], ctx.clip.get("title")
        job.subclip_id = uuid.UUID(ctx.clip["id"]) if ctx.clip.get("id") else None
    ctx.db.add(job)
    ctx.db.flush()
    out = {"send_id": str(job.id), "storage": storage.name, "filename": filename, "pad": pad, "sent_file": made.get("name") if made else asset.filename,
           **({} if pad else {"delivery": plan["label"]})}
    # Fichiers à côté du média, du même nom (fichier temporaire puis nom final, par le service transcoder, en un seul
    # travail) : sous-titres ; sidecar de métadonnées ; rapport du workflow (avec le PAD seulement). Un nom déjà pris : remplacé
    # seulement si « Remplacer » est coché.
    deposits = []
    stem = filename.rsplit(".", 1)[0]
    if subs:
        out["subtitle_names"] = [f"{stem}.{ext}" for ext in subs]
        deposits += [{"source_key": f["key"], "size": f.get("size"), "filename": f"{stem}.{ext}"} for ext, f in subs.items()]
    fmt = ctx.params.get("sidecar", "none")
    if fmt != "none":
        import io
        from mam.api.metadata_field_routes import definitions
        from mam.storage import get_storage
        from mam.workflows import media
        name = f"{stem}.{fmt}"
        content = sidecar_content(asset, fmt, filename, ctx, {f.key: f.label for f in definitions(ctx.db)})
        key = f"{media.WORK_PREFIX}{ctx.run_id}/{uuid.uuid4().hex}.{fmt}"
        get_storage().put(key, io.BytesIO(content), "application/json" if fmt == "json" else "application/xml")
        out["sidecar_name"] = name
        deposits.append({"source_key": key, "size": len(content), "filename": name})
    rfmt = ctx.params.get("report", "none") if pad else "none"
    if rfmt != "none":
        # Rapport d'une brique « Rapport » déjà faite (même format), sinon produit ici (étapes faites jusqu'à l'envoi).
        from mam.models import WorkflowStep
        report_file = None
        for step in ctx.db.scalars(select(WorkflowStep).where(WorkflowStep.run_id == uuid.UUID(ctx.run_id),
                                                              WorkflowStep.status == "succeeded", WorkflowStep.brick == "report.create")
                                   .order_by(WorkflowStep.finished_at.desc())):
            report_file = next((f for f in (step.output or {}).get("report_files") or [] if f.get("ext") == rfmt), None)
            if report_file:
                break
        if report_file is None:
            from mam.workflows.delivery_bricks import make_report
            report_file = make_report(ctx, rfmt, "Rapport de livraison — {asset.title}", True, False)[0]
        out["report_name"] = f"{stem}_rapport.{rfmt}"
        deposits.append({"source_key": report_file["key"], "size": report_file["size"], "filename": out["report_name"]})
    if deposits:
        from mam.workflows.media_bricks import await_job
        await_job(ctx, "deposit", {**deposits[0], "files": deposits, "storage_id": str(storage.id),
                                   "subdir": ctx.params.get("storage_subdir"),
                                   "conflict": "overwrite" if ctx.params.get("overwrite") else "fail"}, out)
    return out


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


VAR_TYPES = {"text": "Texte", "number": "Nombre", "bool": "Oui / non"}


def _validate_var_set(db: Session, principal: Principal, params: dict) -> dict:
    from mam.workflows.flow import ALIAS_RE, RESERVED
    errors: dict = {}
    name = str(params.get("name") or "").strip()
    if not ALIAS_RE.match(name) or name in RESERVED:
        errors["name"] = "nom invalide : minuscules, chiffres et _ (ex. code_programme)"
    try:
        value = _text_param(params, "value", False, 2000)
    except BrickInvalid as exc:
        errors.update(exc.errors)
        value = ""
    if bad := template_errors(value):
        errors["value"] = "variable inconnue : " + ", ".join(bad)
    kind = params.get("type") or "text"
    if kind not in VAR_TYPES:
        errors["type"] = "type inconnu"
    if errors:
        raise BrickInvalid(errors)
    return {"name": name, "value": value, "type": kind}


def _run_var_set(ctx: StepContext) -> dict:
    from mam.metadata_fields import BOOL_FALSE, BOOL_TRUE
    from mam.workflows.flow import _number
    name, text = ctx.params["name"], render_template(ctx.params.get("value") or "", ctx)
    kind = ctx.params.get("type", "text")
    if kind == "number":
        value = _number(text) if text.strip() else None
        if value is None and text.strip():
            raise BrickError(f"« {text[:80]} » n'est pas un nombre (variable {name})")
        value = int(value) if value is not None and value.is_integer() else value
    elif kind == "bool":
        folded = text.strip().casefold()
        if folded not in BOOL_TRUE | BOOL_FALSE | {""}:
            raise BrickError(f"« {text[:80]} » n'est ni oui ni non (variable {name})")
        value = folded in BOOL_TRUE
    else:
        value = text
    return {"vars": {name: value}, "message": f"{{var.{name}}} = {_shown(value) if value not in (None, '') else '(vide)'}"[:300]}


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


# --- Déclencheur « Recherche enregistrée » --------------------------------------------------------------------------

def _validate_search_match(db: Session, principal: Principal, params: dict) -> dict:
    from mam.models import SavedSearch
    from mam.search.saved import SavedSearchInvalid, to_search_params
    errors = {}
    saved = None
    try:
        saved = db.get(SavedSearch, uuid.UUID(str(params.get("saved_search_id") or "")))
    except ValueError:
        saved = None
    if saved is None or not (saved.shared or saved.owner_id == principal.user.id or principal.user.is_admin):
        errors["saved_search_id"] = "choisissez une recherche enregistrée (la vôtre ou une recherche partagée)"
        saved = None
    else:
        try:
            to_search_params(db, saved.params)
        except SavedSearchInvalid as exc:
            errors["saved_search_id"] = f"recherche invalide : {exc}"
    # Mot-clé anti-boucle : posé sur le média au lancement ; le média ne correspond plus à la recherche du workflow.
    tag = str(params.get("tag") or "").strip() or f"wf-{uuid.uuid4().hex[:6]}"
    if not TAG_RE.match(tag):
        errors["tag"] = "1 à 50 caractères : lettres sans accent, chiffres, « _ », « . » ou « - »"
    if errors:
        raise BrickInvalid(errors)
    return {"saved_search_id": str(saved.id), "tag": tag}


def add_tag(asset: Asset, tag: str) -> bool:
    """Ajoute le mot-clé (s'il n'y est pas déjà, casse et accents indifférents) ; True si ajouté."""
    from mam.search.query import fold
    fields = dict(asset.fields or {})
    tags = fields.get("tags") if isinstance(fields.get("tags"), list) else []
    if any(fold(str(t)) == fold(tag) for t in tags):
        return False
    fields["tags"] = [*tags, tag]
    asset.fields = fields
    return True


def _split_tags(text: str) -> list[str]:
    return [" ".join(t.split()) for t in str(text or "").split(",") if t.strip()]


def _validate_tags_remove(db: Session, principal: Principal, params: dict) -> dict:
    tags = _split_tags(params.get("tags"))
    errors = {}
    if len(tags) > 30 or any(len(t) > 50 for t in tags):
        errors["tags"] = "30 mots-clés au plus, de 50 caractères chacun"
    triggers = bool(params.get("trigger_tags", False))
    uncheck = str(params.get("uncheck_field") or "").strip()
    if uncheck:
        from mam.api.metadata_field_routes import definitions
        bools = {f.key for f in definitions(db) if f.active and f.type == "bool"}
        if uncheck not in bools:
            errors["uncheck_field"] = "choisissez un champ Oui / non actif"
    if not tags and not triggers and not uncheck:
        errors["tags"] = "indiquez les mots-clés à retirer, cochez « mots-clés anti-boucle » ou choisissez un champ à décocher"
    if errors:
        raise BrickInvalid(errors)
    return {"tags": ", ".join(tags), "trigger_tags": triggers, "uncheck_field": uncheck or None}


def trigger_tags(db: Session) -> list[str]:
    """Mots-clés anti-boucle de tous les workflows « Recherche enregistrée » (actifs ou non)."""
    return sorted({str((w.trigger or {}).get("params", {}).get("tag") or "") for w in db.scalars(select(Workflow))
                   if (w.trigger or {}).get("brick") == "search.match"} - {""})


def _run_tags_remove(ctx: StepContext) -> dict:
    """Retire des mots-clés du média (casse et accents indifférents) : avec les mots-clés anti-boucle, le média
    redevient candidat des workflows « Recherche enregistrée » à leur prochain passage."""
    from mam.search.query import fold
    asset = _require_asset(ctx)
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.EDIT, "le dossier du média")
    wanted = _split_tags(ctx.params.get("tags")) + (trigger_tags(ctx.db) if ctx.params.get("trigger_tags") else [])
    drop = {fold(t) for t in wanted}
    fields = dict(asset.fields or {})
    tags = fields.get("tags") if isinstance(fields.get("tags"), list) else []
    removed = [t for t in tags if fold(str(t)) in drop]
    unchecked = None
    key = ctx.params.get("uncheck_field")
    if key:
        if key not in {k for k, _ in _bool_fields(ctx.db)}:
            raise BrickError(f"le champ « {key} » n'est plus un champ Oui / non actif : corrigez la brique")
        if fields.get(key) is not False:
            fields[key] = False                          # décoché : « non »
            asset.fields = fields
            unchecked = key
    if removed:
        kept = [t for t in tags if fold(str(t)) not in drop]
        if kept:
            fields["tags"] = kept
        else:
            fields.pop("tags", None)
        asset.fields = fields or None
    parts = [("mots-clés retirés : " + ", ".join(map(str, removed))) if removed else ""]
    if unchecked:
        parts.append(f"« {dict(_bool_fields(ctx.db))[unchecked]} » décoché")
    message = " ; ".join(p for p in parts if p) or "rien à changer sur le média"
    return {"removed": removed, "unchecked": unchecked, "message": message}


def _bool_fields(db: Session) -> list[tuple[str, str]]:
    from mam.api.metadata_field_routes import definitions
    return [(f.key, f.label) for f in definitions(db) if f.active and f.type == "bool"]


# --- Conditions sur une métadonnée (Lire, Attendre) -----------------------------------------------------------------

def _active_field_keys(db: Session) -> dict[str, str]:
    from mam.api.metadata_field_routes import definitions
    return {f.key: f.label for f in definitions(db) if f.active}


def _validate_condition(db: Session, params: dict, *, timeout: bool) -> dict:
    errors, out = {}, {}
    fields = _active_field_keys(db)
    key = params.get("field")
    if key not in fields:
        errors["field"] = "choisissez un champ de métadonnées actif"
    out["field"] = key
    op = params.get("condition") or "not_empty"
    if op not in CONDITIONS:
        errors["condition"] = "condition inconnue"
    out["condition"] = op
    try:
        out["value"] = _text_param(params, "value", op in ("equals", "contains"), 500) if op in ("equals", "contains") else ""
    except BrickInvalid as exc:
        errors.update(exc.errors)
    if timeout:
        try:
            hours = int(params.get("timeout_hours") or 0)
        except (TypeError, ValueError):
            hours = -1
        if not 0 <= hours <= MAX_HOLD_HOURS:
            errors["timeout_hours"] = f"entre 0 (sans limite) et {MAX_HOLD_HOURS} heures"
        out["timeout_hours"] = hours
    if errors:
        raise BrickInvalid(errors)
    return out


def condition_holds(value, condition: str, expected: str) -> bool:
    from mam.search.query import fold
    empty = value is None or (isinstance(value, str) and not value.strip()) or value == []
    if condition == "empty":
        return empty
    if condition == "not_empty":
        return not empty
    if empty:
        return False
    if isinstance(value, bool):                          # champ Oui / non : « oui », « non », « true »…
        from mam.metadata_fields import BOOL_FALSE, BOOL_TRUE
        text = (expected or "").strip().casefold()
        if condition == "equals":
            return (text in BOOL_TRUE and value) or (text in BOOL_FALSE and not value)
        return fold(expected or "") in ("oui" if value else "non")
    values = value if isinstance(value, list) else [value]
    want = fold(expected or "")
    if condition == "equals":
        return any(fold(str(v)) == want for v in values)
    return any(want in fold(str(v)) for v in values)


def _shown(value) -> str:
    if isinstance(value, bool):
        return "oui" if value else "non"
    return ", ".join(map(str, value)) if isinstance(value, list) else ("" if value is None else str(value))


def _read_condition(ctx: StepContext) -> tuple[bool, str]:
    asset = _require_asset(ctx)
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.READ, "le dossier du média")
    key = ctx.params["field"]
    if key not in _active_field_keys(ctx.db):
        raise BrickError(f"le champ « {key} » a été archivé ou supprimé : corrigez la brique")
    value = (asset.fields or {}).get(key)
    return condition_holds(value, ctx.params.get("condition", "not_empty"), render_template(ctx.params.get("value") or "", ctx)), _shown(value)


def _run_metadata_read(ctx: StepContext) -> dict:
    match, value = _read_condition(ctx)
    return {"_port": "yes" if match else "no", "field": ctx.params["field"], "value": value, "match": match}


def _hours_elapsed(ctx: StepContext, since: datetime) -> bool:
    hours = int(ctx.params.get("timeout_hours") or 0)
    return bool(hours) and ctx.now >= since + timedelta(hours=hours)


def _since(ctx: StepContext) -> datetime:
    raw = (ctx.output or {}).get("since")
    return datetime.fromisoformat(raw) if raw else ctx.now


def _run_metadata_wait(ctx: StepContext) -> dict:
    match, value = _read_condition(ctx)
    since = _since(ctx)
    if match:
        return {"_port": "ok", "field": ctx.params["field"], "value": value}
    if _hours_elapsed(ctx, since):
        return {"_port": "timeout", "field": ctx.params["field"], "value": value}
    label = _active_field_keys(ctx.db).get(ctx.params["field"], ctx.params["field"])
    expected = f" « {ctx.params.get('value')} »" if ctx.params.get("value") else ""
    raise Postpone(ctx.now + timedelta(seconds=RECHECK_SECONDS),
                   {"since": since.isoformat(), "message": f"attend : {label} {CONDITIONS[ctx.params['condition']]}{expected}"})


# --- Validation par une personne ------------------------------------------------------------------------------------

def _validate_approve(db: Session, principal: Principal, params: dict) -> dict:
    message = _text_param(params, "message", False, 500)
    try:
        hours = int(params.get("timeout_hours") or 0)
    except (TypeError, ValueError):
        hours = -1
    if not 0 <= hours <= MAX_HOLD_HOURS:
        raise BrickInvalid({"timeout_hours": f"entre 0 (sans limite) et {MAX_HOLD_HOURS} heures"})
    return {"message": message, "timeout_hours": hours}


def _run_approve(ctx: StepContext) -> dict:
    out = dict(ctx.output or {})
    decision = out.get("decision")
    if decision in ("approved", "rejected"):
        return {"_port": decision, **{k: out.get(k) for k in ("decision", "decided_by", "comment", "message", "decided_at")}}
    since = _since(ctx)
    message = out.get("message") or render_template(ctx.params.get("message") or "", ctx) or "Valider ce média ?"
    if _hours_elapsed(ctx, since):
        return {"_port": "timeout", "message": message}
    hours = int(ctx.params.get("timeout_hours") or 0)
    until = since + timedelta(hours=hours) if hours else ctx.now + timedelta(days=1)   # sans limite : relu chaque jour
    raise Postpone(until, {"awaiting": "decision", "since": since.isoformat(), "message": message})


# --- Renommer selon une convention ----------------------------------------------------------------------------------

def _validate_rename(db: Session, principal: Principal, params: dict) -> dict:
    from mam.api.settings_routes import get_naming
    conv = params.get("convention")
    if conv not in {c["id"] for c in get_naming(db)}:
        raise BrickInvalid({"convention": "choisissez une convention (Paramètres → Conventions de nommage)"})
    return {"convention": conv}


def _run_rename(ctx: StepContext) -> dict:
    from mam.api.settings_routes import get_naming
    asset = _require_asset(ctx)
    conv = next((c for c in get_naming(ctx.db) if c["id"] == ctx.params.get("convention")), None)
    if conv is None:
        raise BrickError(f"convention de nommage « {ctx.params.get('convention')} » retirée des paramètres")
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.EDIT, "le dossier du média")
    title = " ".join(render_template(conv["pattern"], ctx).split())[:255]
    if not title:
        raise BrickError(f"la convention « {conv['name']} » donne un titre vide pour ce média (champ non renseigné ?)")
    if title == asset.title:
        return {"renamed": False, "new_title": title}
    old, asset.title = asset.title, title
    return {"renamed": True, "old_title": old, "new_title": title, "convention": conv["name"]}


# --- Déplacer un dossier --------------------------------------------------------------------------------------------

def _validate_folder_move(db: Session, principal: Principal, params: dict) -> dict:
    from mam.permissions import can_create_child
    errors, out = {}, {}
    source = params.get("source") or "media"
    if source not in FOLDER_SOURCES:
        errors["source"] = "choix inconnu"
    out["source"] = source
    out["folder_id"] = None
    if source == "fixed":
        try:
            out["folder_id"] = str(_folder(db, principal, params.get("folder_id")).id)
        except ValueError as exc:
            errors["folder_id"] = str(exc)
    try:
        target = _folder(db, principal, params.get("target_id"))
        if not can_create_child(effective_rights(db, principal, target)):
            errors["target_id"] = "droit « modification » requis sur le dossier de destination"
        out["target_id"] = str(target.id)
    except ValueError as exc:
        errors["target_id"] = str(exc)
    if not errors and out["folder_id"] == out["target_id"]:
        errors["target_id"] = "un dossier ne peut pas être déplacé dans lui-même"
    if errors:
        raise BrickInvalid(errors)
    return out


def _run_folder_move(ctx: StepContext) -> dict:
    from sqlalchemy import select

    from mam.models import SearchOutbox
    from mam.permissions import can_create_child, can_rename_or_delete
    db = ctx.db
    if ctx.params.get("source") == "fixed":
        folder = db.get(Folder, uuid.UUID(ctx.params["folder_id"]))
        if folder is None:
            raise BrickError("dossier à déplacer supprimé")
    else:
        asset = _require_asset(ctx)
        folder = db.get(Folder, asset.folder_id) if asset.folder_id else None
        if folder is None:
            raise BrickError("le média n'est dans aucun dossier")
    target = db.get(Folder, uuid.UUID(ctx.params["target_id"]))
    if target is None:
        raise BrickError("dossier de destination supprimé")
    if folder.parent_id == target.id:
        return {"moved": False, "folder": folder.name}
    if target.path.startswith(folder.path):
        raise BrickError(f"« {folder.name} » ne peut pas aller dans lui-même ou dans un de ses sous-dossiers")
    parent = db.get(Folder, folder.parent_id) if folder.parent_id else None
    rights = effective_rights(db, ctx.principal, folder)
    if not can_rename_or_delete(rights, effective_rights(db, ctx.principal, parent) if parent else None):
        raise BrickError(f"le propriétaire du workflow n'a pas le droit de déplacer « {folder.name} » (gestion du dossier requise)")
    if not can_create_child(effective_rights(db, ctx.principal, target)):
        raise BrickError("le propriétaire du workflow n'a plus le droit « modification » sur le dossier de destination")
    if db.scalar(select(Folder.id).where(Folder.parent_id == target.id, Folder.name == folder.name)) is not None:
        raise BrickError(f"un dossier « {folder.name} » existe déjà dans « {target.name} »")
    old, new = folder.path, target.path + f"{folder.id}/"
    subtree = list(db.scalars(select(Folder).where(Folder.path.startswith(old, autoescape=True))))
    for f in subtree:
        f.path = new + f.path[len(old):]
    source_parent = folder.parent_id
    folder.parent_id = target.id
    ids = list(db.scalars(select(Asset.id).where(Asset.folder_id.in_([f.id for f in subtree]))))
    db.add_all(SearchOutbox(asset_id=i) for i in ids)      # chemin du dossier indexé (recherche « sous-dossiers »)
    return {"moved": True, "folder_id": str(folder.id), "folder": folder.name, "to": target.name, "assets": len(ids),
            "from_parent": str(source_parent) if source_parent else None, "to_parent": str(target.id)}


# --- Supprimer ------------------------------------------------------------------------------------------------------

def _validate_delete(db: Session, principal: Principal, params: dict) -> dict:
    from mam.api.deps import has_capability
    mode = params.get("mode") or "asset"
    if mode not in DELETE_MODES:
        raise BrickInvalid({"mode": "choix inconnu"})
    if not has_capability(db, principal, "assets.delete"):
        raise BrickInvalid({"mode": "droit « supprimer des médias » requis"})
    return {"mode": mode}


def _run_delete(ctx: StepContext) -> dict:
    """« L'asset seulement » : la fiche, l'original reste sur son stockage SMB/NFS (refusé pour un original déposé dans
    Theia). « L'asset et ses fichiers » : fiche et fichiers de Theia ; un original sur un stockage SMB/NFS est
    supprimé du partage d'abord (travail confié au nœud media, stockage en écriture requis), la fiche ensuite — un
    échec de la purge laisse le média intact. Un fichier encore désigné par une copie virtuelle n'est jamais supprimé."""
    from mam.api.deps import has_capability

    from mam.storage_refs import removable
    from mam.storages.files import parse_key
    asset = _require_asset(ctx)
    if not has_capability(ctx.db, ctx.principal, "assets.delete"):
        raise BrickError("le propriétaire du workflow n'a plus le droit « supprimer des médias »")
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.DELETE, "le dossier du média")
    from mam import subclips
    child = asset.subclip_id is not None                       # subclip : l'original appartient au parent, jamais touché
    external = None if child else parse_key(asset.storage_key)
    mode = "media" if child else ctx.params.get("mode", "asset")
    if mode == "asset" and external is None:
        raise BrickError("l'original de ce média est dans le stockage de Theia : choisissez « L'asset et ses fichiers » "
                         "pour le supprimer (garder le fichier sans fiche le rendrait introuvable)")
    from mam.storage_refs import shared_by_others
    shared = not child and shared_by_others(ctx.db, asset)
    purged = None
    if mode == "media" and external is not None and not shared:
        from mam.models import Storage
        from mam.workflows.media_bricks import await_job
        storage = ctx.db.get(Storage, external[0])
        if storage is None:
            raise BrickError("stockage SMB/NFS de l'original supprimé")
        if storage.read_only:
            raise BrickError(f"« {storage.name} » est en lecture seule : le fichier ne peut pas être supprimé du partage "
                             "(passez le stockage en écriture, ou choisissez « L'asset seulement »)")
        job = await_job(ctx, "purge", {"storage_id": str(storage.id), "path": external[1]})
        purged = job.result or {}
    keys = [d.storage_key for d in asset.derivatives if not d.uses_original] + [v.storage_key for v in asset.versions] \
        + [a.storage_key for a in asset.attachments]
    if mode == "media" and external is None and not child:
        keys.insert(0, asset.storage_key)
    info = {"deleted": True, "mode": mode, "title": asset.title, "code": asset.code,
            "folder_id": str(asset.folder_id) if asset.folder_id else None,
            "source_kept": external is not None and purged is None}
    if purged is not None:
        info["source_removed"] = bool(purged.get("removed"))
        info["source_path"] = f"{purged.get('storage')} › {purged.get('path')}"
    if shared:
        info["message"] = "fichier original conservé : une copie virtuelle le désigne encore"
    from mam.asset_files import release_files
    # Fichiers produits par les workflows (supprimés à la fin de ce job) ; à côté de l'original : seulement avec lui.
    if child:
        info["message"] = "subclip supprimé ; le média d'origine est conservé"
        keys = subclips.delete_child(ctx.db, asset)
        beside = 0
    else:
        keys += subclips.delete_children(ctx.db, asset)
        beside = release_files(ctx.db, asset, network=mode == "media" and not shared)
        ctx.db.delete(asset)
    if beside:
        info["companion_files"] = beside
    ctx.db.flush()
    ctx.asset = None
    keys = removable(ctx.db, keys)
    info["files"] = len(keys)

    def purge() -> None:
        from mam.storage import get_storage
        storage, orphans = get_storage(), []
        for key in keys:
            try:
                storage.delete(key)
            except Exception:
                orphans.append(key)
        if orphans:
            log.error("média supprimé par un workflow mais fichiers restés dans le stockage objet (orphelins)",
                      extra={"event": "storage_orphans", "orphans": orphans, "run_id": ctx.run_id,
                             "action": "supprimer les objets listés dans « orphans » du stockage objet (MinIO) si l'espace est nécessaire"})
    ctx.after_commit.append(purge)
    return info


# --- Relancer proxy, forme d'onde, vignette -------------------------------------------------------------------------

REGEN_KINDS = {"proxy": ("Proxy", ("video",), "mp4", "mp4"), "waveform": ("Forme d'onde", ("video",), None, None),
               "thumbnail": ("Vignette", ("video", "image"), "jpeg", "jpg")}


def _validate_regenerate(db: Session, principal: Principal, params: dict) -> dict:
    from mam.api.deps import has_capability
    out = {k: bool(params.get(k, k == "proxy")) for k in REGEN_KINDS}
    if not any(out.values()):
        raise BrickInvalid({"proxy": "cochez au moins un traitement à relancer"})
    if not has_capability(db, principal, "jobs.retry"):
        raise BrickInvalid({"proxy": "droit « Relancer les traitements » requis"})
    return out


def _run_regenerate(ctx: StepContext) -> dict:
    from sqlalchemy import select

    from mam.api.deps import has_capability
    from mam.models import Derivative, DerivativeKind, DerivativeStatus
    asset = _require_asset(ctx)
    if not has_capability(ctx.db, ctx.principal, "jobs.retry"):
        raise BrickError("le propriétaire du workflow n'a plus le droit « Relancer les traitements »")
    _check_right(ctx, ctx.db.get(Folder, asset.folder_id) if asset.folder_id else None, Right.EDIT, "le dossier du média")
    require_indexed(ctx, asset)
    from mam.storage_refs import archived_reason
    if (reason := archived_reason(asset)) and (ctx.params.get("proxy") or ctx.params.get("thumbnail")):
        raise BrickError(reason)                     # l'original n'est plus là : le proxy en place ne doit pas être perdu
    detected = (asset.media_metadata or {}).get("detected_kind")
    launched, skipped = [], []
    # Verrou de l'asset AVANT ceux des dérivés : le transcoder (et tout flush qui modifie un dérivé) met à jour l'asset
    # puis le dérivé ; dans l'ordre inverse, les deux transactions s'attendaient (deadlock vu au test de charge).
    ctx.db.execute(select(Asset.id).where(Asset.id == asset.id).with_for_update())
    for key, (label, accepted, fmt, ext) in REGEN_KINDS.items():
        if not ctx.params.get(key):
            continue
        if detected not in accepted:
            skipped.append(f"{label} : sans objet pour ce type de média")
            continue
        kind = DerivativeKind(key)
        deriv = ctx.db.scalar(select(Derivative).where(Derivative.asset_id == asset.id, Derivative.kind == kind).with_for_update())
        if deriv is not None and deriv.status in (DerivativeStatus.PENDING, DerivativeStatus.PROCESSING):
            skipped.append(f"{label} : déjà en cours")
            continue
        if deriv is not None:
            deriv.status, deriv.error, deriv.progress, deriv.removed_at = DerivativeStatus.PENDING, None, None, None
        elif fmt:                                    # forme d'onde : ligne créée par le worker (proxy prêt requis)
            ctx.db.add(Derivative(asset_id=asset.id, kind=kind, format=fmt, attempts=0, status=DerivativeStatus.PENDING,
                                  storage_key=f"derivatives/{asset.id}/{key}.{ext}"))
        launched.append(key)
    asset_id = str(asset.id)

    def enqueue() -> None:
        from mam.queue import get_queue
        try:
            q = get_queue()
            for key in launched:
                q.enqueue("derive", key, asset_id)
        except Exception:                            # état « en attente » déjà validé : le rattrapage relancera
            log.warning("relance de dérivés : file indisponible, reprise par le rattrapage",
                        extra={"event": "workflow_enqueue_failed", "asset_id": asset_id})
    if launched:
        ctx.after_commit.append(enqueue)
    return {"launched": launched, "skipped": skipped,
            "message": ", ".join([REGEN_KINDS[k][0] for k in launched]) or "rien à relancer"}


# --- Catalogue ------------------------------------------------------------------------------------------------------

TRIGGERS: dict[str, tuple[Brick, object]] = {
    "asset.ready": (Brick("asset.ready", "trigger", "Média prêt",
                          "Quand un média déposé, enregistré ou indexé dans un dossier est prêt (indexation terminée).",
                          "media", "Déclencheurs",
                          (Param("folder_id", "folder", "Dossier surveillé", required=True),
                           Param("include_subfolders", "bool", "Inclure les sous-dossiers", default=True),
                           Param("media_kind", "choice", "Type de média", default="any", choices=MEDIA_KINDS))),
                    _validate_asset_ready),
    "search.match": (Brick("search.match", "trigger", "Recherche enregistrée",
                           "Quand un média prêt correspond à une recherche enregistrée (métadonnée renseignée, type, dossier…). "
                           "Un mot-clé est posé sur le média au lancement : il ne correspond plus et ne repart pas en boucle.",
                           "search", "Déclencheurs",
                           (Param("saved_search_id", "saved_search", "Recherche enregistrée", required=True,
                                  help="Bibliothèque : filtrez, puis « Enregistrer la recherche »."),
                            Param("tag", "text", "Mot-clé anti-boucle",
                                  help="Posé sur le média au lancement (vide : choisi automatiquement ; lettres sans "
                                       "accent, chiffres, _ . -). Le retirer du média le rend de nouveau candidat."))),
                     _validate_search_match),
    "schedule.interval": (Brick("schedule.interval", "trigger", "Planifié",
                                "À intervalle régulier (toutes les 10 minutes, toutes les heures, chaque jour…), sans média "
                                "ou sur chaque média prêt d'un dossier. Échéances calées sur l'horloge UTC (ex. toutes les heures : "
                                "à 10 h 00, 11 h 00… ; chaque jour : à minuit UTC) ; la première suit l'enregistrement du workflow.",
                                "clock", "Déclencheurs",
                                (Param("every", "number", "Toutes les", required=True, default=1, min=1, max=720),
                                 Param("unit", "choice", "Unité", default="hours", choices=SCHEDULE_UNITS),
                                 Param("target", "choice", "Exécuter", default="none", choices=SCHEDULE_TARGETS,
                                       help="Sans média : seules les briques qui n'agissent pas sur un média sont permises "
                                            "(Appel d'API, notification, script, journal…)."),
                                 Param("folder_id", "folder", "Dossier", when=("target", ("folder",))),
                                 Param("include_subfolders", "bool", "Inclure les sous-dossiers", default=True,
                                       when=("target", ("folder",))),
                                 Param("media_kind", "choice", "Type de média", default="any", choices=MEDIA_KINDS,
                                       when=("target", ("folder",)))),
                                needs_asset=False),
                          _validate_schedule),
    "manual": (Brick("manual", "trigger", "Lancement manuel",
                     "Uniquement à la demande, sur un média choisi (bouton « Lancer » de la page Workflows).", "play",
                     "Déclencheurs"),
               lambda db, principal, params: {}),
}

TEMPLATE_HELP = ("Variables : {asset.code}, {asset.title}, {asset.filename}, {asset.ext}, {asset.fields.<clé>}, {workflow.name}, "
                 "{date}, {time} ; sorties des briques nommées : {var.<nom>.<clé>}, brique Variable : {var.<nom>}, "
                 "après un échec : {error.message} ; adresse de rappel : {hook.<nom>}.")

ACTIONS: dict[str, tuple[Brick, object, object]] = {
    "metadata.set": (Brick("metadata.set", "action", "Écrire des métadonnées",
                           "Remplit les champs choisis du média (les autres champs ne changent pas).", "edit", "Métadonnées",
                           (Param("fields", "fields", "Valeurs", required=True,
                                  help="Champs de métadonnées descriptives (Paramètres) ; vide : champ non modifié."),)),
                     _validate_metadata, _run_metadata),
    "tags.remove": (Brick("tags.remove", "action", "Retirer des mots-clés",
                          "Retire des mots-clés du média (casse et accents indifférents) et peut décocher un champ Oui / non. "
                          "Avec les mots-clés anti-boucle, le "
                          "média peut de nouveau déclencher un workflow « Recherche enregistrée » s'il correspond encore à sa "
                          "recherche.", "tag", "Métadonnées",
                          (Param("tags", "text", "Mots-clés à retirer", help="Séparés par des virgules (ex. wf-pad, à revoir)."),
                           Param("uncheck_field", "field", "Décocher le champ Oui / non (facultatif)", field_types=("bool",),
                                 help="Par exemple PAD : le média repasse à « non »."),
                           Param("trigger_tags", "bool", "Retirer aussi les mots-clés anti-boucle des workflows « Recherche enregistrée »",
                                 default=False, help="Attention : si le média correspond toujours à la recherche, le workflow "
                                 "repart à son prochain passage (changez d'abord une métadonnée pour éviter une boucle)."))),
                    _validate_tags_remove, _run_tags_remove),
    "metadata.read": (Brick("metadata.read", "action", "Lire une métadonnée",
                            "Lit un champ du média et oriente le job : sortie « oui » si la condition est vraie, « non » sinon.",
                            "info", "Métadonnées",
                            (Param("field", "field", "Champ", required=True),
                             Param("condition", "choice", "Condition", default="not_empty", choices=CONDITIONS),
                             Param("value", "template", "Valeur", help="Pour « est égal à » et « contient » (majuscules "
                                   "et accents indifférents).")),
                            outputs=(("yes", "oui"), ("no", "non"))),
                      lambda db, principal, params: _validate_condition(db, params, timeout=False), _run_metadata_read),
    "metadata.wait": (Brick("metadata.wait", "action", "Attendre une métadonnée",
                            "Met le job en pause jusqu'à ce qu'un champ du média remplisse la condition (relu toutes les "
                            f"{RECHECK_SECONDS} s), par exemple « Statut est égal à Validé ».", "clock", "Métadonnées",
                            (Param("field", "field", "Champ", required=True),
                             Param("condition", "choice", "Condition", default="not_empty", choices=CONDITIONS),
                             Param("value", "template", "Valeur", help="Pour « est égal à » et « contient »."),
                             Param("timeout_hours", "number", "Délai maximal (heures)", default=0, min=0, max=MAX_HOLD_HOURS,
                                   help="0 : sans limite. Délai dépassé : sortie « délai dépassé ».")),
                            outputs=(("ok", "condition remplie"), ("timeout", "délai dépassé"))),
                      lambda db, principal, params: _validate_condition(db, params, timeout=True), _run_metadata_wait),
    "asset.rename": (Brick("asset.rename", "action", "Renommer (convention)",
                           "Donne au média le titre d'une convention de nommage (Paramètres → Conventions de nommage).",
                           "edit", "Métadonnées", (Param("convention", "naming", "Convention", required=True),)),
                     _validate_rename, _run_rename),
    "asset.move": (Brick("asset.move", "action", "Déplacer le média",
                         "Classe le média dans un autre dossier.", "move", "Médias",
                         (Param("folder_id", "folder", "Dossier cible", required=True),)),
                   _validate_move, _run_move),
    "send.to": (Brick("send.to", "action", "Send to",
                      "Envoie le fichier des briques d'avant, ou l'original, vers un stockage de playout ; le transcodage se "
                      "fait sur le worker. Avec le PAD : livraison au profil PAD, conformité vérifiée. Sans le PAD (contrôle "
                      "fait par une brique « Contrôle qualité ») : fichier tel quel ou format pivot, sans contrôle PAD.",
                      "send", "Médias",
                      (Param("storage_id", "storage", "Destination", required=True),
                       Param("source", "choice", "Fichier à envoyer", default="last", choices=SEND_SOURCES),
                       Param("pad", "bool", "Faire le PAD (transcodage et contrôle de conformité)", default=True,
                             help="Décoché : livre le fichier produit tel quel ; pour l'original, le format pivot s'il y en a un. "
                                  "Sans contrôle PAD, comme « Envoyer quand même »."),
                       Param("storage_subdir", "text", "Sous-dossier", help="Facultatif, sur le stockage de playout."),
                       Param("overwrite", "bool", "Remplacer un fichier du même nom", default=False),
                       Param("subtitles", "choice", "Sous-titres à côté", default="none", choices=SEND_SUBTITLES,
                             help="Ceux d'une brique « Transcription » ou « Sous-titres » placée avant, au même nom que le média "
                                  "livré. Aucun sous-titre produit : l'étape échoue et rien n'est envoyé."),
                       Param("sidecar", "choice", "Métadonnées à côté (sidecar)", default="none", choices=SIDECARS,
                             help="Fichier du même nom que le média : identité, technique et informations de production."),
                       Param("report", "choice", "Rapport du workflow à côté", default="none", choices=SEND_REPORTS,
                             when=("pad", (True,)),
                             help="Celui de la brique « Rapport » placée avant (même format), sinon produit à l'envoi : "
                                  "technique, sonie, contrôles, conformité, étapes.")),
                      produces=(("filename", "nom du fichier envoyé"), ("storage", "stockage"), ("send_id", "identifiant de l'envoi"))),
                _validate_send, _run_send),
    "derivatives.regenerate": (Brick("derivatives.regenerate", "action", "Relancer proxy / forme d'onde / vignette",
                                     "Relance la création des fichiers choisis (comme le clic droit « Relancer ») ; le "
                                     "transcodage se fait sur le worker. Déjà en cours : ignoré.", "retry", "Médias",
                                     (Param("proxy", "bool", "Proxy", default=True),
                                      Param("waveform", "bool", "Forme d'onde", default=False),
                                      Param("thumbnail", "bool", "Vignette", default=False))),
                               _validate_regenerate, _run_regenerate),
    "folder.move": (Brick("folder.move", "action", "Déplacer un dossier",
                          "Déplace un dossier (avec ses sous-dossiers et ses médias) dans un autre dossier ; les droits "
                          "hérités suivent le nouvel emplacement.", "folder", "Médias",
                          (Param("source", "choice", "Dossier à déplacer", default="media", choices=FOLDER_SOURCES),
                           Param("folder_id", "folder", "Dossier choisi", help="Si « Un dossier choisi »."),
                           Param("target_id", "folder", "Dans le dossier", required=True))),
                    _validate_folder_move, _run_folder_move),
    "asset.delete": (Brick("asset.delete", "action", "Supprimer",
                           "Supprime le média de Theia. « L'asset et ses fichiers » supprime aussi l'original de son "
                           "stockage SMB/NFS (stockage en écriture requis) ; « l'asset seulement » le laisse sur le "
                           "partage (un nouveau scan le réindexerait).", "trash", "Médias",
                           (Param("mode", "choice", "Supprimer", default="asset", choices=DELETE_MODES),)),
                     _validate_delete, _run_delete),
    "var.set": (Brick("var.set", "action", "Variable",
                      "Crée ou remplace une variable {var.<nom>} pour les briques suivantes (nommage, textes, décisions) : "
                      "valeur fixe ou composée d'autres variables. Avec des sorties personnalisées, elle sert aussi de "
                      "décision.", "edit", "Contrôle",
                      (Param("name", "text", "Nom de la variable", required=True, help="Minuscules, chiffres et _ : "
                             "ex. client donne {var.client}."),
                       Param("value", "template", "Valeur", help=TEMPLATE_HELP),
                       Param("type", "choice", "Type", default="text", choices=VAR_TYPES)),
                      needs_asset=False),
                _validate_var_set, _run_var_set),
    "wait": (Brick("wait", "action", "Attendre", "Met le job en pause un certain temps avant la brique suivante.", "clock",
                   "Contrôle",
                   (Param("seconds", "number", "Délai (secondes)", required=True, default=60, min=1, max=MAX_WAIT_SECONDS),),
                   needs_asset=False),
             _validate_wait, _run_wait),
    "user.approve": (Brick("user.approve", "action", "Validation par une personne",
                           "Met le job en pause jusqu'à ce qu'une personne ayant le droit « Workflows : valider » "
                           "valide ou refuse (page Workflows, « À valider »).", "check", "Contrôle",
                           (Param("message", "template", "Question", help=TEMPLATE_HELP),
                            Param("timeout_hours", "number", "Délai maximal (heures)", default=0, min=0, max=MAX_HOLD_HOURS,
                                  help="0 : sans limite.")),
                           needs_asset=False,
                           outputs=(("approved", "validé"), ("rejected", "refusé"), ("timeout", "délai dépassé"))),
                     _validate_approve, _run_approve),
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
    """Briques dans l'ordre de la palette (PALETTE) ; une brique non rangée se place à la fin de la dernière section."""
    found = [b for b, _ in TRIGGERS.values()] + [b for b, _, _ in ACTIONS.values()]
    rank = {section: i for i, section in enumerate(CATEGORIES)}
    last = (CATEGORIES[-1], len(_PLACE))
    return [b.public() for b in sorted(found, key=lambda b: (rank[_PLACE.get(b.key, last)[0]], _PLACE.get(b.key, last)[1]))]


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
    from mam.encode_profiles import UNKNOWN, VALUES, expand, is_own, known
    profiles = known(db)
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
            raw = node.get("params") or {}
            if is_own(raw.get("output")) and raw["output"] not in profiles:
                raise BrickInvalid({"output": UNKNOWN})
            params = validator(db, principal, expand({k: v for k, v in raw.items() if k != VALUES}, profiles))
            if is_own(params.get("profile")) and params["profile"] not in profiles:      # importé d'ailleurs : réglages gardés
                params["profile"] = "custom"
        except BrickInvalid as exc:
            errors.update({f"nodes.{i}.{k}": v for k, v in exc.errors.items()})
            params = node.get("params") or {}
        from mam.workflows.flow import clean_node_options
        options = clean_node_options(node, brick_of(key), errors, f"nodes.{i}")
        nodes.append({"id": nid, "brick": key, "params": params, "x": _num(node.get("x")), "y": _num(node.get("y")), **options})
    _check_variables(nodes, errors, [str(n.get("id")) for n in raw_nodes[:MAX_NODES] if isinstance(n, dict)])
    _check_constants(db, nodes, errors, [str(n.get("id")) for n in raw_nodes[:MAX_NODES] if isinstance(n, dict)])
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
        from mam.workflows.flow import node_outputs
        if port not in {k for k, _ in node_outputs(brick_of(src["brick"]), src)}:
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
    elif len(triggers) == 1 and triggers[0]["brick"] == "schedule.interval" \
            and (triggers[0].get("params") or {}).get("target", "none") == "none":
        needing = [brick_of(n["brick"]).label for n in nodes if n["brick"] in ACTIONS and brick_of(n["brick"]).needs_asset]
        if needing:
            names = ", ".join(sorted(set(needing)))
            errors["graph"] = (f"déclencheur « Planifié » sans média : ces briques agissent sur un média ({names}) ; "
                               f"choisissez « Chaque média prêt d'un dossier »")
    return clean, errors


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def _check_variables(nodes: list[dict], errors: dict, raw_ids: list[str]) -> None:
    """Noms de briques uniques ; chaque {var.<nom>…} désigne une brique nommée ou une brique « Variable »."""
    names: dict[str, str] = {}
    for n in nodes:
        alias = n.get("alias")
        if alias:
            if alias in names:
                errors[f"nodes.{raw_ids.index(n['id'])}.alias"] = f"nom « {alias} » déjà pris par une autre brique"
            names[alias] = n["id"]
    defined = set(names) | {n["params"].get("name") for n in nodes
                            if n["brick"] in ("var.set", "var.regex") and n["params"].get("name")}
    called = any(n["brick"] == "workflow.call" for n in nodes)     # variables reçues de l'appelant : inconnues ici
    # Variables d'entrée des déclencheurs : corps reçu par le Webhook, fichier pris par le Watch folder.
    defined |= {v for n in nodes for k, v in (("webhook.receive", "webhook"), ("folder.watch", "watch")) if n["brick"] == k}
    hooks = {n.get("alias") for n in nodes if n["brick"] == "event.wait" and n["params"].get("mode") == "webhook" and n.get("alias")}
    for n in nodes:
        texts = [name for text in _strings([n["params"], n.get("routes") or []]) for name in PLACEHOLDER_RE.findall(text)]
        bad_hooks = sorted({x.split(".")[1] for x in texts if x.startswith("hook.")} - hooks)
        if bad_hooks:
            errors.setdefault(f"nodes.{raw_ids.index(n['id'])}.brick",
                              "adresse de rappel inconnue : " + ", ".join("{hook." + m + "}" for m in bad_hooks)
                              + " (nommez une brique « Attendre un événement » en mode appel externe)")
        used = {name.split(".")[1] for name in texts if name.startswith("var.")}
        missing = [] if called else sorted(used - defined)
        if missing:
            errors.setdefault(f"nodes.{raw_ids.index(n['id'])}.brick",
                              "variable inconnue : " + ", ".join("{var." + m + "}" for m in missing)
                              + " (nommez la brique qui la produit, ou créez-la avec la brique « Variable »)")


def _check_constants(db: Session, nodes: list[dict], errors: dict, raw_ids: list[str]) -> None:
    """Chaque {const.<nom>} désigne une variable de Paramètres → Variables."""
    from mam.workflows.constants import constant_values, used_constants
    known = None
    for n in nodes:
        used = used_constants(_strings([n["params"], n.get("routes") or []]))
        if not used:
            continue
        known = constant_values(db) if known is None else known
        if missing := sorted(used - set(known)):
            errors.setdefault(f"nodes.{raw_ids.index(n['id'])}.brick", "variable globale inconnue : " + ", ".join("{const." + m + "}" for m in missing)
                              + " (Paramètres → Variables)")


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


# Briques « Traitements » (mam.workflows.media_bricks) et « Intégrations » (mam.workflows.integrations) : chaque
# module ajoute ses briques à ACTIONS (import simple : fonctionne quel que soit le module chargé en premier).
import mam.workflows.integrations  # noqa: E402,F401
import mam.workflows.media_bricks  # noqa: E402,F401
import mam.workflows.advanced_bricks  # noqa: E402,F401
import mam.workflows.delivery_bricks  # noqa: E402,F401
import mam.workflows.notify  # noqa: E402,F401
import mam.workflows.events  # noqa: E402,F401
import mam.workflows.composition  # noqa: E402,F401
import mam.workflows.triggers  # noqa: E402,F401
import mam.workflows.remote_bricks  # noqa: E402,F401
import mam.workflows.compare_bricks  # noqa: E402,F401
import mam.workflows.master_bricks  # noqa: E402,F401
import mam.workflows.tams  # noqa: E402,F401
import mam.workflows.ocr  # noqa: E402,F401
