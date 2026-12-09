"""Tokens d'API personnels (/tokens). Gestion réservée aux sessions de connexion."""
import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from mam.api.deps import audit_event, get_db, get_session_principal
from mam.auth import Principal, create_api_token, utcnow
from mam.config import get_settings
from mam.models import ApiToken, Folder
from mam.permissions import effective_capabilities, effective_rights

router = APIRouter(prefix="/tokens", tags=["tokens"])
Scope = Literal["read", "upload", "edit", "delete", "users"]  # = mam.auth.SCOPES ; « users » : administrateurs


class TokenCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    scopes: list[Scope] = Field(min_length=1)
    expires_in_days: int = Field(ge=1, description="obligatoire ; maximum API_TOKEN_MAX_DAYS (365 jours au plus)")
    root_folder_id: uuid.UUID | None = Field(default=None, description="limite le token à ce sous-arbre")


class TokenOut(BaseModel):
    id: uuid.UUID
    name: str
    prefix: str
    scopes: list[str]
    created_at: datetime
    expires_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None
    root_folder_id: uuid.UUID | None


class TokenPolicyOut(BaseModel):
    max_days: int = Field(description="validité maximale d'un token, en jours (API_TOKEN_MAX_DAYS ; 365 au plus)")
    max_active: int = Field(description="tokens actifs au plus par utilisateur (API_TOKEN_MAX_PER_USER)")


class TokenCreatedOut(TokenOut):
    token: str = Field(description="valeur du token : affichée une seule fois, non récupérable ensuite")


def _out(t: ApiToken) -> dict:
    return dict(id=t.id, name=t.name, prefix=t.token_prefix, scopes=t.scopes, created_at=t.created_at,
                expires_at=t.expires_at, last_used_at=t.last_used_at, revoked_at=t.revoked_at,
                root_folder_id=t.root_folder_id)


@router.get("/policy", response_model=TokenPolicyOut)
def token_policy(principal: Annotated[Principal, Depends(get_session_principal)]) -> TokenPolicyOut:
    """Limites appliquées à la création des tokens (affichées dans « Mon compte »)."""
    s = get_settings()
    return TokenPolicyOut(max_days=s.api_token_max_days, max_active=s.api_token_max_per_user)


@router.post("", response_model=TokenCreatedOut, status_code=status.HTTP_201_CREATED)
def create_token(body: TokenCreateIn, principal: Annotated[Principal, Depends(get_session_principal)],
                 db: Annotated[Session, Depends(get_db)]) -> TokenCreatedOut:
    """Crée un token d'API : sa valeur n'est renvoyée **qu'une seule fois**. Expiration obligatoire, permissions
    limitées, sous-arbre de dossiers facultatif."""
    settings = get_settings()
    if "users" in body.scopes and "users.manage" not in effective_capabilities(db, principal.user):
        audit_event(db, "access_denied", user_id=str(principal.user.id), reason="capability_missing", scope="users")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "permission « users » : droit « Utilisateurs : gérer les "
                                                       "comptes » requis")
    if body.expires_in_days > settings.api_token_max_days:
        raise HTTPException(422, f"expiration maximale : {settings.api_token_max_days} jours")
    active = db.scalar(select(func.count()).select_from(ApiToken).where(
        ApiToken.user_id == principal.user.id, ApiToken.revoked_at.is_(None), ApiToken.expires_at > utcnow()))
    if active >= settings.api_token_max_per_user:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"limite de {settings.api_token_max_per_user} tokens actifs atteinte ; en révoquer un")
    if body.root_folder_id is not None:
        folder = db.get(Folder, body.root_folder_id)
        if folder is None or not effective_rights(db, principal, folder):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "dossier introuvable")
    token, record = create_api_token(db, principal.user, body.name, list(body.scopes), body.expires_in_days,
                                     body.root_folder_id)
    audit_event(db, "token_created", user_id=str(principal.user.id), target_type="token", target_id=str(record.id),
                scopes=record.scopes, root_folder_id=str(record.root_folder_id) if record.root_folder_id else None,
                expires_at=record.expires_at.isoformat())
    return TokenCreatedOut(token=token, **_out(record))


@router.get("", response_model=list[TokenOut])
def list_tokens(principal: Annotated[Principal, Depends(get_session_principal)],
                db: Annotated[Session, Depends(get_db)]) -> list[dict]:
    """Tokens d'API du compte (préfixe, permissions, expiration, dernière utilisation, révocation) ; jamais leur
    valeur."""
    rows = db.scalars(select(ApiToken).where(ApiToken.user_id == principal.user.id)
                      .order_by(ApiToken.created_at.desc()))
    return [_out(t) for t in rows]


@router.delete("/{token_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_token(token_id: uuid.UUID, principal: Annotated[Principal, Depends(get_session_principal)],
                 db: Annotated[Session, Depends(get_db)]) -> Response:
    """Le propriétaire révoque son token ; un administrateur peut révoquer n'importe quel token
    (identifiant visible dans le journal d'audit)."""
    record = db.get(ApiToken, token_id)
    if record is None or (record.user_id != principal.user.id and not principal.user.is_admin):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "token introuvable")
    if record.revoked_at is None:
        record.revoked_at = utcnow()
        db.commit()
        audit_event(db, "token_revoked", user_id=str(principal.user.id), target_type="token",
                    target_id=str(record.id), owner_id=str(record.user_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)
