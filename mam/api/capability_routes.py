"""Droits sur les outils et les actions (mam.capabilities) : catalogue, attribution aux comptes et aux groupes.

Garde-fous contre l'élévation de privilège, pour une personne qui n'est pas administrateur global :
- elle n'attribue ni ne retire que des droits qu'elle a elle-même ;
- elle ne modifie ni administrateur ni compte ayant des droits qu'elle n'a pas (mot de passe, activation, droits,
  suppression), ni ses propres droits ;
- elle n'ajoute un membre qu'à un groupe dont les droits sont inclus dans les siens, et ne s'ajoute à aucun groupe
  (un groupe peut aussi donner des accès aux dossiers).
Seul un administrateur global attribue le rôle d'administrateur.
"""
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from mam.api.deps import audit_event, get_db, get_principal, require_capability, require_user_admin
from mam.auth import Principal
from mam.capabilities import CATALOG, KEYS
from mam.models import Group, GroupCapability, User, UserCapability
from mam.permissions import effective_capabilities, explain_capabilities

router = APIRouter(tags=["utilisateurs"])


class CapabilityOut(BaseModel):
    key: str = Field(description="ex. ingest.manage")
    label: str
    description: str
    category: str = Field(description="outil ou « Actions sur les médias »")
    kind: str = Field(description="tool (outil) | action (action sur les médias, droit du dossier aussi requis)")


class CapabilitiesIn(BaseModel):
    capabilities: list[str] = Field(max_length=len(CATALOG), description="liste complète des droits attribués")


class CapabilitySourceOut(BaseModel):
    type: str = Field(description="admin | direct | group")
    id: str | None = None
    name: str | None = None


class EffectiveCapabilityOut(BaseModel):
    key: str
    sources: list[CapabilitySourceOut]


class CapabilitiesOut(BaseModel):
    direct: list[str] = Field(description="droits attribués directement (compte) ou au groupe")
    effective: list[EffectiveCapabilityOut] = Field(default_factory=list,
                                                    description="compte : droits effectifs et leur origine")


def effective_out(db: Session, user: User) -> list[EffectiveCapabilityOut]:
    return [EffectiveCapabilityOut(key=k, sources=[CapabilitySourceOut(**s) for s in v])
            for k, v in sorted(explain_capabilities(db, user).items()) if k in KEYS]


def _deny(db: Session, principal: Principal, reason: str, message: str, **fields) -> HTTPException:
    audit_event(db, "access_denied", user_id=str(principal.user.id), reason=reason,
                token_id=str(principal.token.id) if principal.is_token else None, **fields)
    return HTTPException(status.HTTP_403_FORBIDDEN, message)


def guard_target(db: Session, principal: Principal, target: User) -> None:
    """Un non-administrateur ne modifie ni un administrateur ni un compte plus puissant que lui."""
    if principal.user.is_admin:
        return
    if target.is_admin:
        raise _deny(db, principal, "target_is_admin", "compte administrateur : réservé aux administrateurs",
                    target_id=str(target.id))
    extra = effective_capabilities(db, target) - effective_capabilities(db, principal.user)
    if extra:
        raise _deny(db, principal, "target_more_privileged",
                    "ce compte a des droits que vous n'avez pas : réservé aux administrateurs",
                    target_id=str(target.id), capabilities=sorted(extra))


def guard_grant(db: Session, principal: Principal, changed: set[str], target_id: str) -> None:
    """Un non-administrateur n'attribue ni ne retire que des droits qu'il a."""
    if principal.user.is_admin:
        return
    extra = changed - effective_capabilities(db, principal.user)
    if extra:
        raise _deny(db, principal, "capability_not_held", "vous ne pouvez attribuer ou retirer que vos propres droits",
                    target_id=target_id, capabilities=sorted(extra))


def guard_group_join(db: Session, principal: Principal, group: Group, user_id: uuid.UUID) -> None:
    """Ajout d'un membre par un non-administrateur : jamais soi-même, et groupe sans droit qu'il n'a pas."""
    if principal.user.is_admin:
        return
    if user_id == principal.user.id:
        raise _deny(db, principal, "self_group_join", "on ne peut pas s'ajouter soi-même à un groupe",
                    target_id=str(group.id))
    caps = set(db.scalars(select(GroupCapability.capability).where(GroupCapability.group_id == group.id)))
    extra = caps - effective_capabilities(db, principal.user)
    if extra:
        raise _deny(db, principal, "group_more_privileged",
                    "ce groupe donne des droits que vous n'avez pas : réservé aux administrateurs",
                    target_id=str(group.id), capabilities=sorted(extra))


