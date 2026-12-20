"""Briques des workflows : déclencheurs (quand un workflow démarre) et actions (ce qu'il fait), avec leurs paramètres.

Un workflow = une brique déclencheur + une chaîne de briques d'action exécutées dans l'ordre (mam.workflows.engine).
Chaque brique décrit ses paramètres (catalogue lu par l'interface pour construire ses formulaires) et les valide à
l'enregistrement, avec les droits de la personne qui enregistre. Les actions revérifient les droits du propriétaire
du workflow à chaque exécution : un droit retiré entre-temps fait échouer l'étape, avec la raison.

Les actions n'écrivent qu'en base, dans la session de l'étape : l'action et « étape terminée » sont validées dans la
même transaction. Les traitements lourds (Send to : transcodage) sont seulement mis en file pour les services
existants (worker FFmpeg), jamais exécutés par le moteur.
"""
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from mam.auth import Principal
from mam.models import Asset, Folder
from mam.permissions import Right, effective_rights

MAX_STEPS = 20
MAX_WAIT_SECONDS = 86400
MEDIA_KINDS = {"any": "Tous les médias", "video": "Vidéos", "audio": "Sons", "image": "Images"}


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
    """L'étape reprendra plus tard (brique « Attendre ») ; ce n'est pas un échec."""

    def __init__(self, until: datetime, output: dict):
        super().__init__("étape reportée")
        self.until, self.output = until, output


@dataclass(frozen=True)
class Param:
    key: str
    type: str            # folder | bool | choice | fields | storage | text | number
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


@dataclass(frozen=True)
class Brick:
    key: str
    kind: str            # trigger | action
    label: str
    description: str
    icon: str
    params: tuple[Param, ...] = ()
    needs_asset: bool = True

    def public(self) -> dict:
        return {"key": self.key, "kind": self.kind, "label": self.label, "description": self.description,
                "icon": self.icon, "needs_asset": self.needs_asset,
                "params": [{k: v for k, v in p.__dict__.items() if v is not None} for p in self.params]}


# --- Outils communs -------------------------------------------------------------------------------------------------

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


_RIGHT_NAMES = {Right.READ: "lecture", Right.UPLOAD: "dépôt", Right.EDIT: "modification", Right.DELETE: "suppression",
                Right.ADMIN: "gestion du dossier"}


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
    payload.update(ctx.params.get("fields") or {})          # seuls les champs de la brique sont remplacés
    values, errors = validate_values(defs, payload, current)
    mine = ctx.params.get("fields") or {}
    # Un champ obligatoire vide ailleurs sur la fiche n'empêche pas la brique d'écrire les siens.
    errors = {k: v for k, v in errors.items() if k in mine or v != "champ obligatoire"}
    if errors:
        raise BrickError("métadonnées refusées : " + "; ".join(f"{k} : {v}" for k, v in errors.items()))
    changed = sorted(k for k in (ctx.params.get("fields") or {}) if current.get(k) != values.get(k))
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


# --- Catalogue ------------------------------------------------------------------------------------------------------

FOLDER_PARAM = Param("folder_id", "folder", "Dossier", required=True)

TRIGGERS: dict[str, tuple[Brick, object]] = {
    "asset.ready": (Brick("asset.ready", "trigger", "Média prêt",
                          "Quand un média déposé, enregistré ou indexé dans un dossier est prêt (indexation terminée).",
                          "media", (Param("folder_id", "folder", "Dossier surveillé", required=True),
                                    Param("include_subfolders", "bool", "Inclure les sous-dossiers", default=True),
                                    Param("media_kind", "choice", "Type de média", default="any", choices=MEDIA_KINDS))),
                    _validate_asset_ready),
    "manual": (Brick("manual", "trigger", "Lancement manuel",
                     "Uniquement à la demande, sur un média choisi (bouton « Lancer » de la page Workflows).", "play"),
               lambda db, principal, params: {}),
}

ACTIONS: dict[str, tuple[Brick, object, object]] = {
    "metadata.set": (Brick("metadata.set", "action", "Écrire des métadonnées",
                           "Remplit les champs choisis du média (les autres champs ne changent pas).", "edit",
                           (Param("fields", "fields", "Valeurs", required=True,
                                  help="Champs de métadonnées descriptives (Paramètres) ; vide : champ non modifié."),)),
                     _validate_metadata, _run_metadata),
    "asset.move": (Brick("asset.move", "action", "Déplacer",
                         "Classe le média dans un autre dossier.", "folder", (Param("folder_id", "folder", "Dossier cible", required=True),)),
                   _validate_move, _run_move),
    "send.to": (Brick("send.to", "action", "Send to",
                      "Envoie le média vers un stockage de playout (format pivot, conformité vérifiée), comme le bouton "
                      "Send to de la fiche ; le transcodage se fait sur le worker.", "send",
                      (Param("storage_id", "storage", "Destination", required=True),
                       Param("storage_subdir", "text", "Sous-dossier", help="Facultatif, sur le stockage de playout."),
                       Param("overwrite", "bool", "Remplacer un fichier du même nom", default=False))),
                _validate_send, _run_send),
    "wait": (Brick("wait", "action", "Attendre", "Attend un délai avant l'étape suivante.", "clock",
                   (Param("seconds", "number", "Délai (secondes)", required=True, default=60, min=1, max=MAX_WAIT_SECONDS),),
                   needs_asset=False),
             _validate_wait, _run_wait),
}


def catalog() -> list[dict]:
    return [b.public() for b, _ in TRIGGERS.values()] + [b.public() for b, _, _ in ACTIONS.values()]


def validate_workflow(db: Session, principal: Principal, trigger: dict, steps: list) -> tuple[dict, list[dict], dict]:
    """Déclencheur et étapes nettoyés, et erreurs par emplacement (« trigger.folder_id », « steps.1.fields »)."""
    errors: dict[str, str] = {}
    clean_trigger: dict = {}
    key = (trigger or {}).get("brick")
    if key not in TRIGGERS:
        errors["trigger.brick"] = "déclencheur inconnu"
    else:
        try:
            clean_trigger = {"brick": key, "params": TRIGGERS[key][1](db, principal, (trigger or {}).get("params") or {})}
        except BrickInvalid as exc:
            errors.update({f"trigger.{k}": v for k, v in exc.errors.items()})
    if not steps:
        errors["steps"] = "ajoutez au moins une brique d'action"
    elif len(steps) > MAX_STEPS:
        errors["steps"] = f"{MAX_STEPS} briques au plus"
    clean_steps = []
    for i, step in enumerate(steps or []):
        brick = (step or {}).get("brick")
        if brick not in ACTIONS:
            errors[f"steps.{i}.brick"] = "brique inconnue"
            continue
        try:
            clean_steps.append({"brick": brick, "params": ACTIONS[brick][1](db, principal, (step or {}).get("params") or {})})
        except BrickInvalid as exc:
            errors.update({f"steps.{i}.{k}": v for k, v in exc.errors.items()})
    return clean_trigger, clean_steps, errors


def run_action(brick: str, ctx: StepContext) -> dict:
    if brick not in ACTIONS:
        raise BrickError(f"brique inconnue : {brick}")
    return ACTIONS[brick][2](ctx) or {}
