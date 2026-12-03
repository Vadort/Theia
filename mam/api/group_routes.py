"""Groupes d'utilisateurs : création, modification, suppression, membres, droits effectifs.

- Gestion des groupes et de leurs membres : **administrateurs** (session), comme la gestion des comptes.
- Liste des groupes (`GET /groups`) : administrateurs, et responsables d'au moins un dossier (droit « Gestion ») pour
  pouvoir attribuer un accès à un groupe sur leur dossier (`PUT /folders/{id}/group-grants/{group_id}`).
- Droits effectifs d'un compte (`GET /users/{id}/access`, `GET /auth/me/access`) : rôle par dossier et origine
  (direct, groupe, hérité d'un dossier parent), selon les règles de mam.permissions.
Toutes les modifications sont auditées (jamais de secret)."""
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam.api.deps import audit_event, get_db, get_session_principal, has_capability, require_capability, require_user_admin
from mam.api.ingest_routes import field_error
from mam.auth import Principal
from mam.models import Folder, FolderRole, Group, GroupCapability, GroupFolderGrant, GroupMember, GroupSendTarget, User
from mam.permissions import AccessLevel, Right, explain_access, folder_rights_map, role_level

router = APIRouter(tags=["groupes"])


class GroupIn(BaseModel):
    name: str = Field(max_length=200)
    description: str | None = Field(None, max_length=500)


class GroupPatch(BaseModel):
    name: str | None = Field(None, max_length=200)
    description: str | None = Field(None, max_length=500)


class GroupOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None = None
    members: int = Field(description="nombre de membres")
    grants: int = Field(description="nombre de dossiers où le groupe a un accès attribué")
    created_at: datetime
    updated_at: datetime


class MemberOut(BaseModel):
    user_id: uuid.UUID
    username: str = Field(description="identifiant de connexion")
    email: str | None = Field(description="adresse e-mail facultative")
    is_active: bool
    is_admin: bool
    added_at: datetime


class GroupGrantOut(BaseModel):
    folder_id: uuid.UUID
    folder_name: str
    role: FolderRole
    level: AccessLevel | None = Field(description="niveau correspondant ; null pour un rôle avancé (contributor, manager)")
    updated_at: datetime


class GroupDetailOut(GroupOut):
    member_list: list[MemberOut]
    grant_list: list[GroupGrantOut]
    capabilities: list[str] = Field(default_factory=list, description="droits du groupe sur les outils et les actions "
                                    "(mam.capabilities), donnés à tous ses membres")
    send_storages: list[uuid.UUID] = Field(default_factory=list, description="stockages de playout autorisés pour "
                                           "« Send to » aux membres (avec le droit assets.send)")


class AccessSourceOut(BaseModel):
    kind: str = Field(description="direct (accès attribué à la personne) ou group")
    group_id: uuid.UUID | None = None
    group_name: str | None = None
    role: FolderRole
    granted_on: uuid.UUID = Field(description="dossier où l'accès est attribué (ce dossier ou un parent)")
    granted_on_name: str | None = None
    inherited: bool = Field(description="attribué sur un dossier parent")


class AccessOut(BaseModel):
    folder_id: uuid.UUID
    folder_name: str
    folder_path: list[str] = Field(description="noms des dossiers, de la racine à celui-ci")
    role: FolderRole | None = Field(description="rôle effectif ; none = aucun accès")
    level: AccessLevel = Field(description="niveau effectif : forbidden, read_only, modify")
    rights: list[str]
    rule: str = Field(description="admin | single (une seule source) | union (sources cumulées, la plus permissive) "
                                  "| direct_forbidden (Interdit direct : prime sur les groupes)")
    sources: list[AccessSourceOut]


class UserAccessOut(BaseModel):
    user_id: uuid.UUID
    username: str = Field(description="identifiant de connexion")
    email: str | None = Field(description="adresse e-mail facultative")
    is_admin: bool
    groups: list[dict] = Field(description="[{id, name}]")
    folders: list[AccessOut]
    capabilities: list[dict] = Field(default_factory=list, description="droits effectifs sur les outils et les "
                                     "actions : [{key, sources: [{type: admin|direct|group, id, name}]}]")


def _clean_name(name: str) -> str:
    name = " ".join((name or "").split())
    if not name:
        raise field_error(["name"], "nom obligatoire")
    if len(name) > 100 or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise field_error(["name"], "100 caractères au plus, sans caractère de contrôle")
    return name


def _clean_description(text: str | None) -> str | None:
    text = " ".join((text or "").split())
    if any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise field_error(["description"], "caractère de contrôle interdit")
    return text or None


def _get(db: Session, group_id: uuid.UUID) -> Group:
    g = db.get(Group, group_id)
    if g is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "groupe introuvable")
    return g


