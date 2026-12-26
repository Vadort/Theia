"""Routes d'authentification (/auth), de configuration initiale (/setup) et d'administration des utilisateurs (/users)."""
import uuid
from datetime import datetime
from typing import Annotated

import redis
from fastapi import APIRouter, Depends, HTTPException, Request, Response, Security, status
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import delete, exists, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam.api.bulk import BulkIdsIn, BulkResultOut, run_bulk
from mam.api.deps import (audit_event, client_ip, get_db, get_login_limiter, get_principal,
                          get_session_principal, has_capability, require_admin, require_capability, require_user_admin)
from mam.auth import (setup_code, setup_code_matches, LoginLimiter, Principal, TooManyAttempts, authenticate, check_password_policy,
                      close_previous_sessions, create_session, find_user, hash_password, revoke_sessions, utcnow, validate_email,
                      validate_username, verify_password)
from mam.config import get_settings
from mam.models import ApiToken, Asset, AssetVersion, AssetView, FolderGrant, Group, GroupMember, User, UserSession

router = APIRouter(tags=["auth"])
users_router = APIRouter(tags=["utilisateurs"])


USERNAME_DOC = ("identifiant de connexion : 2 à 64 caractères (lettres sans accent, chiffres, . _ - @), commençant par "
                "une lettre ou un chiffre, enregistré en minuscules, unique ; « @ » accepté mais jamais exigé")
EMAIL_DOC = "adresse e-mail facultative (contact), unique si renseignée ; n'est pas l'identifiant"


class Identity(BaseModel):
    """Identifiant obligatoire, e-mail facultatif. Compatibilité : sans `username`, l'e-mail fourni sert
    d'identifiant (ancien comportement)."""
    username: str | None = Field(None, max_length=254, description=USERNAME_DOC)
    email: str | None = Field(None, max_length=254, description=EMAIL_DOC)

    @field_validator("email")
    @classmethod
    def _valid_email(cls, value: str | None) -> str | None:
        return validate_email(value) if value not in (None, "") else None

    @model_validator(mode="after")
    def _username(self):
        if self.username in (None, "") and not self.email:
            raise ValueError("identifiant (username) obligatoire")
        self.username = validate_username(self.username if self.username not in (None, "") else self.email)
        return self


class LoginIn(BaseModel):
    username: str | None = Field(None, max_length=254, description="identifiant, ou adresse e-mail du compte")
    email: str | None = Field(None, max_length=254, description="ancien nom du champ : accepté comme identifiant")
    password: str = Field(max_length=1024)
    code: str | None = Field(None, max_length=40, description="code à 6 chiffres ou code de secours, si la double authentification est active")

    @model_validator(mode="after")
    def _one(self):
        if not (self.username or self.email):
            raise ValueError("identifiant (username) obligatoire")
        return self

    @property
    def identifier(self) -> str:
        return self.username or self.email or ""


class LoginOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime


