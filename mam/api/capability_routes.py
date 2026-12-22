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
from mam.models import Group, GroupCapability, GroupSendTarget, Storage, User, UserCapability, UserSendTarget
from mam.permissions import effective_capabilities, explain_capabilities, explain_send_targets, folders_beyond

router = APIRouter(tags=["utilisateurs"])


class CapabilityOut(BaseModel):
    key: str = Field(description="ex. ingest.manage")
    label: str
    description: str
    category: str = Field(description="outil ou « Actions sur les médias »")
    kind: str = Field(description="tool (outil) | action (action sur les médias, droit du dossier aussi requis)")


class CapabilitiesIn(BaseModel):
    capabilities: list[str] = Field(max_length=len(CATALOG), description="liste complète des droits attribués")
    send_storages: list[uuid.UUID] | None = Field(None, max_length=200, description="stockages de playout choisis "
                                                  "pour « Send to » (liste complète) ; absent : inchangés")


class CapabilitySourceOut(BaseModel):
    type: str = Field(description="admin | direct | group")
    id: str | None = None
    name: str | None = None


class EffectiveCapabilityOut(BaseModel):
    key: str
    sources: list[CapabilitySourceOut]


class SendStorageOut(BaseModel):
    id: uuid.UUID
    name: str
    sources: list[CapabilitySourceOut] = Field(default_factory=list, description="compte : origine du choix")


class CapabilitiesOut(BaseModel):
    direct: list[str] = Field(description="droits attribués directement (compte) ou au groupe")
    send_storages: list[uuid.UUID] = Field(default_factory=list, description="stockages de playout choisis "
                                           "directement (compte) ou pour le groupe")
    send_storages_effective: list[SendStorageOut] = Field(default_factory=list, description="compte : stockages "
                                                          "choisis pour lui ou ses groupes, avec l'origine")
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
    extra |= {f"send:{x}" for x in _storages_not_held(db, principal, set(explain_send_targets(db, target)))}
    if extra:
        raise _deny(db, principal, "target_more_privileged",
                    "ce compte a des droits que vous n'avez pas : réservé aux administrateurs",
                    target_id=str(target.id), capabilities=sorted(extra))


def guard_password_reset(db: Session, principal: Principal, target: User) -> None:
    """Fixer le mot de passe d'un compte, c'est pouvoir s'en servir : refusé à un non-administrateur si ce compte voit
    ou modifie des dossiers qui lui sont fermés (les droits sur les outils sont vérifiés par guard_target)."""
    if principal.user.is_admin:
        return
    if beyond := folders_beyond(db, principal.user, user=target):
        raise _deny(db, principal, "target_more_folders",
                    "ce compte a accès à des dossiers que vous n'avez pas : mot de passe réservé aux administrateurs",
                    target_id=str(target.id), folders=len(beyond))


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
    guard_group_rights(db, principal, group)


def guard_group_rights(db: Session, principal: Principal, group: Group) -> None:
    """Un non-administrateur ne fait entrer personne (ajout, compte créé, correspondance de l'annuaire) dans un groupe
    qui donne des droits, des envois ou des accès à des dossiers qu'il n'a pas."""
    if principal.user.is_admin:
        return
    caps = set(db.scalars(select(GroupCapability.capability).where(GroupCapability.group_id == group.id)))
    extra = caps - effective_capabilities(db, principal.user)
    group_storages = set(db.scalars(select(GroupSendTarget.storage_id).where(GroupSendTarget.group_id == group.id)))
    extra |= {f"send:{x}" for x in _storages_not_held(db, principal, group_storages)}
    if extra:
        raise _deny(db, principal, "group_more_privileged",
                    "ce groupe donne des droits que vous n'avez pas : réservé aux administrateurs",
                    target_id=str(group.id), capabilities=sorted(extra))
    if beyond := folders_beyond(db, principal.user, group_id=group.id):
        raise _deny(db, principal, "group_more_folders",
                    "ce groupe donne accès à des dossiers que vous n'avez pas : réservé aux administrateurs",
                    target_id=str(group.id), folders=len(beyond))


def _storages_not_held(db: Session, principal: Principal, storages: set) -> set:
    """Stockages de playout de la liste vers lesquels la personne ne peut pas envoyer elle-même."""
    if principal.user.is_admin or not storages:
        return set()
    from mam.api.send_routes import allowed_send_storages
    mine = allowed_send_storages(db, principal) if "assets.send" in effective_capabilities(db, principal.user) else set()
    return storages - mine


def _clean_storages(db: Session, ids: list[uuid.UUID] | None) -> set[uuid.UUID] | None:
    if ids is None:
        return None
    found = {st.id: st for st in db.scalars(select(Storage).where(Storage.id.in_(set(ids))))}
    bad = [str(i) for i in ids if i not in found or not found[i].is_playout]
    if bad:
        raise HTTPException(422, [{"loc": ["body", "send_storages"], "type": "value_error",
                                   "msg": f"stockage(s) de playout introuvable(s) : {', '.join(bad)}"}])
    return set(ids)


def guard_storages(db: Session, principal: Principal, changed: set[uuid.UUID], target_id: str) -> None:
    """Un non-administrateur ne choisit ou ne retire que des stockages vers lesquels il peut lui-même envoyer."""
    if principal.user.is_admin or not changed:
        return
    extra = _storages_not_held(db, principal, changed)
    if extra:
        raise _deny(db, principal, "storage_not_held", "vous ne pouvez choisir que des stockages vers lesquels vous "
                    "pouvez vous-même envoyer", target_id=target_id, storages=sorted(str(x) for x in extra))


