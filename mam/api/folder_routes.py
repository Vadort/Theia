"""Dossiers, droits par dossier (grants) et consultation de l'audit.

- Un dossier sans aucun droit est invisible : 404 (on ne révèle pas son existence).
- Visible mais droit insuffisant : 403, audité (`access_denied`).
- Créer, renommer, supprimer un dossier et gérer ses grants exige le droit `admin` sur le dossier
  (rôle `manager` hérité ou `is_admin`) et une session de connexion (pas un token).
"""
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import exists, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam import rights_cache
from mam.api.deps import audit_event, get_db, get_principal, get_session_principal, require_capability, require_scope
from mam.auth import Principal
from mam.models import (Asset, AuditEvent, Folder, FolderGrant, FolderRole, Group, GroupFolderGrant, GroupMember, IngestSource,
                        Storage, User)
from mam.permissions import (INGEST_FOLDER_NAME, LEVEL_ROLES, AccessLevel, Right, access_level, can_create_child, can_rename_or_delete,
                             create_folder, effective_rights, folder_rights_map, ingest_folder, move_impact, role_level)

router = APIRouter(tags=["dossiers"])


def _clean_name(value: str) -> str:
    value = " ".join(value.split())
    if not value or len(value) > 255 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("nom de dossier invalide (1 à 255 caractères, sans caractère de contrôle)")
    if any(c in value for c in "/\\") or value in (".", ".."):
        raise ValueError("nom de dossier invalide : « / », « \\ », « . » et « .. » sont interdits")
    return value


class FolderRename(BaseModel):
    name: str

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        return _clean_name(value)


class FolderIn(FolderRename):
    parent_id: uuid.UUID | None = None


class FolderOut(BaseModel):
    id: uuid.UUID
    name: str
    parent_id: uuid.UUID | None
    rights: list[str]
    access: AccessLevel = Field(description="votre niveau effectif : forbidden, read_only ou modify")
    can_create_child: bool = Field(False, description="vous pouvez y créer un sous-dossier")
    can_rename: bool = Field(False, description="vous pouvez le renommer ou le supprimer (s'il est vide)")


class MoveImpactOut(BaseModel):
    same_access: bool = Field(description="les mêmes personnes, au même niveau, voient la source et la cible")
    newly_visible: int = Field(description="personnes qui verront le média après le déplacement")
    no_longer_visible: int = Field(description="personnes qui ne le verront plus")
    level_changed: int = Field(description="personnes dont le niveau (lecture seule / modification) change")


class GrantIn(BaseModel):
    """Exactement l'un des deux : `level` (forbidden, read_only, modify) ou `role` (rôles avancés compris)."""
    role: FolderRole | None = None
    level: AccessLevel | None = None

    @model_validator(mode="after")
    def _one_of(self):
        if (self.role is None) == (self.level is None):
            raise ValueError("indiquer soit `level` (forbidden, read_only, modify), soit `role`")
        return self

    @property
    def resolved_role(self) -> FolderRole:
        return self.role if self.role is not None else LEVEL_ROLES[self.level]


class GrantOut(BaseModel):
    user_id: uuid.UUID
    username: str = Field(description="identifiant de connexion")
    email: str | None = Field(description="adresse e-mail facultative")
    role: FolderRole
    level: AccessLevel | None = Field(description="niveau correspondant ; null pour un rôle avancé (contributor, manager)")
    updated_at: datetime


class GroupGrantFolderOut(BaseModel):
    group_id: uuid.UUID
    group_name: str
    members: int
    role: FolderRole
    level: AccessLevel | None = Field(description="niveau correspondant ; null pour un rôle avancé (contributor, manager)")
    updated_at: datetime


class AuditOut(BaseModel):
    id: int
    created_at: datetime
    action: str
    outcome: str
    actor_user_id: uuid.UUID | None
    actor_name: str | None = Field(None, description="identifiant du compte, s'il existe encore")
    actor_token_id: uuid.UUID | None
    ip: str | None
    target_type: str | None
    target_id: str | None
    target_name: str | None = Field(None, description="nom du compte ou du groupe visé, s'il existe encore")
    details: dict | None


def _rights_fields(rights, parent_rights=None) -> dict:
    return {"rights": sorted(r.value for r in rights), "access": access_level(rights).value,
            "can_create_child": can_create_child(rights), "can_rename": can_rename_or_delete(rights, parent_rights)}


