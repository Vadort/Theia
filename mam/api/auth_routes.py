"""Routes d'authentification (/auth) et d'administration des utilisateurs (/users)."""
import uuid
from datetime import datetime
from typing import Annotated

import redis
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam.api.deps import (audit_event, client_ip, get_db, get_login_limiter, get_principal,
                          get_session_principal, require_admin)
from mam.auth import (LoginLimiter, Principal, TooManyAttempts, authenticate, check_password_policy,
                      create_session, hash_password, normalize_email, revoke_sessions, utcnow, verify_password)
from mam.config import get_settings
from mam.models import User, UserSession

router = APIRouter()


def _email(value: str) -> str:
    value = normalize_email(value)
    local, _, domain = value.partition("@")
    if not local or "." not in domain or len(value) > 254 or " " in value:
        raise ValueError("adresse e-mail invalide")
    return value


class LoginIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=1024)


class LoginOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    email: str
    is_active: bool
    is_admin: bool
    last_login_at: datetime | None
    created_at: datetime


class SessionOut(BaseModel):
    id: uuid.UUID
    created_at: datetime
    expires_at: datetime
    last_seen_at: datetime
    ip: str | None
    user_agent: str | None
    current: bool


class PasswordChangeIn(BaseModel):
    current_password: str = Field(max_length=1024)
    new_password: str = Field(max_length=1024)


class UserCreateIn(BaseModel):
    email: str
    password: str = Field(max_length=1024)
    is_admin: bool = False

    @field_validator("email")
    @classmethod
    def _valid_email(cls, value: str) -> str:
        return _email(value)


class UserUpdateIn(BaseModel):
    is_active: bool | None = None
    is_admin: bool | None = None
    password: str | None = Field(default=None, max_length=1024)


def _policy(password: str) -> None:
    try:
        check_password_policy(password, get_settings().password_min_length)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


# --- /auth -----------------------------------------------------------------------------------

@router.post("/auth/login", response_model=LoginOut)
def login(body: LoginIn, request: Request, db: Annotated[Session, Depends(get_db)],
          limiter: Annotated[LoginLimiter, Depends(get_login_limiter)]) -> LoginOut:
    ip = client_ip(request)
    try:
        limiter.check(body.email, ip)
    except redis.RedisError as exc:
        # Sans compteur de tentatives, on refuse plutôt que d'ouvrir la porte au bourrage d'identifiants.
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "connexion temporairement indisponible") from exc
    except TooManyAttempts as exc:
        audit_event(db, "login_blocked", ip=ip)
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "trop de tentatives, réessayer plus tard",
                            headers={"Retry-After": str(exc.retry_after)}) from exc
    user = authenticate(db, body.email, body.password)
    if user is None:
        limiter.failure(body.email, ip)
        audit_event(db, "login_failed", ip=ip)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "identifiants invalides")
    limiter.success(body.email, ip)
    token, session = create_session(db, user, get_settings().session_ttl_seconds, ip,
                                    request.headers.get("user-agent"))
    audit_event(db, "login", user_id=str(user.id), session_id=str(session.id), ip=ip)
    return LoginOut(access_token=token, expires_at=session.expires_at)


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(principal: Annotated[Principal, Depends(get_session_principal)], db: Annotated[Session, Depends(get_db)]) -> Response:
    session = db.get(UserSession, principal.session.id)
    session.revoked_at = utcnow()
    db.commit()
    audit_event(db, "logout", user_id=str(principal.user.id), session_id=str(session.id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/auth/me", response_model=UserOut)
def me(principal: Annotated[Principal, Depends(get_principal)]) -> User:
    return principal.user


@router.get("/auth/sessions", response_model=list[SessionOut])
def my_sessions(principal: Annotated[Principal, Depends(get_session_principal)],
                db: Annotated[Session, Depends(get_db)]) -> list[SessionOut]:
    now = utcnow()
    rows = db.scalars(select(UserSession).where(
        UserSession.user_id == principal.user.id, UserSession.revoked_at.is_(None),
        UserSession.expires_at > now).order_by(UserSession.created_at.desc()))
    return [SessionOut(id=s.id, created_at=s.created_at, expires_at=s.expires_at, last_seen_at=s.last_seen_at,
                       ip=s.ip, user_agent=s.user_agent, current=s.id == principal.session.id) for s in rows]


@router.delete("/auth/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_my_session(session_id: uuid.UUID, principal: Annotated[Principal, Depends(get_session_principal)],
                      db: Annotated[Session, Depends(get_db)]) -> Response:
    session = db.get(UserSession, session_id)
    if session is None or session.user_id != principal.user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "session introuvable")
    if session.revoked_at is None:
        session.revoked_at = utcnow()
        db.commit()
        audit_event(db, "session_revoked", user_id=str(principal.user.id), session_id=str(session_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/auth/password", status_code=status.HTTP_204_NO_CONTENT)
def change_password(body: PasswordChangeIn, principal: Annotated[Principal, Depends(get_session_principal)],
                    db: Annotated[Session, Depends(get_db)]) -> Response:
    user = db.get(User, principal.user.id)
    if not verify_password(body.current_password, user.password_hash):
        audit_event(db, "password_change_failed", user_id=str(user.id))
        raise HTTPException(status.HTTP_403_FORBIDDEN, "mot de passe actuel incorrect")
    _policy(body.new_password)
    user.password_hash = hash_password(body.new_password)
    revoke_sessions(db, user.id, except_id=principal.session.id)  # les autres appareils sont déconnectés
    db.commit()
    audit_event(db, "password_changed", user_id=str(user.id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- /users (administrateurs) ------------------------------------------------------------------

@router.get("/users", response_model=list[UserOut])
def list_users(_: Annotated[Principal, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]) -> list[User]:
    return list(db.scalars(select(User).order_by(User.email)))


@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def create_user(body: UserCreateIn, admin: Annotated[Principal, Depends(require_admin)],
                db: Annotated[Session, Depends(get_db)]) -> User:
    _policy(body.password)
    user = User(email=body.email, password_hash=hash_password(body.password), is_admin=body.is_admin,
                is_active=True)
    db.add(user)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "un utilisateur existe déjà avec cet e-mail") from exc
    audit_event(db, "user_created", user_id=str(admin.user.id), target_type="user", target_id=str(user.id),
                is_admin=user.is_admin)
    return user


@router.patch("/users/{user_id}", response_model=UserOut)
def update_user(user_id: uuid.UUID, body: UserUpdateIn, admin: Annotated[Principal, Depends(require_admin)],
                db: Annotated[Session, Depends(get_db)]) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "utilisateur introuvable")
    if user.id == admin.user.id and (body.is_active is False or body.is_admin is False):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "impossible de se désactiver ou de se retirer les droits")
    changes = body.model_dump(exclude_none=True, exclude={"password"})
    for field, value in changes.items():
        setattr(user, field, value)
    if body.password is not None:
        _policy(body.password)
        user.password_hash = hash_password(body.password)
        changes["password"] = "reset"
    if body.is_active is False or body.password is not None:
        revoke_sessions(db, user.id)
    db.commit()
    audit_event(db, "user_updated", user_id=str(admin.user.id), target_type="user", target_id=str(user.id),
                changes=sorted(changes))
    return user
