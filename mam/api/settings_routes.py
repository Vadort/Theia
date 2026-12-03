"""Paramètres de l'application. Format pivot : profil (MXF XDCAM HD422 par défaut) et génération automatique.

Lecture : toute personne connectée (l'interface affiche le format attendu). Modification : administrateurs
connectés par session ; auditée. Changer de profil ne retraite pas les médias existants (charge et espace
disque) : leur pivot reste dans l'ancien format jusqu'à une régénération demandée depuis la fiche."""
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from mam.api.deps import audit_event, get_db, require_capability, require_scope
from mam.api.ingest_routes import field_error
from mam.auth import Principal
from mam.models import AppSetting
from mam.pivot import NONE, PROFILES, SETTINGS_KEY, get_pivot_settings

router = APIRouter(prefix="/settings", tags=["settings"])


class ProfileOut(BaseModel):
    id: str
    label: str
    description: str
    container: str
    extension: str
    mb_per_minute: int = Field(description="taille approximative par minute de vidéo (Mo)")


class PivotOut(BaseModel):
    profile: str = Field(description="identifiant du profil, ou « none » (pas de format pivot)")
    auto: bool = Field(description="générer automatiquement le pivot des nouvelles vidéos")
    default_profile: str
    profiles: list[ProfileOut]


class PivotIn(BaseModel):
    profile: str = Field(max_length=32)
    auto: bool = True


def _out(db: Session) -> PivotOut:
    current = get_pivot_settings(db)
    return PivotOut(profile=current["profile"], auto=current["auto"], default_profile="mxf_xdcam_hd422",
                    profiles=[ProfileOut(id=p.id, label=p.label, description=p.description, container=p.container,
                                         extension=p.extension, mb_per_minute=round(p.bytes_per_second() * 60 / 1e6))
                              for p in PROFILES.values()])


@router.get("/pivot", response_model=PivotOut)
def get_pivot(db: Annotated[Session, Depends(get_db)],
              principal: Annotated[Principal, Depends(require_scope("read"))]) -> PivotOut:
    """Format pivot de Theia : profil choisi (MXF XDCAM HD422 par défaut), génération automatique, profils
    disponibles."""
    return _out(db)


@router.put("/pivot", response_model=PivotOut)
def put_pivot(body: PivotIn, db: Annotated[Session, Depends(get_db)],
              principal: Annotated[Principal, Depends(require_capability("settings.manage"))]) -> PivotOut:
    """Change le format pivot et la génération automatique (les médias existants ne sont pas retraités)."""
    if body.profile != NONE and body.profile not in PROFILES:
        raise field_error(["profile"], f"profil inconnu ; valeurs : {', '.join([*PROFILES, NONE])}")
    before = get_pivot_settings(db)
    row = db.get(AppSetting, SETTINGS_KEY)
    value = {"profile": body.profile, "auto": body.auto}
    if row is None:
        db.add(AppSetting(key=SETTINGS_KEY, value=value, updated_by=principal.user.id))
    else:
        row.value, row.updated_by = value, principal.user.id
    db.commit()
    if before != value:
        audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=SETTINGS_KEY,
                    before=before, after=value)
    return _out(db)