def _clean(keys: list[str]) -> set[str]:
    unknown = sorted(set(keys) - KEYS)
    if unknown:
        raise HTTPException(422, [{"loc": ["body", "capabilities"], "msg": f"droit(s) inconnu(s) : {', '.join(unknown)}",
                                   "type": "value_error"}])
    return set(keys)


@router.get("/capabilities", response_model=list[CapabilityOut])
def list_capabilities(_: Annotated[Principal, Depends(get_principal)]) -> list[CapabilityOut]:
    """Catalogue des droits sur les outils et les actions, dans l'ordre d'affichage."""
    return [CapabilityOut(key=c.key, label=c.label, description=c.description, category=c.category, kind=c.kind)
            for c in CATALOG]


@router.get("/users/{user_id}/capabilities", response_model=CapabilitiesOut)
def get_user_capabilities(user_id: uuid.UUID, _: Annotated[Principal, Depends(require_user_admin)],
                          db: Annotated[Session, Depends(get_db)]) -> CapabilitiesOut:
    """Droits attribués directement au compte, et droits effectifs avec leur origine (direct, groupe, admin)."""
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "utilisateur introuvable")
    direct = sorted(db.scalars(select(UserCapability.capability).where(UserCapability.user_id == user.id)))
    return CapabilitiesOut(direct=direct, effective=effective_out(db, user))


@router.put("/users/{user_id}/capabilities", response_model=CapabilitiesOut)
def set_user_capabilities(user_id: uuid.UUID, body: CapabilitiesIn,
                          principal: Annotated[Principal, Depends(require_user_admin)],
                          db: Annotated[Session, Depends(get_db)]) -> CapabilitiesOut:
    """Remplace les droits attribués directement au compte (les droits venant de ses groupes restent). Un
    administrateur a déjà tous les droits (400). Non-administrateur : ni ses propres droits, ni un compte plus
    puissant, ni un droit qu'il n'a pas (403)."""
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "utilisateur introuvable")
    if user.is_admin:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "un administrateur a déjà tous les droits")
    wanted = _clean(body.capabilities)
    if user.id == principal.user.id:
        raise _deny(db, principal, "self_capabilities", "on ne peut pas modifier ses propres droits",
                    target_id=str(user.id))
    guard_target(db, principal, user)
    current = set(db.scalars(select(UserCapability.capability).where(UserCapability.user_id == user.id)))
    added, removed = wanted - current, current - wanted
    guard_grant(db, principal, added | removed, str(user.id))
    if added or removed:
        db.execute(delete(UserCapability).where(UserCapability.user_id == user.id,
                                                UserCapability.capability.in_(removed)))
        db.add_all(UserCapability(user_id=user.id, capability=c) for c in sorted(added))
        db.commit()
        audit_event(db, "capabilities_changed", user_id=str(principal.user.id), target_type="user",
                    target_id=str(user.id), added=sorted(added) or None, removed=sorted(removed) or None,
                    token_id=str(principal.token.id) if principal.is_token else None)
    return CapabilitiesOut(direct=sorted(wanted), effective=effective_out(db, user))


@router.put("/groups/{group_id}/capabilities", response_model=CapabilitiesOut)
def set_group_capabilities(group_id: uuid.UUID, body: CapabilitiesIn,
                           principal: Annotated[Principal, Depends(require_capability("groups.manage"))],
                           db: Annotated[Session, Depends(get_db)]) -> CapabilitiesOut:
    """Remplace les droits du groupe : ses membres les ont aussitôt. Non-administrateur : seulement des droits qu'il
    a (403)."""
    group = db.get(Group, group_id)
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "groupe introuvable")
    wanted = _clean(body.capabilities)
    current = set(db.scalars(select(GroupCapability.capability).where(GroupCapability.group_id == group.id)))
    added, removed = wanted - current, current - wanted
    guard_grant(db, principal, added | removed, str(group.id))
    if added or removed:
        db.execute(delete(GroupCapability).where(GroupCapability.group_id == group.id,
                                                 GroupCapability.capability.in_(removed)))
        db.add_all(GroupCapability(group_id=group.id, capability=c) for c in sorted(added))
        db.commit()
        audit_event(db, "capabilities_changed", user_id=str(principal.user.id), target_type="group",
                    target_id=str(group.id), added=sorted(added) or None, removed=sorted(removed) or None)
    return CapabilitiesOut(direct=sorted(wanted))