def _out(db: Session, g: Group) -> GroupOut:
    members = db.scalar(select(func.count()).where(GroupMember.group_id == g.id)) or 0
    grants = db.scalar(select(func.count()).where(GroupFolderGrant.group_id == g.id)) or 0
    return GroupOut(id=g.id, name=g.name, description=g.description, members=members, grants=grants,
                    created_at=g.created_at, updated_at=g.updated_at)


def _detail(db: Session, g: Group) -> GroupDetailOut:
    members = [MemberOut(user_id=u.id, username=u.username, email=u.email, is_active=u.is_active, is_admin=u.is_admin, added_at=m.created_at)
               for m, u in db.execute(select(GroupMember, User).join(User, User.id == GroupMember.user_id)
                                      .where(GroupMember.group_id == g.id).order_by(User.username))]
    grants = [GroupGrantOut(folder_id=gr.folder_id, folder_name=name, role=gr.role, level=role_level(gr.role),
                            updated_at=gr.updated_at)
              for gr, name in db.execute(select(GroupFolderGrant, Folder.name).join(Folder, Folder.id == GroupFolderGrant.folder_id)
                                         .where(GroupFolderGrant.group_id == g.id).order_by(Folder.path))]
    caps = sorted(db.scalars(select(GroupCapability.capability).where(GroupCapability.group_id == g.id)))
    storages = sorted(db.scalars(select(GroupSendTarget.storage_id).where(GroupSendTarget.group_id == g.id)), key=str)
    return GroupDetailOut(**_out(db, g).model_dump(), member_list=members, grant_list=grants, capabilities=caps,
                          send_storages=storages)


def require_group_reader(principal: Annotated[Principal, Depends(get_session_principal)],
                         db: Annotated[Session, Depends(get_db)]) -> Principal:
    """Administrateur, droit de gérer les groupes ou les comptes, ou responsable (« Gestion ») d'au moins un dossier."""
    if principal.user.is_admin or has_capability(db, principal, "groups.manage") or \
            has_capability(db, principal, "users.manage") or any(Right.ADMIN in r for r in folder_rights_map(db, principal).values()):
        return principal
    audit_event(db, "access_denied", user_id=str(principal.user.id), reason="group_list_denied")
    raise HTTPException(status.HTTP_403_FORBIDDEN, "réservé aux administrateurs et aux responsables de dossier")


@router.get("/groups", response_model=list[GroupOut])
def list_groups(_: Annotated[Principal, Depends(require_group_reader)], db: Annotated[Session, Depends(get_db)]) -> list[GroupOut]:
    """Groupes d'utilisateurs (nombre de membres et de dossiers où ils ont un accès)."""
    return [_out(db, g) for g in db.scalars(select(Group).order_by(Group.name))]


@router.post("/groups", response_model=GroupDetailOut, status_code=status.HTTP_201_CREATED)
def create_group(body: GroupIn, principal: Annotated[Principal, Depends(require_capability("groups.manage"))],
                 db: Annotated[Session, Depends(get_db)]) -> GroupDetailOut:
    """Crée un groupe (nom unique). Il ne donne aucun droit tant qu'aucun accès ne lui est attribué sur un dossier."""
    g = Group(name=_clean_name(body.name), description=_clean_description(body.description), created_by=principal.user.id)
    db.add(g)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise field_error(["name"], "un groupe porte déjà ce nom", 409) from None
    audit_event(db, "group_created", user_id=str(principal.user.id), target_type="group", target_id=str(g.id), group_name=g.name)
    return _detail(db, g)


@router.get("/groups/{group_id}", response_model=GroupDetailOut)
def get_group(group_id: uuid.UUID, _: Annotated[Principal, Depends(require_capability("groups.manage"))],
              db: Annotated[Session, Depends(get_db)]) -> GroupDetailOut:
    """Détail d'un groupe : membres et accès attribués par dossier."""
    return _detail(db, _get(db, group_id))


@router.patch("/groups/{group_id}", response_model=GroupDetailOut)
def update_group(group_id: uuid.UUID, body: GroupPatch, principal: Annotated[Principal, Depends(require_capability("groups.manage"))],
                 db: Annotated[Session, Depends(get_db)]) -> GroupDetailOut:
    """Renomme un groupe ou modifie sa description. Nom déjà pris : 409."""
    g = _get(db, group_id)
    changed = []
    if body.name is not None and _clean_name(body.name) != g.name:
        g.name = _clean_name(body.name)
        changed.append("name")
    if body.description is not None and _clean_description(body.description) != g.description:
        g.description = _clean_description(body.description)
        changed.append("description")
    if changed:
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise field_error(["name"], "un groupe porte déjà ce nom", 409) from None
        audit_event(db, "group_updated", user_id=str(principal.user.id), target_type="group", target_id=str(g.id), changed=changed)
    return _detail(db, g)