def _out(folder: Folder, rights, parent_rights=None) -> FolderOut:
    return FolderOut(id=folder.id, name=folder.name, parent_id=folder.parent_id, **_rights_fields(rights, parent_rights))


def _parent_rights(db: Session, principal: Principal, folder: Folder) -> frozenset[Right] | None:
    if folder.parent_id is None:
        return None
    parent = db.get(Folder, folder.parent_id)
    return effective_rights(db, principal, parent) if parent else frozenset()


def _sibling_conflict(db: Session, name: str, parent_id: uuid.UUID | None, exclude: uuid.UUID | None = None) -> bool:
    """Conflit de nom sans distinction de casse ni d'accents composés (« Projets » / « projets »)."""
    siblings = db.scalars(select(Folder.name).where(Folder.parent_id.is_(None) if parent_id is None else Folder.parent_id == parent_id,
                                                    Folder.id != exclude if exclude else True))
    return name.casefold() in {n.casefold() for n in siblings}


def _deny_manage(db: Session, principal: Principal, folder_id, reason: str) -> HTTPException:
    audit_event(db, "access_denied", user_id=str(principal.user.id), target_type="folder", target_id=str(folder_id),
                reason=reason)
    return HTTPException(status.HTTP_403_FORBIDDEN, "droit « Modification » requis sur le dossier et sur son dossier parent "
                         "(ou « Gestion du dossier »)")


def _visible(db: Session, principal: Principal, folder_id: uuid.UUID) -> tuple[Folder, frozenset[Right]]:
    folder = db.get(Folder, folder_id)
    rights = effective_rights(db, principal, folder) if folder else frozenset()
    if not rights:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "dossier introuvable")
    return folder, rights


def _require(db: Session, principal: Principal, folder: Folder, rights, right: Right) -> None:
    if right not in rights:
        audit_event(db, "access_denied", user_id=str(principal.user.id),
                    token_id=str(principal.token.id) if principal.token else None,
                    target_type="folder", target_id=str(folder.id), reason="right_missing", right=right.value)
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"droit « {right.value} » requis sur ce dossier")


# --- Dossiers --------------------------------------------------------------------------------

@router.get("/folders", response_model=list[FolderOut],
            responses={304: {"description": "arborescence inchangée depuis l'ETag envoyé (If-None-Match)"}})
def list_folders(request: Request, principal: Annotated[Principal, Depends(get_principal)],
                 db: Annotated[Session, Depends(get_db)]) -> list[FolderOut] | Response:
    """Dossiers sur lesquels le principal a au moins un droit, avec ses droits effectifs.

    ETag : version des droits (mam.rights_cache, incrémentée par toute création, tout renommage, déplacement ou
    suppression de dossier et tout changement de droit) et identité du demandeur. Le navigateur redemande avec
    If-None-Match : sans changement, 304 sans corps, sans lire les dossiers ni produire le JSON."""
    version = rights_cache.current_version(db)
    etag = None
    if version is not None:
        who = f"t{principal.token.id}" if principal.token is not None else f"u{principal.user.id}"
        etag = f'W/"folders-{version}-{who}"'
        cache_headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
        if etag in [t.strip() for t in request.headers.get("if-none-match", "").split(",")]:
            return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=cache_headers)
    rights = folder_rights_map(db, principal)
    # JSON écrit directement : des milliers de dossiers ne partagent que quelques jeux de droits, calculés une fois
    # chacun ; un objet FolderOut validé par dossier coûtait l'essentiel du temps de la page.
    shared: dict[tuple, dict] = {}
    items = []
    for folder_id, name, parent_id in db.execute(select(Folder.id, Folder.name, Folder.parent_id).order_by(Folder.path)) if rights else ():
        own = rights.get(folder_id)
        if not own:
            continue
        above = None if parent_id is None else rights.get(parent_id, frozenset())
        if (own, above) not in shared:
            shared[own, above] = _rights_fields(own, above)
        items.append({"id": str(folder_id), "name": name, "parent_id": str(parent_id) if parent_id else None, **shared[own, above]})
    return JSONResponse(items, headers=cache_headers if etag else None)


