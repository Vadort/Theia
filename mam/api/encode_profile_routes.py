"""Paramètres → Profils d'encodage : profils personnels des briques qui encodent. Lecture : gestionnaires des paramètres ou
des workflows ; écriture : droit « Paramètres → Gérer ». Réglages contrôlés comme ceux de la brique « Transcoder »."""
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from mam import encode_profiles as ep
from mam.api.deps import audit_event, get_db, require_capability
from mam.api.settings_routes import _constants_reader
from mam.auth import Principal
from mam.models import AppSetting

router = APIRouter(prefix="/settings/encode-profiles", tags=["settings"])


class EncodeProfileIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    values: dict = Field(description="réglages de la brique « Transcoder » (conteneur, codecs, débit, taille, son…)")


class EncodeProfileOut(EncodeProfileIn):
    id: str
    output: bool = Field(description="proposé aussi comme « Format de sortie » des autres briques (image réencodée)")
    used_by: list[str] = Field(default_factory=list, description="workflows qui l'emploient")


class EncodeProfilesOut(BaseModel):
    items: list[EncodeProfileOut]
    params: list[dict] = Field(description="réglages d'un profil : même description que dans le catalogue des briques")
    builtin: list[dict] = Field(description="profils fournis, à prendre comme point de départ : {id, label, values}")


def _out(item: dict, usage: dict) -> EncodeProfileOut:
    return EncodeProfileOut(**item, output=ep.usable_as_output(item["values"]), used_by=usage.get(item["id"], []))


def _clean(body: EncodeProfileIn) -> dict:
    from mam.workflows import media
    try:
        o = media.clean_transcode({k: v for k, v in body.values.items() if k not in ep.NOT_SAVED})
    except media.OptionError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, [{"loc": ["body", "values", k], "type": "value_error", "msg": v}
                                                                   for k, v in exc.errors.items()]) from None
    name = " ".join(body.name.split())
    if not name:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "nom du profil obligatoire")
    return {"name": name, "values": {k: v for k, v in o.items() if k not in ep.NOT_SAVED and v is not None}}


def _save(db: Session, principal: Principal, action: str, profile_id: str, change) -> EncodeProfileOut | None:
    row = db.scalar(select(AppSetting).where(AppSetting.key == ep.SETTING_KEY).with_for_update().execution_options(populate_existing=True))
    items = change([dict(x) for x in ((row.value if row else None) or {}).get("items") or []])
    names = [x["name"].casefold() for x in items]
    if len(set(names)) != len(names):
        raise HTTPException(status.HTTP_409_CONFLICT, "un profil porte déjà ce nom")
    if row is None:
        db.add(AppSetting(key=ep.SETTING_KEY, value={"items": items}, updated_by=principal.user.id))
    else:
        row.value, row.updated_by = {"items": items}, principal.user.id
    db.commit()
    item = next((x for x in items if x["id"] == profile_id), None)
    audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=ep.SETTING_KEY,
                change=action, profile=profile_id, label=item["name"] if item else None)
    return _out(item, ep.usage(db)) if item else None


def _find(items: list[dict], profile_id: str) -> dict:
    item = next((x for x in items if x["id"] == profile_id), None)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "profil introuvable")
    return item


@router.get("", response_model=EncodeProfilesOut)
def list_profiles(db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(_constants_reader)]) -> EncodeProfilesOut:
    """Profils d'encodage personnels, avec les workflows qui les emploient, et la description de leurs réglages."""
    from dataclasses import asdict
    from mam.workflows.media import PROFILES
    from mam.workflows.media_bricks import TRANSCODE_PARAMS
    usage = ep.usage(db)
    return EncodeProfilesOut(items=[_out(x, usage) for x in ep.get_profiles(db)],
                       params=[{k: v for k, v in asdict(p).items() if v is not None} for p in TRANSCODE_PARAMS if p.key not in ep.NOT_SAVED],
                       builtin=[{"id": k, "label": v[0], "values": v[1]} for k, v in PROFILES.items() if k != "custom"])


@router.post("", response_model=EncodeProfileOut, status_code=status.HTTP_201_CREATED)
def add_profile(body: EncodeProfileIn, db: Annotated[Session, Depends(get_db)],
                principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> EncodeProfileOut:
    """Crée un profil : proposé aussitôt dans les briques qui encodent."""
    item = {"id": f"{ep.PREFIX}{uuid.uuid4().hex[:10]}", **_clean(body)}

    def change(items):
        if len(items) >= ep.MAX_PROFILES:
            raise HTTPException(status.HTTP_409_CONFLICT, f"{ep.MAX_PROFILES} profils au plus")
        return [*items, item]
    return _save(db, principal, "added", item["id"], change)


@router.put("/{profile_id}", response_model=EncodeProfileOut)
def update_profile(profile_id: str, body: EncodeProfileIn, db: Annotated[Session, Depends(get_db)],
                   principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> EncodeProfileOut:
    """Modifie un profil : les jobs lancés ensuite prennent les nouveaux réglages, ceux en cours gardent les anciens."""
    new = _clean(body)

    def change(items):
        _find(items, profile_id).update(new)
        used = ep.usage(db).get(profile_id)
        if used and not ep.usable_as_output(new["values"]) and _as_output(db, profile_id):
            raise HTTPException(status.HTTP_409_CONFLICT, "ce profil sert de format de sortie à un workflow : "
                                "l'image doit être encodée, et le son ne peut pas être copié")
        return items
    return _save(db, principal, "updated", profile_id, change)


def _as_output(db: Session, profile_id: str) -> bool:
    from mam.models import Workflow
    return any((n.get("params") or {}).get("output") == profile_id for g in db.scalars(select(Workflow.graph)) for n in (g or {}).get("nodes") or [])


@router.delete("/{profile_id}", status_code=status.HTTP_204_NO_CONTENT, responses={409: {"description": "profil employé par un workflow"}})
def delete_profile(profile_id: str, db: Annotated[Session, Depends(get_db)],
                   principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> Response:
    """Supprime un profil ; refusé (409, workflows nommés) tant qu'un workflow l'emploie."""
    def change(items):
        _find(items, profile_id)
        if used := ep.usage(db).get(profile_id):
            raise HTTPException(status.HTTP_409_CONFLICT, "profil employé par : " + ", ".join(used[:5]))
        return [x for x in items if x["id"] != profile_id]
    _save(db, principal, "deleted", profile_id, change)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