class GroupRef(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    name: str


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    username: str = Field(description="identifiant de connexion")
    email: str | None = Field(description="adresse e-mail facultative")
    is_active: bool
    is_admin: bool
    must_change_password: bool
    last_login_at: datetime | None
    created_at: datetime
    groups: list[GroupRef] = Field(default_factory=list, description="groupes du compte (droits hérités : GET /users/{id}/access)")
    totp_enabled: bool = Field(False, description="double authentification active")
    auth_source: str = Field("local", description="origine du compte : « local » (mot de passe Theia), « oidc » (connexion "
                                                  "d'entreprise) ou « ldap » "
                                                  "(synchronisé depuis l'annuaire AD/LDAP, mot de passe vérifié par "
                                                  "l'annuaire)")
    ldap_missing_since: datetime | None = Field(None, description="compte de l'annuaire absent de la dernière "
                                                                  "synchronisation depuis cette date")
    ldap_disabled: bool = Field(False, description="désactivé par la synchronisation (absent de l'annuaire)")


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


class UserCreateIn(Identity):
    password: str = Field(max_length=1024, description="mot de passe initial (politique : PASSWORD_MIN_LENGTH) ; "
                                                       "à changer par la personne à sa première connexion")
    is_admin: bool = Field(False, description="administrateur global ; refusé avec un token d'API (session requise)")
    group_ids: list[uuid.UUID] = Field(default_factory=list, max_length=100,
                                       description="groupes à rejoindre dès la création (accès hérités)")


class SetupStatusOut(BaseModel):
    needs_setup: bool


class SetupIn(Identity):
    password: str = Field(max_length=1024)
    setup_code: str = Field("", max_length=64, description="code d'installation : `python -m mam.cli setup-code` sur le serveur")


class UserUpdateIn(BaseModel):
    is_active: bool | None = None
    is_admin: bool | None = None
    password: str | None = Field(default=None, max_length=1024)


def _identity_conflict(db: Session, username: str, email: str | None) -> None:
    """Identifiant et e-mail uniques, et jamais égaux à l'identifiant ou à l'e-mail d'un autre compte (connexion
    possible par l'un ou l'autre : aucune ambiguïté)."""
    taken = [username] + ([email] if email else [])
    if db.scalar(select(func.count()).select_from(User).where(User.username.in_(taken) | User.email.in_(taken))):
        clash = db.scalar(select(func.count()).select_from(User).where((User.username == username) | (User.email == username)))
        raise HTTPException(status.HTTP_409_CONFLICT, "un compte utilise déjà cet identifiant" if clash
                            else "un compte utilise déjà cette adresse e-mail")


def _policy(password: str) -> None:
    try:
        check_password_policy(password, get_settings().password_min_length)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


# --- /auth -----------------------------------------------------------------------------------

@router.post("/auth/login", response_model=LoginOut)
def login(body: LoginIn, request: Request, db: Annotated[Session, Depends(get_db)],
          limiter: Annotated[LoginLimiter, Depends(get_login_limiter)]) -> LoginOut:
    """Ouvre une session : renvoie un jeton (`access_token`) à envoyer dans `Authorization: Bearer …`. Tentatives
    limitées par adresse (429) ; identifiants invalides : 401 ; connexion et échecs audités. Double authentification active : 401
    avec `detail.code` = `totp_required` ; renvoyer la demande avec `code` (`totp_invalid` : code refusé)."""
    ip = client_ip(request)
    try:
        known = find_user(db, body.identifier)
        account = known.username if known is not None else body.identifier   # même compteur, identifiant ou e-mail
        limiter.check(account, ip)
    except redis.RedisError as exc:
        # Sans compteur de tentatives, on refuse plutôt que d'ouvrir la porte au bourrage d'identifiants.
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "connexion temporairement indisponible") from exc
    except TooManyAttempts as exc:
        limiter.blocked(account, ip)
        audit_event(db, "login_blocked", ip=ip)
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "trop de tentatives, réessayer plus tard",
                            headers={"Retry-After": str(exc.retry_after)}) from exc
    from mam.ldapsync.directory import DirectoryUnavailable
    try:
        user = authenticate(db, body.identifier, body.password)
    except DirectoryUnavailable as exc:
        # Ni succès ni échec compté : l'annuaire ne répond pas. Les comptes locaux restent utilisables.
        audit_event(db, "login_directory_unavailable", ip=ip, reason=exc.step)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "annuaire (AD/LDAP) injoignable : connexion des comptes de l'annuaire impossible pour le "
                            "moment ; les comptes locaux restent utilisables") from exc
    if user is None:
        limiter.failure(account, ip)
        audit_event(db, "login_failed", ip=ip)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "identifiants invalides")
    from mam import mfa, secretbox
    policy, second = mfa.get_policy(db), None
    if mfa.asked(policy, user):
        if not body.code:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, {"code": "totp_required", "message": "code de double authentification requis"})
        try:
            second = mfa.check(db, user, body.code)
        except (secretbox.SecretKeyMissing, secretbox.SecretUnreadable) as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
        if second is None:
            db.rollback()
            limiter.failure(account, ip)
            audit_event(db, "login_failed", ip=ip, reason="two_factor")
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, {"code": "totp_invalid", "message": "code incorrect ou déjà utilisé"})
    limiter.success(account, ip)
    closed = close_previous_sessions(db, user)
    token, session = create_session(db, user, get_settings().session_ttl_seconds, ip,
                                    request.headers.get("user-agent"),
                                    mfa_pending=mfa.required(policy, user) and not user.totp_enabled)
    audit_event(db, "login", user_id=str(user.id), session_id=str(session.id), ip=ip, two_factor=second, **({"sessions_closed": closed} if closed else {}))
    return LoginOut(access_token=token, expires_at=session.expires_at)


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(principal: Annotated[Principal, Depends(get_session_principal)], db: Annotated[Session, Depends(get_db)]) -> Response:
    """Ferme la session courante (jeton révoqué immédiatement)."""
    session = db.get(UserSession, principal.session.id)
    session.revoked_at = utcnow()
    db.commit()
    audit_event(db, "logout", user_id=str(principal.user.id), session_id=str(session.id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class MeOut(UserOut):
    capabilities: list[str] = Field(default_factory=list, description="droits effectifs sur les outils et les actions "
                                    "(mam.capabilities : directs et hérités des groupes ; tous pour un administrateur)")
    two_factor_required: bool = Field(False, description="double authentification à activer avant toute autre action")
    rundowns: bool = Field(False, description="lien avec la conduite de la rédaction (MOS) activé : page Conduites proposée")


@router.get("/auth/me", response_model=MeOut)
def me(principal: Annotated[Principal, Depends(get_principal)], db: Annotated[Session, Depends(get_db)]) -> MeOut:
    """Compte connecté : identité, rôle administrateur, changement de mot de passe exigé, droits sur les outils et
    les actions."""
    from mam import mos
    from mam.permissions import effective_capabilities
    return MeOut.model_validate(principal.user).model_copy(
        update={"capabilities": sorted(effective_capabilities(db, principal.user)), "rundowns": bool(mos.get_config(db)["enabled"]),
                "two_factor_required": principal.session is not None and principal.session.mfa_pending})


@router.get("/auth/sessions", response_model=list[SessionOut])
def my_sessions(principal: Annotated[Principal, Depends(get_session_principal)],
                db: Annotated[Session, Depends(get_db)]) -> list[SessionOut]:
    """Sessions ouvertes du compte connecté (appareil, dernière activité, expiration)."""
    now = utcnow()
    rows = db.scalars(select(UserSession).where(
        UserSession.user_id == principal.user.id, UserSession.revoked_at.is_(None),
        UserSession.expires_at > now).order_by(UserSession.created_at.desc()))
    return [SessionOut(id=s.id, created_at=s.created_at, expires_at=s.expires_at, last_seen_at=s.last_seen_at,
                       ip=s.ip, user_agent=s.user_agent, current=s.id == principal.session.id) for s in rows]


@router.delete("/auth/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_my_session(session_id: uuid.UUID, principal: Annotated[Principal, Depends(get_session_principal)],
                      db: Annotated[Session, Depends(get_db)]) -> Response:
    """Révoque une de ses propres sessions (déconnexion d'un autre appareil). Session inconnue : 404."""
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
    """Change son mot de passe (mot de passe actuel exigé : 403 sinon). Les autres sessions sont révoquées."""
    user = db.get(User, principal.user.id)
    if user.auth_source == "oidc":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "compte d'entreprise : mot de passe géré par votre fournisseur de connexion")
    if user.auth_source == "ldap":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "mot de passe géré par l'annuaire (AD/LDAP) : le changer dans "
                                                         "l'annuaire")
    if not verify_password(body.current_password, user.password_hash):
        audit_event(db, "password_change_failed", user_id=str(user.id))
        raise HTTPException(status.HTTP_403_FORBIDDEN, "mot de passe actuel incorrect")
    if body.new_password == body.current_password:
        raise HTTPException(422, "le nouveau mot de passe doit être différent de l'actuel")
    _policy(body.new_password)
    user.password_hash = hash_password(body.new_password)
    user.must_change_password = False
    revoke_sessions(db, user.id, except_id=principal.session.id)  # les autres appareils sont déconnectés
    db.commit()
    audit_event(db, "password_changed", user_id=str(user.id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- /setup : compte administrateur initial ---------------------------------------------------
# Public, mais utilisable une seule fois : dès qu'un administrateur existe (même désactivé), la
# configuration est fermée. Aucun compte ni mot de passe par défaut n'est jamais créé. Code d'installation exigé
# (mam.auth.setup_code, affiché sur le serveur) : sinon le premier venu sur le réseau devenait administrateur.

SETUP_LOCK_KEY = 0x4D414D01  # verrou consultatif PostgreSQL : deux configurations simultanées → une seule réussit


def _admin_exists(db: Session) -> bool:
    return bool(db.scalar(select(exists().where(User.is_admin.is_(True)))))


@router.get("/setup/status", response_model=SetupStatusOut)
def setup_status(db: Annotated[Session, Depends(get_db)]) -> SetupStatusOut:
    """Indique si la configuration initiale (création du premier administrateur) est encore possible."""
    return SetupStatusOut(needs_setup=not _admin_exists(db))


@router.post("/setup", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def setup(body: SetupIn, request: Request, db: Annotated[Session, Depends(get_db)]) -> User:
    """Configuration initiale : crée le premier administrateur. Possible uniquement tant qu'aucun administrateur
    n'existe (409 ensuite)."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SETUP_LOCK_KEY})
    if _admin_exists(db):
        db.rollback()
        audit_event(db, "access_denied", ip=client_ip(request), reason="setup_already_done")
        raise HTTPException(status.HTTP_409_CONFLICT, "la configuration initiale est déjà faite")
    if setup_code() is None:
        db.rollback()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "MAM_SECRET_KEY absente ou trop courte : la définir (scripts/install.sh la génère) puis redémarrer")
    if not setup_code_matches(body.setup_code):
        db.rollback()
        audit_event(db, "access_denied", ip=client_ip(request), reason="setup_code_invalid")
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "code d'installation incorrect : l'afficher sur le serveur avec « python -m mam.cli setup-code »")
    _policy(body.password)
    _identity_conflict(db, body.username, body.email)
    user = User(username=body.username, email=body.email, password_hash=hash_password(body.password), is_admin=True,
                is_active=True, must_change_password=False)  # mot de passe choisi par la personne elle-même
    db.add(user)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "un compte utilise déjà cet identifiant ou cette adresse e-mail") from exc
    audit_event(db, "initial_admin_created", user_id=str(user.id), ip=client_ip(request))
    return user


# --- /users (administrateurs) ------------------------------------------------------------------

def _user_lister(principal: Annotated[Principal, Security(get_principal, scopes=["users"])],
                 db: Annotated[Session, Depends(get_db)]) -> Principal:
    """Liste des comptes : droit de gérer les comptes (require_user_admin), ou de gérer les groupes avec une session
    (choisir les membres d'un groupe)."""
    if not principal.is_token and has_capability(db, principal, "groups.manage"):
        return principal
    return require_user_admin(principal, db)


@users_router.get("/users", response_model=list[UserOut])
def list_users(_: Annotated[Principal, Depends(_user_lister)], db: Annotated[Session, Depends(get_db)]) -> list[User]:
    """Liste des utilisateurs, triés par identifiant (droit de gérer les comptes ou les groupes)."""
    return list(db.scalars(select(User).order_by(User.username)))


@users_router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def create_user(body: UserCreateIn, admin: Annotated[Principal, Depends(require_user_admin)],
                db: Annotated[Session, Depends(get_db)]) -> User:
    """Crée un compte actif, éventuellement membre de groupes ; le changement de mot de passe est imposé à la première
    connexion. Utilisable depuis un script avec un token d'API muni de la permission `users` (comptes non
    administrateurs uniquement). E-mail déjà utilisé : 409 ; groupe inconnu : 422."""
    if body.is_admin and not admin.user.is_admin:
        audit_event(db, "access_denied", user_id=str(admin.user.id), reason="admin_required",
                    action_requested="create_admin")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "seul un administrateur peut créer un administrateur")
    if body.is_admin and admin.is_token:
        audit_event(db, "access_denied", user_id=str(admin.user.id), token_id=str(admin.token.id),
                    reason="session_required", action_requested="create_admin")
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "création d'un administrateur : session de connexion requise (token d'API refusé)")
    _policy(body.password)
    _identity_conflict(db, body.username, body.email)
    group_ids = list(dict.fromkeys(body.group_ids))
    if group_ids:
        found = {g.id: g for g in db.scalars(select(Group).where(Group.id.in_(group_ids)))}
        missing = [str(g) for g in group_ids if g not in found]
        if missing:
            raise HTTPException(422, [{"loc": ["body", "group_ids"], "msg": f"groupe(s) introuvable(s) : {', '.join(missing)}",
                                       "type": "value_error"}])
        from mam.api.capability_routes import guard_group_join
        for g in found.values():
            guard_group_join(db, admin, g, uuid.uuid4())   # nouveau compte : jamais soi-même
    # Mot de passe transmis par l'administrateur : la personne doit le changer à sa première connexion.
    user = User(username=body.username, email=body.email, password_hash=hash_password(body.password),
                is_admin=body.is_admin, is_active=True, must_change_password=True)
    db.add(user)
    try:
        db.flush()
        db.add_all(GroupMember(group_id=g, user_id=user.id, created_by=admin.user.id) for g in group_ids)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "un compte utilise déjà cet identifiant ou cette adresse e-mail") from exc
    db.refresh(user)
    audit_event(db, "user_created", user_id=str(admin.user.id), target_type="user", target_id=str(user.id),
                is_admin=user.is_admin, groups=[str(g) for g in group_ids] or None,
                token_id=str(admin.token.id) if admin.is_token else None)
    return user


def _delete_user(db: Session, admin: Principal, user_id: uuid.UUID) -> None:
    """Suppression définitive d'un compte (garde-fous, nettoyage, audit) : commune à DELETE /users/{id} et à la
    suppression groupée."""
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "utilisateur introuvable")
    if user.id == admin.user.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "impossible de supprimer son propre compte")
    from mam.api.capability_routes import guard_target
    guard_target(db, admin, user)
    if user.is_admin and user.is_active:
        others = db.scalar(select(func.count()).select_from(User).where(
            User.is_admin.is_(True), User.is_active.is_(True), User.id != user.id)) or 0
        if others == 0:
            raise HTTPException(status.HTTP_409_CONFLICT, "impossible de supprimer le dernier administrateur actif")
    was_admin = user.is_admin
    # Explicite (mêmes effets que les ON DELETE de la base, quel que soit le moteur) : rien d'orphelin.
    for model in (UserSession, ApiToken, FolderGrant, GroupMember, AssetView):
        db.execute(delete(model).where(model.user_id == user.id))
    db.execute(update(Asset).where(Asset.file_version_by == user.id).values(file_version_by=None))
    db.execute(update(AssetVersion).where(AssetVersion.created_by == user.id).values(created_by=None))
    db.delete(user)
    db.commit()
    audit_event(db, "user_deleted", user_id=str(admin.user.id), target_type="user", target_id=str(user_id),
                was_admin=was_admin)