@router.get("/folders/{folder_id}", response_model=FolderOut)
def get_folder(folder_id: uuid.UUID, principal: Annotated[Principal, Depends(get_principal)],
               db: Annotated[Session, Depends(get_db)]) -> FolderOut:
    """Détail d'un dossier visible et droits effectifs de l'appelant. Dossier interdit : 404."""
    folder, rights = _visible(db, principal, folder_id)
    return _out(folder, rights, _parent_rights(db, principal, folder))


@router.get("/folders/{folder_id}/move-impact", response_model=MoveImpactOut)
def get_move_impact(folder_id: uuid.UUID, source_id: uuid.UUID, principal: Annotated[Principal, Depends(get_principal)],
                    db: Annotated[Session, Depends(get_db)]) -> MoveImpactOut:
    """Effet d'un déplacement de médias de `source_id` vers ce dossier sur les accès des autres personnes
    (nombres seulement, aucun nom). Réservé à qui peut faire ce déplacement (Modification sur les deux)."""
    target, t_rights = _visible(db, principal, folder_id)
    source, s_rights = _visible(db, principal, source_id)
    if Right.EDIT not in t_rights or Right.EDIT not in s_rights:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "droit « Modification » requis sur les deux dossiers")
    return MoveImpactOut(**move_impact(db, source, target))


@router.post("/folders", response_model=FolderOut, status_code=status.HTTP_201_CREATED)
def create(body: FolderIn, principal: Annotated[Principal, Depends(get_session_principal)],
           db: Annotated[Session, Depends(get_db)]) -> FolderOut:
    """Crée un dossier (droit d'administration du dossier parent ; dossier racine : administrateurs). Nom déjà pris
    au même endroit : 409."""
    parent = None
    if body.parent_id is None:
        if not principal.user.is_admin:
            audit_event(db, "access_denied", user_id=str(principal.user.id), target_type="folder",
                        reason="admin_required_for_root")
            raise HTTPException(status.HTTP_403_FORBIDDEN, "seul un administrateur crée un dossier racine")
    else:
        parent, rights = _visible(db, principal, body.parent_id)
        if not can_create_child(rights):
            raise _deny_manage(db, principal, parent.id, "create_child_denied")
    if _sibling_conflict(db, body.name, body.parent_id):
        raise HTTPException(status.HTTP_409_CONFLICT, f"un dossier « {body.name} » existe déjà à cet endroit")
    folder = create_folder(db, body.name, parent)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "un dossier de ce nom existe déjà à cet endroit") from exc
    audit_event(db, "folder_created", user_id=str(principal.user.id), target_type="folder",
                target_id=str(folder.id), parent_id=str(body.parent_id) if body.parent_id else None)
    return _out(folder, effective_rights(db, principal, folder), effective_rights(db, principal, parent) if parent else None)


@router.post("/folders/ingest", response_model=FolderOut)
def ingest_folder_for_agent(principal: Annotated[Principal, Depends(require_scope("upload"))], db: Annotated[Session, Depends(get_db)]) -> FolderOut:
    """Dossier « INGEST » où l'agent d'ingest dépose, créé dans « Médias » s'il n'existe pas. Répéter l'appel rend le même dossier.
    Il faut le droit de dépôt. Un INGEST existant où l'on ne peut pas déposer donne 403 : jamais un second dossier."""
    def usable(rows: list[Folder]) -> Folder | None:
        return next((f for f in rows if Right.UPLOAD in effective_rights(db, principal, f)), None)

    rows, home = ingest_folder(db)
    folder = usable(rows)
    if folder is None and not any(f.parent_id == home.id for f in rows) and Right.UPLOAD in effective_rights(db, principal, home):
        folder = create_folder(db, INGEST_FOLDER_NAME, home)
        try:
            db.commit()
        except IntegrityError:                 # créé au même moment par un autre poste : on prend le sien
            db.rollback()
            folder = usable(ingest_folder(db)[0])
        else:
            audit_event(db, "folder_created", user_id=str(principal.user.id), target_type="folder", target_id=str(folder.id),
                        parent_id=str(home.id), token_id=str(principal.token.id) if principal.token else None)
    if folder is None:
        audit_event(db, "access_denied", user_id=str(principal.user.id), target_type="folder", reason="ingest_folder_denied")
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"droit de dépôt requis sur le dossier « {INGEST_FOLDER_NAME} »")
    parent = folder.parent
    return _out(folder, effective_rights(db, principal, folder), effective_rights(db, principal, parent) if parent else None)