@router.delete("/groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_group(group_id: uuid.UUID, principal: Annotated[Principal, Depends(require_capability("groups.manage"))],
                 db: Annotated[Session, Depends(get_db)]) -> Response:
    """Supprime un groupe, ses appartenances et ses accès par dossier : ses membres perdent immédiatement les droits
    qu'il leur donnait (leurs droits directs et ceux de leurs autres groupes restent)."""
    g = _get(db, group_id)
    members = db.scalar(select(func.count()).where(GroupMember.group_id == g.id)) or 0
    grants = db.scalar(select(func.count()).where(GroupFolderGrant.group_id == g.id)) or 0
    name = g.name
    db.execute(delete(GroupMember).where(GroupMember.group_id == g.id))
    db.execute(delete(GroupFolderGrant).where(GroupFolderGrant.group_id == g.id))
    db.delete(g)
    db.commit()
    audit_event(db, "group_deleted", user_id=str(principal.user.id), target_type="group", target_id=str(group_id),
                group_name=name, members=members, grants=grants)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/groups/{group_id}/members/{user_id}", response_model=GroupDetailOut)
def add_member(group_id: uuid.UUID, user_id: uuid.UUID, principal: Annotated[Principal, Depends(require_capability("groups.manage"))],
               db: Annotated[Session, Depends(get_db)]) -> GroupDetailOut:
    """Ajoute un utilisateur au groupe (sans effet s'il en est déjà membre) : il hérite aussitôt des accès du groupe."""
    g = _get(db, group_id)
    if db.get(User, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "utilisateur introuvable")
    from mam.api.capability_routes import guard_group_join
    guard_group_join(db, principal, g, user_id)
    exists = db.scalar(select(GroupMember.id).where(GroupMember.group_id == g.id, GroupMember.user_id == user_id))
    if exists is None:
        db.add(GroupMember(group_id=g.id, user_id=user_id, created_by=principal.user.id))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()                                # ajouté au même instant par une autre requête
        else:
            audit_event(db, "group_member_added", user_id=str(principal.user.id), target_type="group",
                        target_id=str(g.id), member_id=str(user_id))
    return _detail(db, g)


@router.delete("/groups/{group_id}/members/{user_id}", response_model=GroupDetailOut)
def remove_member(group_id: uuid.UUID, user_id: uuid.UUID, principal: Annotated[Principal, Depends(require_capability("groups.manage"))],
                  db: Annotated[Session, Depends(get_db)]) -> GroupDetailOut:
    """Retire un utilisateur du groupe : il perd aussitôt les droits que ce groupe lui donnait. Non membre : 404."""
    g = _get(db, group_id)
    m = db.scalar(select(GroupMember).where(GroupMember.group_id == g.id, GroupMember.user_id == user_id))
    if m is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "cet utilisateur n'est pas membre du groupe")
    db.delete(m)
    db.commit()
    audit_event(db, "group_member_removed", user_id=str(principal.user.id), target_type="group", target_id=str(g.id),
                member_id=str(user_id))
    return _detail(db, g)


# --- Droits effectifs ------------------------------------------------------------------------------

def user_access(db: Session, user: User) -> UserAccessOut:
    from mam.api.capability_routes import effective_out
    from mam.permissions import ROLE_RIGHTS, access_level
    folders = {f.id: f for f in db.scalars(select(Folder))}
    items = []
    for row in explain_access(db, user):
        f = folders[row["folder_id"]]
        rights = ROLE_RIGHTS[row["role"]] if row["role"] else frozenset()
        items.append(AccessOut(folder_id=f.id, folder_name=f.name,
                               folder_path=[folders[c].name for c in f.chain() if c in folders],
                               role=row["role"], level=access_level(rights), rights=sorted(r.value for r in rights),
                               rule=row["rule"], sources=[AccessSourceOut(**s) for s in row["sources"]]))
    items.sort(key=lambda a: [n.casefold() for n in a.folder_path])
    return UserAccessOut(user_id=user.id, username=user.username, email=user.email, is_admin=user.is_admin,
                         groups=[{"id": str(g.id), "name": g.name} for g in user.groups], folders=items,
                         capabilities=[c.model_dump() for c in effective_out(db, user)])


@router.get("/users/{user_id}/access", response_model=UserAccessOut)
def get_user_access(user_id: uuid.UUID, _: Annotated[Principal, Depends(require_user_admin)],
                    db: Annotated[Session, Depends(get_db)]) -> UserAccessOut:
    """Droits effectifs d'un compte, dossier par dossier, avec leur origine (direct, groupe, hérité) et la règle
    appliquée."""
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "utilisateur introuvable")
    return user_access(db, user)


@router.get("/auth/me/access", response_model=UserAccessOut)
def get_my_access(principal: Annotated[Principal, Depends(get_session_principal)],
                  db: Annotated[Session, Depends(get_db)]) -> UserAccessOut:
    """Mes groupes et mes droits effectifs, dossier par dossier, avec leur origine."""
    return user_access(db, principal.user)
