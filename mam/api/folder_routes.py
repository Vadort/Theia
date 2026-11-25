"""Dossiers, droits par dossier (grants) et consultation de l'audit.

- Un dossier sans aucun droit est invisible : 404 (on ne révèle pas son existence).
- Visible mais droit insuffisant : 403, audité (`access_denied`).
- Créer, renommer, supprimer un dossier et gérer ses grants exige le droit `admin` sur le dossier
  (rôle `manager` hérité ou `is_admin`) et une session de connexion (pas un token).
"""
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import exists, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam.api.deps import audit_event, get_db, get_principal, get_session_principal, require_admin
from mam.auth import Principal
from mam.models import Asset, AuditEvent, Folder, FolderGrant, FolderRole, User, IngestSource
from mam.permissions import (LEVEL_ROLES, AccessLevel, Right, access_level, create_folder, effective_rights,
                             folder_rights_map, role_level)

router = APIRouter(tags=["dossiers"])


def _clean_name(value: str) -> str:
    value = value.strip()
    if not value or len(value) > 255 or any(ord(c) < 32 for c in value):
        raise ValueError("nom de dossier invalide")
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
    email: str
    role: FolderRole
    level: AccessLevel | None = Field(description="niveau correspondant ; null pour un rôle avancé (contributor, manager)")
    updated_at: datetime


class AuditOut(BaseModel):
    id: int
    created_at: datetime
    action: str
    outcome: str
    actor_user_id: uuid.UUID | None
    actor_token_id: uuid.UUID | None
    ip: str | None
    target_type: str | None
    target_id: str | None
    details: dict | None


def _out(folder: Folder, rights) -> FolderOut:
    return FolderOut(id=folder.id, name=folder.name, parent_id=folder.parent_id,
                     rights=sorted(r.value for r in rights), access=access_level(rights))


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

@router.get("/folders", response_model=list[FolderOut])
def list_folders(principal: Annotated[Principal, Depends(get_principal)],
                 db: Annotated[Session, Depends(get_db)]) -> list[FolderOut]:
    """Dossiers sur lesquels le principal a au moins un droit, avec ses droits effectifs."""
    rights = folder_rights_map(db, principal)
    if not rights:
        return []
    folders = db.scalars(select(Folder).where(Folder.id.in_(list(rights))).order_by(Folder.path))
    return [_out(f, rights[f.id]) for f in folders]


@router.get("/folders/{folder_id}", response_model=FolderOut)
def get_folder(folder_id: uuid.UUID, principal: Annotated[Principal, Depends(get_principal)],
               db: Annotated[Session, Depends(get_db)]) -> FolderOut:
    return _out(*_visible(db, principal, folder_id))


@router.post("/folders", response_model=FolderOut, status_code=status.HTTP_201_CREATED)
def create(body: FolderIn, principal: Annotated[Principal, Depends(get_session_principal)],
           db: Annotated[Session, Depends(get_db)]) -> FolderOut:
    parent = None
    if body.parent_id is None:
        if not principal.user.is_admin:
            audit_event(db, "access_denied", user_id=str(principal.user.id), target_type="folder",
                        reason="admin_required_for_root")
            raise HTTPException(status.HTTP_403_FORBIDDEN, "seul un administrateur crée un dossier racine")
    else:
        parent, rights = _visible(db, principal, body.parent_id)
        _require(db, principal, parent, rights, Right.ADMIN)
    folder = create_folder(db, body.name, parent)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "un dossier de ce nom existe déjà à cet endroit") from exc
    audit_event(db, "folder_created", user_id=str(principal.user.id), target_type="folder",
                target_id=str(folder.id), parent_id=str(body.parent_id) if body.parent_id else None)
    return _out(folder, effective_rights(db, principal, folder))


@router.patch("/folders/{folder_id}", response_model=FolderOut)
def rename(folder_id: uuid.UUID, body: FolderRename, principal: Annotated[Principal, Depends(get_session_principal)],
           db: Annotated[Session, Depends(get_db)]) -> FolderOut:
    folder, rights = _visible(db, principal, folder_id)
    _require(db, principal, folder, rights, Right.ADMIN)
    folder.name = body.name
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "un dossier de ce nom existe déjà à cet endroit") from exc
    audit_event(db, "folder_renamed", user_id=str(principal.user.id), target_type="folder", target_id=str(folder.id))
    return _out(folder, rights)


@router.delete("/folders/{folder_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete(folder_id: uuid.UUID, principal: Annotated[Principal, Depends(get_session_principal)],
           db: Annotated[Session, Depends(get_db)]) -> Response:
    folder, rights = _visible(db, principal, folder_id)
    _require(db, principal, folder, rights, Right.ADMIN)
    if db.scalar(select(exists().where(Folder.parent_id == folder.id))) or \
            db.scalar(select(exists().where(Asset.folder_id == folder.id))):
        raise HTTPException(status.HTTP_409_CONFLICT, "dossier non vide (sous-dossiers ou assets)")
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
    rows = db.execute(select(FolderGrant, User.email).join(User, User.id == FolderGrant.user_id)
                      .where(FolderGrant.folder_id == folder.id).order_by(User.email))
    return [GrantOut(user_id=g.user_id, email=email, role=g.role, level=role_level(g.role), updated_at=g.updated_at)
            for g, email in rows]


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
    return GrantOut(user_id=user_id, email=user.email, role=grant.role, level=role_level(grant.role), updated_at=grant.updated_at)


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


# --- Audit -----------------------------------------------------------------------------------

@router.get("/audit", response_model=list[AuditOut])
def list_audit(_: Annotated[Principal, Depends(require_admin)], db: Annotated[Session, Depends(get_db)],
               action: str | None = None, outcome: str | None = None, actor_user_id: uuid.UUID | None = None,
               target_id: str | None = None, before_id: int | None = None,
               limit: Annotated[int, Query(ge=1, le=500)] = 100) -> list[AuditEvent]:
    """Journal d'audit, du plus récent au plus ancien. Pagination : `before_id` = plus petit id reçu."""
    query = select(AuditEvent)
    for column, value in ((AuditEvent.action, action), (AuditEvent.outcome, outcome),
                          (AuditEvent.actor_user_id, actor_user_id), (AuditEvent.target_id, target_id)):
        if value is not None:
            query = query.where(column == value)
    if before_id is not None:
        query = query.where(AuditEvent.id < before_id)
    return list(db.scalars(query.order_by(AuditEvent.id.desc()).limit(limit)))
