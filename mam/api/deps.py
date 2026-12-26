"""Dépendances FastAPI partagées : base de données, authentification."""
import logging
import uuid
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from mam.api.openapi import bearer_scheme
from mam.auth import API_TOKEN_PREFIX, LoginLimiter, Principal, resolve_api_token, resolve_session
from mam.config import get_settings
from mam.db import get_session
from mam.models import AuditEvent
from mam.queue import get_queue

audit = logging.getLogger("mam.audit")


async def get_db() -> AsyncIterator[Session]:
    """Session de la requête. Asynchrone : ouverture et fermeture dans la boucle d'événements, sans attendre une place
    du pool de threads (une fermeture en attente de fil gardait sa connexion PostgreSQL : interblocage sous charge,
    scripts/loadtest/RESULTS-campagne.md)."""
    session = get_session()
    try:
        yield session
    finally:
        session.close()


def get_login_limiter() -> LoginLimiter:
    s = get_settings()
    return LoginLimiter(get_queue().r, s.login_max_failures_account, s.login_max_failures_ip, s.login_window_seconds)


def client_ip(request: Request) -> str:
    # Adresse de la connexion. Derrière un proxy, configurer uvicorn --proxy-headers / --forwarded-allow-ips.
    return request.client.host if request.client else "unknown"


DENIED_ACTIONS = {"access_denied", "login_failed", "login_blocked", "password_change_failed"}
_COLUMNS = {"user_id": "actor_user_id", "token_id": "actor_token_id", "ip": "ip"}


def audit_event(db: Session, action: str, *, target_type: str | None = None, target_id: str | None = None,
                **fields) -> None:
    """Journal d'audit : ligne de log `event=audit` + ligne `audit_events` en base.

    À appeler hors transaction métier en cours (après commit, ou avant toute écriture) : l'événement
    est validé immédiatement. Ne jamais y passer de secret (mot de passe, jeton, token, e-mail).
    """
    fields = {k: v for k, v in fields.items() if v is not None}
    outcome = "denied" if action in DENIED_ACTIONS else "success"
    audit.info(action, extra={"event": "audit", "action": action, "outcome": outcome,
                              "target_type": target_type, "target_id": target_id, **fields})
    columns = {col: fields.pop(key) for key, col in _COLUMNS.items() if key in fields}
    for col in ("actor_user_id", "actor_token_id"):
        if col in columns:
            columns[col] = uuid.UUID(str(columns[col]))
    try:
        db.add(AuditEvent(action=action, outcome=outcome, target_type=target_type, target_id=target_id,
                          details=fields or None, **columns))
        db.commit()
    except Exception:
        # L'audit ne doit pas masquer l'erreur d'origine ; la ligne de log reste la trace minimale.
        db.rollback()
        audit.exception("échec d'écriture de l'audit en base", extra={"event": "audit_error", "action": action})


_UNAUTHORIZED = HTTPException(status.HTTP_401_UNAUTHORIZED, "authentification requise",
                              headers={"WWW-Authenticate": "Bearer"})


# Tant que le mot de passe fixé par un administrateur n'est pas changé, seules ces routes répondent
# (session ou token : contrôle côté API, l'interface ne fait que rediriger).
PASSWORD_CHANGE_PATHS = frozenset({"/auth/me", "/auth/password", "/auth/logout"})
# De même tant que la double authentification imposée n'est pas activée (mam.mfa).
MFA_SETUP_PATHS = PASSWORD_CHANGE_PATHS | {"/auth/totp", "/auth/totp/setup", "/auth/totp/confirm"}
MFA_SETUP_REQUIRED = "double authentification à activer avant toute autre action"
PASSWORD_CHANGE_REQUIRED = "changement de mot de passe requis avant toute autre action"


def get_principal(request: Request, db: Annotated[Session, Depends(get_db)],
                  _bearer: Annotated[HTTPAuthorizationCredentials | None, Security(bearer_scheme)] = None) -> Principal:
    # `_bearer` : déclare le schéma d'authentification dans OpenAPI (aucune erreur automatique) ; l'en-tête est lu
    # ci-dessous, comme avant.
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise _UNAUTHORIZED
    token = token.strip()
    if token.startswith(API_TOKEN_PREFIX):
        principal = resolve_api_token(db, token)
    else:
        principal = resolve_session(db, token, get_settings().session_idle_seconds)
    if principal is None:
        raise _UNAUTHORIZED
    if principal.user.must_change_password and request.url.path not in PASSWORD_CHANGE_PATHS:
        audit_event(db, "access_denied", user_id=str(principal.user.id), reason="password_change_required")
        raise HTTPException(status.HTTP_403_FORBIDDEN, PASSWORD_CHANGE_REQUIRED)
    if principal.session is not None and principal.session.mfa_pending and request.url.path not in MFA_SETUP_PATHS:
        audit_event(db, "access_denied", user_id=str(principal.user.id), reason="two_factor_required")
        raise HTTPException(status.HTTP_403_FORBIDDEN, MFA_SETUP_REQUIRED)
    return principal