@router.patch("/folders/{folder_id}", response_model=FolderOut)
def rename(folder_id: uuid.UUID, body: FolderRename, principal: Annotated[Principal, Depends(get_session_principal)],
           db: Annotated[Session, Depends(get_db)]) -> FolderOut:
    """Renomme un dossier (droit d'administration). Nom déjà pris au même endroit : 409."""
    folder, rights = _visible(db, principal, folder_id)
    parent_rights = _parent_rights(db, principal, folder)
    if not can_rename_or_delete(rights, parent_rights):
        raise _deny_manage(db, principal, folder.id, "rename_denied")
    if body.name == folder.name:
        return _out(folder, rights, parent_rights)
    if _sibling_conflict(db, body.name, folder.parent_id, exclude=folder.id):
        raise HTTPException(status.HTTP_409_CONFLICT, f"un dossier « {body.name} » existe déjà à cet endroit")
    old_name = folder.name
    folder.name = body.name
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "un dossier de ce nom existe déjà à cet endroit") from exc
    audit_event(db, "folder_renamed", user_id=str(principal.user.id), target_type="folder", target_id=str(folder.id),
                old_name=old_name, new_name=folder.name)
    return _out(folder, rights, parent_rights)


@router.delete("/folders/{folder_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete(folder_id: uuid.UUID, principal: Annotated[Principal, Depends(get_session_principal)],
           db: Annotated[Session, Depends(get_db)]) -> Response:
    """Supprime un dossier vide (droit d'administration). Dossier non vide, cible d'un stockage ou d'une source
    d'ingest : 409."""
    folder, rights = _visible(db, principal, folder_id)
    if not can_rename_or_delete(rights, _parent_rights(db, principal, folder)):
        raise _deny_manage(db, principal, folder.id, "delete_denied")
    # Compté sur tous les contenus, y compris ceux que la personne ne voit pas (exceptions « Interdit »).
    children = db.scalar(select(func.count()).where(Folder.parent_id == folder.id))
    assets = db.scalar(select(func.count()).where(Asset.folder_id == folder.id))
    if children or assets:
        parts = ([f"{children} sous-dossier(s)"] if children else []) + ([f"{assets} média(s)"] if assets else [])
        raise HTTPException(status.HTTP_409_CONFLICT, f"dossier non vide ({' et '.join(parts)}) : déplacez ou supprimez d'abord son contenu")
    if db.scalar(select(exists().where(Storage.folder_id == folder.id))):
        raise HTTPException(status.HTTP_409_CONFLICT, "dossier de destination d'un stockage SMB/NFS : changez d'abord le dossier du stockage")
    if db.scalar(select(exists().where(IngestSource.folder_id == folder.id))):
        raise HTTPException(status.HTTP_409_CONFLICT, "dossier cible d'une source d'ingest : changez d'abord le dossier de la source")
    db.delete(folder)  # grants et tokens limités à ce dossier : supprimés en cascade
    db.commit()
    audit_event(db, "folder_deleted", user_id=str(principal.user.id), target_type="folder", target_id=str(folder_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Grants ----------------------------------------------------------------------------------

@router.get("/folders/{folder_id}/grants", response_model=list[GrantOut])
def list_grants(folder_id: uuid.UUID, principal: Annotated[Principal, Depends(get_session_principal)],
                db: Annotated[Session, Depends(get_db)]) -> list[GrantOut]:
    """Grants explicites posés sur ce dossier (les droits hérités viennent des ancêtres)."""
    folder, rights = _visible(db, principal, folder_id)
    _require(db, principal, folder, rights, Right.ADMIN)
    rows = db.execute(select(FolderGrant, User.username, User.email).join(User, User.id == FolderGrant.user_id)
                      .where(FolderGrant.folder_id == folder.id).order_by(User.username))
    return [GrantOut(user_id=g.user_id, username=username, email=email, role=g.role, level=role_level(g.role),
                     updated_at=g.updated_at) for g, username, email in rows]


@router.put("/folders/{folder_id}/grants/{user_id}", response_model=GrantOut)
def set_grant(folder_id: uuid.UUID, user_id: uuid.UUID, body: GrantIn,
              principal: Annotated[Principal, Depends(get_session_principal)],
              db: Annotated[Session, Depends(get_db)]) -> GrantOut:
    """Crée ou remplace l'accès d'un utilisateur à ce dossier et, par héritage, à ses sous-dossiers.
    `level` : forbidden (Interdit), read_only (Lecture seule), modify (Modification) ; ou `role`.
    Interdit sur un sous-dossier crée une exception qui retire les droits hérités."""
    role = body.resolved_role
    folder, rights = _visible(db, principal, folder_id)
    _require(db, principal, folder, rights, Right.ADMIN)
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "utilisateur introuvable")
    grant = db.scalar(select(FolderGrant).where(FolderGrant.folder_id == folder.id, FolderGrant.user_id == user_id))
    old = grant.role.value if grant else None
    if grant is None:
        grant = FolderGrant(folder_id=folder.id, user_id=user_id, role=role, created_by=principal.user.id)
        db.add(grant)
    else:
        grant.role = role
    db.commit()
    audit_event(db, "grant_set", user_id=str(principal.user.id), target_type="folder", target_id=str(folder.id),
                grantee_id=str(user_id), old_role=old, new_role=role.value)
    return GrantOut(user_id=user_id, username=user.username, email=user.email, role=grant.role, level=role_level(grant.role), updated_at=grant.updated_at)


@router.delete("/folders/{folder_id}/grants/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_grant(folder_id: uuid.UUID, user_id: uuid.UUID,
                 principal: Annotated[Principal, Depends(get_session_principal)],
                 db: Annotated[Session, Depends(get_db)]) -> Response:
    """Supprime le grant explicite : l'utilisateur retrouve les droits hérités des ancêtres."""
    folder, rights = _visible(db, principal, folder_id)
    _require(db, principal, folder, rights, Right.ADMIN)
    grant = db.scalar(select(FolderGrant).where(FolderGrant.folder_id == folder.id, FolderGrant.user_id == user_id))
    if grant is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "aucun grant explicite pour cet utilisateur")
    old = grant.role.value
    db.delete(grant)
    db.commit()
    audit_event(db, "grant_removed", user_id=str(principal.user.id), target_type="folder", target_id=str(folder.id),
                grantee_id=str(user_id), old_role=old)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Accès des groupes -------------------------------------------------------------------------