@users_router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_user(user_id: uuid.UUID, admin: Annotated[Principal, Depends(require_capability("users.manage"))],
                db: Annotated[Session, Depends(get_db)]) -> Response:
    """Supprime définitivement un compte : ses sessions, tokens d'API, accès directs aux dossiers et appartenances aux
    groupes sont supprimés ; les médias qu'il a importés sont conservés (sans auteur) ; le journal d'audit garde la
    trace de ses actions. Impossible de supprimer son propre compte (400) ou le dernier administrateur actif (409)."""
    _delete_user(db, admin, user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@users_router.post("/users/delete", response_model=BulkResultOut)
def delete_users(body: BulkIdsIn, admin: Annotated[Principal, Depends(require_capability("users.manage"))],
                 db: Annotated[Session, Depends(get_db)]) -> BulkResultOut:
    """Suppression groupée : chaque compte est traité comme par `DELETE /users/{id}`, l'un après l'autre (le
    dernier administrateur actif reste protégé même s'il fait partie de la sélection, son propre compte est refusé).
    Réponse 200 : réussites, et pour chaque échec le code et la raison."""
    return run_bulk(db, body.ids, lambda item: _delete_user(db, admin, item))


class UnlockOut(BaseModel):
    was_blocked: bool = Field(description="la connexion de ce compte était bloquée (trop de tentatives)")


@users_router.post("/users/{user_id}/unlock", response_model=UnlockOut)
def unlock_user(user_id: uuid.UUID, admin: Annotated[Principal, Depends(require_admin)], db: Annotated[Session, Depends(get_db)],
                limiter: Annotated[LoginLimiter, Depends(get_login_limiter)]) -> UnlockOut:
    """Débloque la connexion d'un compte après « trop de tentatives », sans attendre la fin du délai (administrateurs
    seulement). Le mot de passe et les sessions ne changent pas."""
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "utilisateur introuvable")
    try:
        was_blocked = limiter.unlock(user.username)
    except redis.RedisError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "déblocage momentanément indisponible, réessayez") from exc
    audit_event(db, "login_unblocked", user_id=str(admin.user.id), target_type="user", target_id=str(user.id), was_blocked=was_blocked)
    return UnlockOut(was_blocked=was_blocked)