def get_session_principal(principal: Annotated[Principal, Security(get_principal, scopes=["session"])],
                          db: Annotated[Session, Depends(get_db)]) -> Principal:
    """Routes de gestion du compte (sessions, mot de passe, tokens, administration) : session exigée,
    un token d'API ne peut pas s'en servir pour étendre ses propres droits."""
    if principal.is_token:
        audit_event(db, "access_denied", user_id=str(principal.user.id), token_id=str(principal.token.id),
                    reason="session_required")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "session de connexion requise (token d'API refusé)")
    return principal


def require_scope(scope: str):
    """Dépendance : le principal doit avoir la permission `scope` (toujours vraie pour une session)."""
    def dependency(principal: Annotated[Principal, Security(get_principal, scopes=[scope])],
                   db: Annotated[Session, Depends(get_db)]) -> Principal:
        if not principal.has_scope(scope):
            audit_event(db, "access_denied", user_id=str(principal.user.id), token_id=str(principal.token.id),
                        reason="scope_missing", scope=scope)
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"permission « {scope} » absente du token")
        return principal
    return dependency


def require_user_admin(principal: Annotated[Principal, Security(get_principal, scopes=["users"])],
                       db: Annotated[Session, Depends(get_db)]) -> Principal:
    """Gestion des comptes : droit « Utilisateurs : gérer les comptes » (administrateurs : toujours), avec une session
    ou un token d'API muni de la permission « users » (droit vérifié à chaque appel : un compte qui le perd perd ce
    pouvoir). Les garde-fous contre l'élévation de privilège sont dans mam.api.capability_routes.guard_target."""
    if principal.is_token and not principal.has_scope("users"):
        audit_event(db, "access_denied", user_id=str(principal.user.id), token_id=str(principal.token.id),
                    reason="scope_missing", scope="users")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "permission « users » absente du token")
    from mam.permissions import effective_capabilities
    if "users.manage" not in effective_capabilities(db, principal.user):
        audit_event(db, "access_denied", user_id=str(principal.user.id), reason="capability_missing",
                    capability="users.manage", token_id=str(principal.token.id) if principal.is_token else None)
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"droit « {_capability_label('users.manage')} » requis")
    return principal


def not_archived(asset) -> None:
    """409 si l'original a été retiré de Theia par la brique « Archiver » (archive distante)."""
    from mam.storage_refs import archived_reason
    if reason := archived_reason(asset):
        raise HTTPException(status.HTTP_409_CONFLICT, reason)


def has_capability(db: Session, principal: Principal, capability: str) -> bool:
    """Le compte a-t-il ce droit (mam.capabilities) ? Avec un token, seuls les droits d'action passent (outils :
    session requise), toujours dans la limite des permissions du token, vérifiées à part (require_scope)."""
    from mam.capabilities import TOKEN_KEYS
    from mam.permissions import effective_capabilities
    if principal.is_token and capability not in TOKEN_KEYS:
        return False
    if not principal.capabilities_cache:
        principal.capabilities_cache.append(effective_capabilities(db, principal.user))
    return capability in principal.capabilities_cache[0]


def check_capability(db: Session, principal: Principal, capability: str) -> None:
    """403 audité si le droit manque (contrôles combinés au droit du dossier, dans le corps des routes)."""
    if not has_capability(db, principal, capability):
        audit_event(db, "access_denied", user_id=str(principal.user.id), reason="capability_missing",
                    capability=capability, token_id=str(principal.token.id) if principal.is_token else None)
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"droit « {_capability_label(capability)} » requis")


def _capability_label(key: str) -> str:
    from mam.capabilities import CATALOG
    c = next((c for c in CATALOG if c.key == key), None)
    return f"{c.category} : {c.label}" if c else key


def require_capability(capability: str):
    """Dépendance : le compte doit avoir ce droit. Outils : session requise (comme require_admin) ; actions sur les
    médias : session ou token. Administrateur global : toujours accepté (avec une session)."""
    from mam.capabilities import TOKEN_KEYS
    getter = get_principal if capability in TOKEN_KEYS else get_session_principal

    def dependency(principal: Annotated[Principal, Security(getter, scopes=[capability])],
                   db: Annotated[Session, Depends(get_db)]) -> Principal:
        check_capability(db, principal, capability)
        return principal
    return dependency


def require_any_capability(*capabilities: str):
    """Dépendance (session) : au moins un de ces droits ; refus audité sur le premier, le plus précis."""
    def dependency(principal: Annotated[Principal, Security(get_session_principal, scopes=[capabilities[0]])],
                   db: Annotated[Session, Depends(get_db)]) -> Principal:
        if not any(has_capability(db, principal, c) for c in capabilities):
            check_capability(db, principal, capabilities[0])
        return principal
    return dependency


def require_admin(principal: Annotated[Principal, Security(get_session_principal, scopes=["admin"])],
                  db: Annotated[Session, Depends(get_db)]) -> Principal:
    if not principal.user.is_admin:
        audit_event(db, "access_denied", user_id=str(principal.user.id), reason="admin_required")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "droits administrateur requis")
    return principal
