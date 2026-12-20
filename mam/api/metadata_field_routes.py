"""Métadonnées descriptives : schéma des champs (Paramètres, administrateurs) et valeurs d'un asset.

- `GET /metadata-fields` : champs (toute personne connectée ; champs archivés : administrateurs) ;
- `POST|PATCH|DELETE /metadata-fields[/{id}]` : administrateurs (session) ;
- `PUT /assets/{id}/fields` : valeurs de l'asset, droit `edit` sur son dossier (lecture : GET /assets/{id}).
Règles : voir mam.metadata_fields."""
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam.api.asset_routes import _asset_for
from mam.api.deps import audit_event, get_db, has_capability, require_capability, require_scope
from mam.api.ingest_routes import field_error
from mam.auth import Principal
from mam.metadata_fields import (BUILTIN_KEYS, KEY_RE, MAX_FIELDS, MAX_HELP, TYPES, FieldDef, clean_choices, clean_label,
                                 validate_values)
from mam.models import Asset, MetadataField, SearchOutbox
from mam.permissions import Right
from mam.schemas import AssetDetailOut

router = APIRouter(tags=["metadata"])
FieldType = Literal["text", "textarea", "number", "date", "choice", "tags", "bool"]


class FieldOut(BaseModel):
    id: uuid.UUID
    key: str
    label: str
    type: str
    choices: list[str] = []
    required: bool
    builtin: bool
    active: bool
    position: int
    help: str | None = None
    used_by: int | None = Field(None, description="assets ayant une valeur (administrateurs)")


class FieldIn(BaseModel):
    key: str = Field(max_length=40, description="identifiant stable : minuscules, chiffres et _ (ex. numero_sujet)")
    label: str = Field(max_length=200)
    type: FieldType
    choices: list[str] | None = Field(None, max_length=200)
    required: bool = False
    help: str | None = Field(None, max_length=MAX_HELP)


class FieldPatch(BaseModel):
    label: str | None = Field(None, max_length=200)
    type: FieldType | None = None
    choices: list[str] | None = Field(None, max_length=200)
    required: bool | None = None
    help: str | None = Field(None, max_length=MAX_HELP)
    active: bool | None = Field(None, description="false : champ archivé (masqué, valeurs conservées)")
    position: int | None = Field(None, ge=0, le=1000, description="rang d'affichage (0 = premier) ; les autres suivent")


class FieldsIn(BaseModel):
    fields: dict = Field(description="{clé: valeur} des champs actifs ; champ absent ou vide : valeur retirée")


def definitions(db: Session) -> list[FieldDef]:
    return [FieldDef(f.key, f.label, f.type, tuple(f.choices or ()), f.required, f.active)
            for f in db.scalars(select(MetadataField).order_by(MetadataField.position, MetadataField.label))]


def _used_by(db: Session, key: str, value: str | None = None) -> int:
    column = Asset.fields[key].as_string()
    cond = column.is_not(None) if value is None else column == value
    return db.scalar(select(func.count()).select_from(Asset).where(Asset.fields.is_not(None), cond)) or 0


def _out(db: Session, f: MetadataField, admin: bool) -> FieldOut:
    return FieldOut(id=f.id, key=f.key, label=f.label, type=f.type, choices=list(f.choices or []), required=f.required,
                    builtin=f.builtin, active=f.active, position=f.position, help=f.help,
                    used_by=_used_by(db, f.key) if admin else None)


def _get(db: Session, field_id: uuid.UUID) -> MetadataField:
    f = db.get(MetadataField, field_id)
    if f is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "champ introuvable")
    return f


def _label(value: str) -> str:
    try:
        return clean_label(value)
    except ValueError as exc:
        raise field_error(["label"], str(exc)) from None


def _choices(kind: str, choices: list[str] | None) -> list[str] | None:
    if kind != "choice":
        if choices:
            raise field_error(["choices"], "des choix ne s'utilisent qu'avec le type « liste de choix »")
        return None
    try:
        out = clean_choices(choices)
    except ValueError as exc:
        raise field_error(["choices"], str(exc)) from None
    if not out:
        raise field_error(["choices"], "au moins un choix")
    return out


def _help(value: str | None) -> str | None:
    value = " ".join((value or "").split())
    return value or None


@router.get("/metadata-fields", response_model=list[FieldOut])
def list_fields(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(require_scope("read"))],
                include_archived: Annotated[bool, Query(description="champs archivés (administrateurs)")] = False) -> list[FieldOut]:
    """Champs de métadonnées actifs (champs TV standards et champs ajoutés), dans l'ordre d'affichage."""
    admin = has_capability(db, principal, "settings.manage")   # champs désactivés : visibles des gestionnaires
    rows = db.scalars(select(MetadataField).order_by(MetadataField.position, MetadataField.label))
    return [_out(db, f, admin) for f in rows if f.active or (include_archived and admin)]