@users_router.patch("/users/{user_id}", response_model=UserOut)
def update_user(user_id: uuid.UUID, body: UserUpdateIn, admin: Annotated[Principal, Depends(require_capability("users.manage"))],
                db: Annotated[Session, Depends(get_db)]) -> User:
    """Modifie un compte (activation, rôle administrateur, mot de passe). On ne peut ni se désactiver ni se retirer
    ses propres droits (400)."""
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "utilisateur introuvable")
    if user.id == admin.user.id and (body.is_active is False or body.is_admin is False):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "impossible de se désactiver ou de se retirer les droits")
    if body.is_admin is not None and not admin.user.is_admin:
        audit_event(db, "access_denied", user_id=str(admin.user.id), reason="admin_required",
                    action_requested="set_admin", target_id=str(user.id))
        raise HTTPException(status.HTTP_403_FORBIDDEN, "seul un administrateur peut changer le rôle administrateur")
    if user.id != admin.user.id:
        from mam.api.capability_routes import guard_password_reset, guard_target
        guard_target(db, admin, user)
        if body.password is not None:
            guard_password_reset(db, admin, user)
    elif body.password is not None:
        # Son propre mot de passe : ancien mot de passe exigé (POST /auth/password). Sinon une session volée
        # suffisait pour changer le mot de passe et exclure durablement le titulaire du compte.
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "votre propre mot de passe se change dans « Mon compte » (ancien mot de passe requis)")
    if body.password is not None and user.auth_source == "ldap":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "compte de l'annuaire (AD/LDAP) : mot de passe géré par "
                                                         "l'annuaire, pas par Theia")
    if body.password is not None and user.auth_source == "oidc":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "compte d'entreprise : mot de passe géré par le fournisseur de connexion, pas par Theia")
    changes = body.model_dump(exclude_none=True, exclude={"password"})
    demoted = user.is_admin and body.is_admin is False
    for field, value in changes.items():
        setattr(user, field, value)
    if demoted:   # administrateur rétrogradé : droits d'un compte ordinaire, comme à la création
        from mam.capabilities import DEFAULT_CAPABILITIES
        from mam.models import UserCapability
        have = set(db.scalars(select(UserCapability.capability).where(UserCapability.user_id == user.id)))
        db.add_all(UserCapability(user_id=user.id, capability=c) for c in sorted(DEFAULT_CAPABILITIES - have))
    if body.is_active is not None:
        user.ldap_disabled = False     # décision d'un administrateur : plus « désactivé par la synchronisation »
    if body.password is not None:
        _policy(body.password)
        user.password_hash = hash_password(body.password)
        user.must_change_password = True
        changes["password"] = "reset"
    if body.is_active is False or body.password is not None:
        revoke_sessions(db, user.id)
    db.commit()
    audit_event(db, "user_updated", user_id=str(admin.user.id), target_type="user", target_id=str(user.id),
                changes=sorted(changes))
    return user