def _apply_storages(db: Session, model, owner_col, owner_id, wanted: set[uuid.UUID] | None) -> tuple[set, set, set]:
    current = set(db.scalars(select(model.storage_id).where(owner_col == owner_id)))
    if wanted is None:
        return current, set(), set()
    added, removed = wanted - current, current - wanted
    if removed:
        db.execute(delete(model).where(owner_col == owner_id, model.storage_id.in_(removed)))
    return wanted, added, removed


def user_send_out(db: Session, user: User) -> list[SendStorageOut]:
    names = {st.id: st.name for st in db.scalars(select(Storage))}
    return [SendStorageOut(id=sid, name=names.get(sid, "?"), sources=[CapabilitySourceOut(**x) for x in src])
            for sid, src in sorted(explain_send_targets(db, user).items(), key=lambda kv: names.get(kv[0], ""))]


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


class PlayoutStorageOut(BaseModel):
    id: uuid.UUID
    name: str
    enabled: bool


@router.get("/capabilities/send-storages", response_model=list[PlayoutStorageOut])
def list_send_storages(principal: Annotated[Principal, Depends(get_principal)],
                       db: Annotated[Session, Depends(get_db)]) -> list[PlayoutStorageOut]:
    """Stockages de playout (étiquette ply) que l'on peut choisir pour « Send to » dans les droits d'un compte ou
    d'un groupe. Droit de gérer les comptes ou les groupes."""
    caps = effective_capabilities(db, principal.user) if not principal.is_token else frozenset()
    if not caps & {"users.manage", "groups.manage"}:
        raise _deny(db, principal, "capability_missing", "droit de gérer les comptes ou les groupes requis",
                    capability="users.manage")
    return [PlayoutStorageOut(id=st.id, name=st.name, enabled=st.enabled)
            for st in db.scalars(select(Storage).order_by(Storage.name)) if st.is_playout]


@router.get("/users/{user_id}/capabilities", response_model=CapabilitiesOut)
def get_user_capabilities(user_id: uuid.UUID, _: Annotated[Principal, Depends(require_user_admin)],
                          db: Annotated[Session, Depends(get_db)]) -> CapabilitiesOut:
    """Droits attribués directement au compte, et droits effectifs avec leur origine (direct, groupe, admin)."""
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "utilisateur introuvable")
    direct = sorted(db.scalars(select(UserCapability.capability).where(UserCapability.user_id == user.id)))
    storages = sorted(db.scalars(select(UserSendTarget.storage_id).where(UserSendTarget.user_id == user.id)), key=str)
    return CapabilitiesOut(direct=direct, effective=effective_out(db, user), send_storages=storages,
                           send_storages_effective=user_send_out(db, user))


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
    storages = _clean_storages(db, body.send_storages)
    current = set(db.scalars(select(UserCapability.capability).where(UserCapability.user_id == user.id)))
    added, removed = wanted - current, current - wanted
    guard_grant(db, principal, added | removed, str(user.id))
    current_st = set(db.scalars(select(UserSendTarget.storage_id).where(UserSendTarget.user_id == user.id)))
    if storages is not None:
        guard_storages(db, principal, storages ^ current_st, str(user.id))
    if added or removed:
        db.execute(delete(UserCapability).where(UserCapability.user_id == user.id,
                                                UserCapability.capability.in_(removed)))
        db.add_all(UserCapability(user_id=user.id, capability=c) for c in sorted(added))
    final_st, st_added, st_removed = _apply_storages(db, UserSendTarget, UserSendTarget.user_id, user.id, storages)
    db.add_all(UserSendTarget(user_id=user.id, storage_id=x) for x in sorted(st_added, key=str))
    if added or removed or st_added or st_removed:
        db.commit()
        audit_event(db, "capabilities_changed", user_id=str(principal.user.id), target_type="user",
                    target_id=str(user.id), added=sorted(added) or None, removed=sorted(removed) or None,
                    send_storages_added=sorted(str(x) for x in st_added) or None,
                    send_storages_removed=sorted(str(x) for x in st_removed) or None,
                    token_id=str(principal.token.id) if principal.is_token else None)
    return CapabilitiesOut(direct=sorted(wanted), effective=effective_out(db, user),
                           send_storages=sorted(final_st, key=str), send_storages_effective=user_send_out(db, user))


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
    storages = _clean_storages(db, body.send_storages)
    current = set(db.scalars(select(GroupCapability.capability).where(GroupCapability.group_id == group.id)))
    added, removed = wanted - current, current - wanted
    guard_grant(db, principal, added | removed, str(group.id))
    current_st = set(db.scalars(select(GroupSendTarget.storage_id).where(GroupSendTarget.group_id == group.id)))
    if storages is not None:
        guard_storages(db, principal, storages ^ current_st, str(group.id))
    if added or removed:
        db.execute(delete(GroupCapability).where(GroupCapability.group_id == group.id,
                                                 GroupCapability.capability.in_(removed)))
        db.add_all(GroupCapability(group_id=group.id, capability=c) for c in sorted(added))
    final_st, st_added, st_removed = _apply_storages(db, GroupSendTarget, GroupSendTarget.group_id, group.id, storages)
    db.add_all(GroupSendTarget(group_id=group.id, storage_id=x) for x in sorted(st_added, key=str))
    if added or removed or st_added or st_removed:
        db.commit()
        audit_event(db, "capabilities_changed", user_id=str(principal.user.id), target_type="group",
                    target_id=str(group.id), added=sorted(added) or None, removed=sorted(removed) or None,
                    send_storages_added=sorted(str(x) for x in st_added) or None,
                    send_storages_removed=sorted(str(x) for x in st_removed) or None)
    return CapabilitiesOut(direct=sorted(wanted), send_storages=sorted(final_st, key=str))