@router.post("/metadata-fields", response_model=FieldOut, status_code=status.HTTP_201_CREATED)
def create_field(body: FieldIn, db: Annotated[Session, Depends(get_db)],
                 principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> FieldOut:
    """Ajoute un champ de métadonnées (clé stable, libellé, type, choix, obligatoire, aide)."""
    key = body.key.strip()
    if not KEY_RE.fullmatch(key):
        raise field_error(["key"], "2 à 40 caractères : minuscules sans accent, chiffres et _, en commençant par une lettre")
    if key in BUILTIN_KEYS or db.scalar(select(MetadataField.id).where(MetadataField.key == key)):
        raise field_error(["key"], "cette clé est déjà utilisée", 409)
    if db.scalar(select(func.count()).select_from(MetadataField)) >= MAX_FIELDS:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{MAX_FIELDS} champs au plus")
    position = (db.scalar(select(func.max(MetadataField.position))) or 0) + 1
    f = MetadataField(key=key, label=_label(body.label), type=body.type, choices=_choices(body.type, body.choices),
                      required=body.required, help=_help(body.help), position=position)
    db.add(f)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise field_error(["key"], "cette clé est déjà utilisée", 409) from None
    audit_event(db, "metadata_field_created", user_id=str(principal.user.id), target_type="metadata_field",
                target_id=str(f.id), key=f.key, type=f.type)
    return _out(db, f, True)


@router.patch("/metadata-fields/{field_id}", response_model=FieldOut)
def update_field(field_id: uuid.UUID, body: FieldPatch, db: Annotated[Session, Depends(get_db)],
                 principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> FieldOut:
    """Modifie un champ : libellé, aide, obligatoire, choix, ordre, archivage. Type non modifiable une fois
    renseigné, choix utilisé non retirable (409)."""
    f = _get(db, field_id)
    changed = []
    if body.type is not None and body.type != f.type:
        if f.builtin:
            raise field_error(["type"], "type d'un champ standard non modifiable", 409)
        n = _used_by(db, f.key)
        if n:
            raise field_error(["type"], f"{n} asset(s) ont une valeur : type non modifiable (créez un autre champ)", 409)
        f.type = body.type
        f.choices = None if body.type != "choice" else f.choices
        changed.append("type")
    if body.label is not None and _label(body.label) != f.label:
        f.label = _label(body.label)
        changed.append("label")
    if body.choices is not None or ("type" in changed and f.type == "choice"):
        new = _choices(f.type, body.choices if body.choices is not None else f.choices)
        removed = [c for c in (f.choices or []) if c not in (new or [])]
        in_use = {c: _used_by(db, f.key, c) for c in removed}
        if any(in_use.values()):
            used = ", ".join(f"« {c} » ({n})" for c, n in in_use.items() if n)
            raise field_error(["choices"], f"choix encore utilisés : {used}", 409)
        if new != f.choices:
            f.choices = new
            changed.append("choices")
    if body.required is not None and body.required != f.required:
        f.required = body.required
        changed.append("required")
    if body.help is not None and _help(body.help) != f.help:
        f.help = _help(body.help)
        changed.append("help")
    if body.active is not None and body.active != f.active:
        f.active = body.active
        changed.append("active" if body.active else "archived")
    if body.position is not None and body.position != f.position:
        # Insertion à ce rang puis renumérotation 0..n-1 : ordre toujours sans ex æquo.
        others = [x for x in db.scalars(select(MetadataField).order_by(MetadataField.position, MetadataField.label)) if x.id != f.id]
        others.insert(min(body.position, len(others)), f)
        for i, x in enumerate(others):
            x.position = i
        changed.append("position")
    if set(changed) & {"active", "archived"}:
        # Valeurs de ce champ ajoutées à l'index ou retirées : resynchroniser les assets concernés.
        ids = db.scalars(select(Asset.id).where(Asset.fields.is_not(None), Asset.fields[f.key].as_string().is_not(None)))
        db.add_all(SearchOutbox(asset_id=i) for i in ids)
    if changed:
        db.commit()
        audit_event(db, "metadata_field_updated", user_id=str(principal.user.id), target_type="metadata_field",
                    target_id=str(f.id), key=f.key, changed=changed)
    return _out(db, f, True)


@router.delete("/metadata-fields/{field_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_field(field_id: uuid.UUID, db: Annotated[Session, Depends(get_db)],
                 principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> Response:
    """Supprime un champ ajouté jamais renseigné. Champ standard ou déjà renseigné : 409 (l'archiver)."""
    f = _get(db, field_id)
    if f.builtin:
        raise HTTPException(status.HTTP_409_CONFLICT, "champ standard : archivez-le plutôt que de le supprimer")
    n = _used_by(db, f.key)
    if n:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{n} asset(s) ont une valeur pour ce champ : archivez-le "
                                                      "(valeurs conservées) plutôt que de le supprimer")
    key = f.key
    db.delete(f)
    db.flush()
    for i, x in enumerate(db.scalars(select(MetadataField).order_by(MetadataField.position, MetadataField.label))):
        x.position = i                                   # ordre sans trou : déplacements ↑ ↓ cohérents
    db.commit()
    audit_event(db, "metadata_field_deleted", user_id=str(principal.user.id), target_type="metadata_field",
                target_id=str(field_id), key=key)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/assets/{asset_id}/fields", response_model=AssetDetailOut)
def set_asset_fields(asset_id: uuid.UUID, body: FieldsIn, db: Annotated[Session, Depends(get_db)],
                     principal: Annotated[Principal, Depends(require_scope("edit"))]) -> Asset:
    """Remplace les valeurs des champs actifs (dernier enregistrement gagnant). Asset non lisible : 404 ; lecture
    seule : 403 audité. Champs obligatoires vérifiés ici ; erreurs par champ (422, loc = ["body", "fields", clé])."""
    asset = _asset_for(db, principal, asset_id, Right.EDIT)
    values, errors = validate_values(definitions(db), body.fields, asset.fields)
    if errors:
        raise HTTPException(422, [{"loc": ["body", "fields", k], "msg": m, "type": "value_error"} for k, m in errors.items()])
    if (asset.fields or {}) == values:
        return asset
    asset.fields = values or None
    db.commit()
    db.refresh(asset)
    # Valeurs jamais journalisées : seulement les clés renseignées.
    audit_event(db, "asset_fields_updated", user_id=str(principal.user.id), target_type="asset", target_id=str(asset.id),
                keys=sorted(values), token_id=str(principal.token.id) if principal.token else None)
    return asset