def _group_grant_out(db: Session, g: GroupFolderGrant, name: str) -> GroupGrantFolderOut:
    members = db.scalar(select(func.count()).where(GroupMember.group_id == g.group_id)) or 0
    return GroupGrantFolderOut(group_id=g.group_id, group_name=name, members=members, role=g.role, level=role_level(g.role),
                               updated_at=g.updated_at)


@router.get("/folders/{folder_id}/group-grants", response_model=list[GroupGrantFolderOut])
def list_group_grants(folder_id: uuid.UUID, principal: Annotated[Principal, Depends(get_session_principal)],
                      db: Annotated[Session, Depends(get_db)]) -> list[GroupGrantFolderOut]:
    """Accès attribués à des groupes sur ce dossier (droit « Gestion » du dossier, comme les accès individuels)."""
    folder, rights = _visible(db, principal, folder_id)
    _require(db, principal, folder, rights, Right.ADMIN)
    rows = db.execute(select(GroupFolderGrant, Group.name).join(Group, Group.id == GroupFolderGrant.group_id)
                      .where(GroupFolderGrant.folder_id == folder.id).order_by(Group.name))
    return [_group_grant_out(db, g, name) for g, name in rows]


@router.put("/folders/{folder_id}/group-grants/{group_id}", response_model=GroupGrantFolderOut)
def set_group_grant(folder_id: uuid.UUID, group_id: uuid.UUID, body: GrantIn,
                    principal: Annotated[Principal, Depends(get_session_principal)],
                    db: Annotated[Session, Depends(get_db)]) -> GroupGrantFolderOut:
    """Crée ou remplace l'accès d'un groupe à ce dossier et à ses sous-dossiers : ses membres en héritent, en plus de
    leurs droits directs (le plus permissif s'applique ; un « Interdit » attribué directement à une personne prime).
    « Interdit » pour un groupe annule seulement ce que ce groupe donnait par héritage."""
    role = body.resolved_role
    folder, rights = _visible(db, principal, folder_id)
    _require(db, principal, folder, rights, Right.ADMIN)
    group = db.get(Group, group_id)
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "groupe introuvable")
    grant = db.scalar(select(GroupFolderGrant).where(GroupFolderGrant.folder_id == folder.id, GroupFolderGrant.group_id == group_id))
    old = grant.role.value if grant else None
    if grant is None:
        grant = GroupFolderGrant(folder_id=folder.id, group_id=group_id, role=role, created_by=principal.user.id)
        db.add(grant)
    else:
        grant.role = role
    db.commit()
    audit_event(db, "group_grant_set", user_id=str(principal.user.id), target_type="folder", target_id=str(folder.id),
                group_id=str(group_id), old_role=old, new_role=role.value)
    return _group_grant_out(db, grant, group.name)


@router.delete("/folders/{folder_id}/group-grants/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_group_grant(folder_id: uuid.UUID, group_id: uuid.UUID,
                       principal: Annotated[Principal, Depends(get_session_principal)],
                       db: Annotated[Session, Depends(get_db)]) -> Response:
    """Retire l'accès du groupe sur ce dossier : ses membres retrouvent ce que le groupe donne sur les dossiers
    parents (ou rien), plus leurs autres droits."""
    folder, rights = _visible(db, principal, folder_id)
    _require(db, principal, folder, rights, Right.ADMIN)
    grant = db.scalar(select(GroupFolderGrant).where(GroupFolderGrant.folder_id == folder.id, GroupFolderGrant.group_id == group_id))
    if grant is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "aucun accès attribué à ce groupe sur ce dossier")
    old = grant.role.value
    db.delete(grant)
    db.commit()
    audit_event(db, "group_grant_removed", user_id=str(principal.user.id), target_type="folder", target_id=str(folder.id),
                group_id=str(group_id), old_role=old)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Audit -----------------------------------------------------------------------------------

@router.get("/audit/retention")
def audit_retention(_: Annotated[Principal, Depends(require_capability("audit.view"))]) -> dict:
    """Durée de conservation du journal d'audit (AUDIT_RETENTION_DAYS ; 0 : sans limite), en base et dans Loki."""
    from mam.config import get_settings
    return {"days": get_settings().audit_retention_days}


@router.get("/audit", response_model=list[AuditOut])
def list_audit(_: Annotated[Principal, Depends(require_capability("audit.view"))], db: Annotated[Session, Depends(get_db)],
               action: str | None = None, outcome: str | None = None, actor_user_id: uuid.UUID | None = None,
               target_id: str | None = None, before_id: int | None = None,
               limit: Annotated[int, Query(ge=1, le=500)] = 100) -> list[AuditOut]:
    """Journal d'audit, du plus récent au plus ancien. Pagination : `before_id` = plus petit id reçu."""
    query = select(AuditEvent)
    for column, value in ((AuditEvent.action, action), (AuditEvent.outcome, outcome),
                          (AuditEvent.actor_user_id, actor_user_id), (AuditEvent.target_id, target_id)):
        if value is not None:
            query = query.where(column == value)
    if before_id is not None:
        query = query.where(AuditEvent.id < before_id)
    events = [AuditOut.model_validate(e, from_attributes=True) for e in db.scalars(query.order_by(AuditEvent.id.desc()).limit(limit))]
    # Noms lisibles des comptes et des groupes seulement : ceux des médias et des dossiers dépendent des droits sur les dossiers.
    ids = {"user": {str(e.actor_user_id) for e in events if e.actor_user_id}, "group": set()}
    for e in events:
        if e.target_type in ids and e.target_id:
            ids[e.target_type].add(e.target_id)
    names = {kind: _names(db, column, model, ids[kind]) for kind, model, column in (("user", User, User.username), ("group", Group, Group.name))}
    for e in events:
        e.actor_name = names["user"].get(str(e.actor_user_id))
        e.target_name = names.get(e.target_type, {}).get(e.target_id)
    return events


def _names(db: Session, column, model, ids: set[str]) -> dict[str, str]:
    found = []
    for i in ids:
        try:
            found.append(uuid.UUID(i))
        except ValueError:
            continue
    return {str(i): name for i, name in db.execute(select(model.id, column).where(model.id.in_(found)))} if found else {}
