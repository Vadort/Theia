"""Double authentification (mam.mfa) et connexion d'entreprise OpenID Connect (mam.oidc) : réglages, compte et connexion."""
import json
import secrets
import time
import uuid
from typing import Annotated, Literal
from urllib.parse import quote, urlencode, urlsplit

import redis
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from mam import mfa, oidc, secretbox
from mam.api.auth_routes import LoginOut
from mam.api.deps import audit_event, client_ip, get_db, get_login_limiter, get_session_principal, require_admin
from mam.api.ingest_routes import field_error
from mam.auth import LoginLimiter, Principal, TooManyAttempts, authenticate, close_previous_sessions, create_session, revoke_sessions
from mam.config import get_settings
from mam.models import AppSetting, Group, User, UserSession
from mam.queue import TaskQueue, get_queue

router = APIRouter(tags=["auth"])
settings_router = APIRouter(prefix="/settings", tags=["settings"])

COOKIE, COOKIE_PATH = "theia_oidc", "/auth/oidc"
TICKET_SECONDS = 60


def _save(db: Session, key: str, value: dict, principal: Principal) -> None:
    row = db.get(AppSetting, key)
    if row is None:
        db.add(AppSetting(key=key, value=value, updated_by=principal.user.id))
    else:
        row.value, row.updated_by = value, principal.user.id


# --- Réglages ---------------------------------------------------------------------------------------------------------

class TwoFactorIn(BaseModel):
    policy: Literal["off", "optional", "admins", "all"] = Field(description="off : jamais ; optional : au choix de chacun ; "
                                                                "admins : obligatoire pour les administrateurs ; all : pour tous")


class TwoFactorOut(TwoFactorIn):
    enrolled: int = Field(description="comptes actifs qui l'ont activée")
    accounts: int = Field(description="comptes actifs concernés (hors connexion d'entreprise)")
    problem: str | None = Field(None, description="clé de chiffrement absente : activation impossible")


def _two_factor(db: Session) -> TwoFactorOut:
    base = select(func.count()).select_from(User).where(User.is_active.is_(True), User.auth_source != "oidc")
    return TwoFactorOut(policy=mfa.get_policy(db), accounts=db.scalar(base) or 0,
                        enrolled=db.scalar(base.where(User.totp_enabled_at.is_not(None))) or 0, problem=secretbox.key_status())


@settings_router.get("/two-factor", response_model=TwoFactorOut)
def get_two_factor(db: Annotated[Session, Depends(get_db)], _: Annotated[Principal, Depends(require_admin)]) -> TwoFactorOut:
    """Double authentification : règle appliquée et nombre de comptes qui l'ont activée."""
    return _two_factor(db)


@settings_router.put("/two-factor", response_model=TwoFactorOut)
def put_two_factor(body: TwoFactorIn, db: Annotated[Session, Depends(get_db)],
                   principal: Annotated[Principal, Depends(require_admin)]) -> TwoFactorOut:
    """Choisit qui utilise la double authentification ; appliqué à la prochaine connexion de chacun."""
    if body.policy != "off" and (problem := secretbox.key_status()):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, problem)
    _save(db, mfa.SETTING_KEY, body.model_dump(), principal)
    db.commit()
    audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=mfa.SETTING_KEY, policy=body.policy)
    return _two_factor(db)


class OidcMapping(BaseModel):
    value: str = Field(min_length=1, max_length=255, description="nom ou identifiant du groupe chez le fournisseur")
    group_id: uuid.UUID = Field(description="groupe Theia")


class OidcIn(BaseModel):
    enabled: bool = False
    label: str = Field("", max_length=60, description="texte du bouton de connexion")
    issuer: str = Field("", max_length=500, description="adresse du fournisseur (issuer), en HTTPS")
    client_id: str = Field("", max_length=255)
    client_secret: str | None = Field(None, max_length=1024, description="absent ou null : inchangé ; vide : effacé ; jamais renvoyé")
    scopes: str = Field("openid profile email", max_length=255)
    ca_cert: str = Field("", max_length=65536, description="certificat de l'autorité (PEM) si elle n'est pas reconnue par le système")
    username_claim: str = Field("preferred_username", min_length=1, max_length=120, description="champ servant d'identifiant Theia")
    groups_claim: str = Field("groups", min_length=1, max_length=120, description="champ contenant les groupes")
    auto_create: bool = Field(True, description="créer le compte à la première connexion")
    link_existing: bool = Field(False, description="rattacher un compte existant de même identifiant (jamais un administrateur)")
    group_mappings: list[OidcMapping] = Field(default_factory=list, max_length=200)


class OidcOut(BaseModel):
    config: dict = Field(description="réglages, sans le secret")
    secret_set: bool
    redirect_uri: str = Field(description="adresse de retour à déclarer chez le fournisseur")
    problem: str | None = Field(None, description="clé de chiffrement absente, ou secret illisible")


def _redirect_uri() -> str:
    return f"{get_settings().public_url}/auth/oidc/callback"


def _oidc_out(db: Session) -> OidcOut:
    problem = secretbox.key_status()
    if not problem:
        try:
            oidc.load_secret(db)
        except (secretbox.SecretKeyMissing, secretbox.SecretUnreadable) as exc:
            problem = str(exc)
    return OidcOut(config=oidc.load_config(db), secret_set=oidc.secret_set(db), redirect_uri=_redirect_uri(), problem=problem)


@settings_router.get("/oidc", response_model=OidcOut)
def get_oidc(db: Annotated[Session, Depends(get_db)], _: Annotated[Principal, Depends(require_admin)]) -> OidcOut:
    """Connexion d'entreprise (OpenID Connect) : réglages sans le secret, et adresse de retour à déclarer."""
    return _oidc_out(db)


@settings_router.put("/oidc", response_model=OidcOut)
def put_oidc(body: OidcIn, db: Annotated[Session, Depends(get_db)], principal: Annotated[Principal, Depends(require_admin)]) -> OidcOut:
    """Enregistre les réglages. Activer interroge d'abord le fournisseur : un réglage qui ne marche pas est refusé."""
    cfg = body.model_dump(mode="json", exclude={"client_secret"})
    for key in ("label", "issuer", "client_id", "ca_cert", "username_claim", "groups_claim"):
        cfg[key] = cfg[key].strip()
    cfg["scopes"] = " ".join(dict.fromkeys(["openid", *cfg["scopes"].split()]))
    if cfg["issuer"] and not oidc.url_ok(cfg["issuer"]):
        raise field_error(["issuer"], "adresse complète en HTTPS, ex. « https://connexion.exemple.fr/realms/theia »")
    if cfg["ca_cert"]:
        from cryptography import x509
        try:
            x509.load_pem_x509_certificates(cfg["ca_cert"].encode())
        except ValueError as exc:
            raise field_error(["ca_cert"], "certificat illisible : coller le certificat au format PEM") from exc
    for i, m in enumerate(body.group_mappings):
        if db.get(Group, m.group_id) is None:
            raise field_error(["group_mappings", str(i), "group_id"], "groupe Theia inconnu (supprimé ?)")
    if body.client_secret is None and oidc.secret_set(db) and cfg["issuer"].rstrip("/") != oidc.load_config(db)["issuer"].rstrip("/"):
        raise field_error(["client_secret"], "fournisseur modifié : ressaisissez le secret (jamais envoyé à un autre serveur sans vous)")
    if cfg["enabled"]:
        for key in ("issuer", "client_id"):
            if not cfg[key]:
                raise field_error([key], "obligatoire pour activer la connexion d'entreprise")
        if problem := secretbox.key_status():
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, problem)
        try:
            oidc.metadata(cfg, fresh=True)
        except oidc.OidcError as exc:
            raise field_error(["issuer"], str(exc)) from exc
    if body.client_secret is not None:
        try:
            _save(db, oidc.SECRET_KEY, {"token": secretbox.encrypt(body.client_secret)} if body.client_secret else {}, principal)
        except secretbox.SecretKeyMissing as exc:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    _save(db, oidc.SETTINGS_KEY, cfg, principal)
    db.commit()
    audit_event(db, "settings_updated", user_id=str(principal.user.id), target_type="settings", target_id=oidc.SETTINGS_KEY,
                enabled=cfg["enabled"], issuer=cfg["issuer"], link_existing=cfg["link_existing"], secret_changed=body.client_secret is not None)
    return _oidc_out(db)


# --- Mon compte : double authentification ------------------------------------------------------------------------------

class TotpStatusOut(BaseModel):
    policy: str
    available: bool = Field(description="proposée à ce compte")
    enabled: bool
    required: bool = Field(description="imposée à ce compte : ne peut pas être désactivée")
    recovery_left: int = Field(description="codes de secours restants")


class TotpStartIn(BaseModel):
    password: str = Field("", max_length=1024, description="mot de passe actuel ; inutile juste après une connexion qui impose l'activation")


class TotpStartOut(BaseModel):
    secret: str = Field(description="clé à saisir à la main si le QR code ne peut pas être lu")
    uri: str
    qr: str = Field(description="QR code (image SVG, data:)")


class TotpCodeIn(BaseModel):
    code: str = Field(min_length=6, max_length=40)


class TotpDisableIn(TotpCodeIn):
    password: str = Field(max_length=1024)


class RecoveryOut(BaseModel):
    recovery_codes: list[str] = Field(description="à usage unique, affichés une seule fois")


def _limited(limiter: LoginLimiter, user: User, ip: str) -> None:
    try:
        limiter.check(user.username, ip)
    except redis.RedisError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "vérification temporairement indisponible") from exc
    except TooManyAttempts as exc:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "trop de tentatives, réessayer plus tard",
                            headers={"Retry-After": str(exc.retry_after)}) from exc


def _password(db: Session, limiter: LoginLimiter, user: User, password: str, ip: str) -> None:
    from mam.ldapsync.directory import DirectoryUnavailable
    try:
        ok = authenticate(db, user.username, password)
    except DirectoryUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "annuaire (AD/LDAP) injoignable, réessayer plus tard") from exc
    if ok is None:
        limiter.failure(user.username, ip)
        audit_event(db, "password_change_failed", user_id=str(user.id), reason="two_factor")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "mot de passe actuel incorrect")


def _code(db: Session, limiter: LoginLimiter, user: User, code: str, ip: str, *, recovery: bool = True) -> None:
    try:
        kind = mfa.check(db, user, code, recovery=recovery)
    except (secretbox.SecretKeyMissing, secretbox.SecretUnreadable) as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    if kind is None:
        db.rollback()
        limiter.failure(user.username, ip)
        raise HTTPException(422, "code incorrect ou déjà utilisé")


Me = Annotated[Principal, Depends(get_session_principal)]
Db = Annotated[Session, Depends(get_db)]
Limiter = Annotated[LoginLimiter, Depends(get_login_limiter)]


@router.get("/auth/totp", response_model=TotpStatusOut)
def totp_status(principal: Me, db: Db) -> TotpStatusOut:
    """État de la double authentification du compte connecté."""
    policy, user = mfa.get_policy(db), principal.user
    return TotpStatusOut(policy=policy, available=policy != "off" and user.auth_source != "oidc", enabled=user.totp_enabled,
                         required=mfa.required(policy, user), recovery_left=len(user.totp_recovery or []))


@router.post("/auth/totp/setup", response_model=TotpStartOut)
def totp_setup(body: TotpStartIn, request: Request, principal: Me, db: Db, limiter: Limiter) -> TotpStartOut:
    """Prépare l'activation : nouvelle clé et QR code. Rien n'est demandé à la connexion tant qu'un code n'a pas été confirmé."""
    user, ip = db.get(User, principal.user.id), client_ip(request)
    if mfa.get_policy(db) == "off" or user.auth_source == "oidc":
        raise HTTPException(status.HTTP_409_CONFLICT, "double authentification non proposée à ce compte")
    if user.totp_enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "double authentification déjà active : la désactiver d'abord")
    if not principal.session.mfa_pending:
        _limited(limiter, user, ip)
        _password(db, limiter, user, body.password, ip)
    secret = mfa.new_secret()
    try:
        user.totp_secret = secretbox.encrypt(secret)
    except secretbox.SecretKeyMissing as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    user.totp_last_step = None
    db.commit()
    import segno
    uri = mfa.otpauth_uri(secret, user.username)
    return TotpStartOut(secret=secret, uri=uri, qr=segno.make(uri, error="m").svg_data_uri(scale=5, border=4, dark="#000", light="#fff"))


@router.post("/auth/totp/confirm", response_model=RecoveryOut)
def totp_confirm(body: TotpCodeIn, request: Request, principal: Me, db: Db, limiter: Limiter) -> RecoveryOut:
    """Active la double authentification avec un premier code. Renvoie les codes de secours ; les autres sessions sont fermées."""
    user, ip = db.get(User, principal.user.id), client_ip(request)
    if user.totp_enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "double authentification déjà active : la désactiver d'abord")
    if not user.totp_secret:
        raise HTTPException(status.HTTP_409_CONFLICT, "activation non commencée : recommencer")
    _limited(limiter, user, ip)
    _code(db, limiter, user, body.code, ip, recovery=False)
    codes = mfa.enable(user)
    db.get(UserSession, principal.session.id).mfa_pending = False
    revoke_sessions(db, user.id, except_id=principal.session.id)
    db.commit()
    audit_event(db, "two_factor_enabled", user_id=str(user.id))
    return RecoveryOut(recovery_codes=codes)


@router.post("/auth/totp/recovery-codes", response_model=RecoveryOut)
def totp_recovery(body: TotpCodeIn, request: Request, principal: Me, db: Db, limiter: Limiter) -> RecoveryOut:
    """Nouveaux codes de secours : les anciens ne marchent plus."""
    user, ip = db.get(User, principal.user.id), client_ip(request)
    if not user.totp_enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "double authentification inactive")
    _limited(limiter, user, ip)
    _code(db, limiter, user, body.code, ip)
    codes, user.totp_recovery = mfa.new_recovery_codes()
    db.commit()
    audit_event(db, "two_factor_recovery_renewed", user_id=str(user.id))
    return RecoveryOut(recovery_codes=codes)


@router.post("/auth/totp/disable", status_code=status.HTTP_204_NO_CONTENT)
def totp_disable(body: TotpDisableIn, request: Request, principal: Me, db: Db, limiter: Limiter) -> Response:
    """Désactive la double authentification (mot de passe et code exigés). Refusé si elle est imposée à ce compte."""
    user, ip = db.get(User, principal.user.id), client_ip(request)
    if not user.totp_enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "double authentification inactive")
    if mfa.required(mfa.get_policy(db), user):
        raise HTTPException(status.HTTP_409_CONFLICT, "double authentification imposée à ce compte par un administrateur")
    _limited(limiter, user, ip)
    _password(db, limiter, user, body.password, ip)
    _code(db, limiter, user, body.code, ip)
    mfa.clear(user)
    db.commit()
    audit_event(db, "two_factor_disabled", user_id=str(user.id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/users/{user_id}/totp/reset", status_code=status.HTTP_204_NO_CONTENT, tags=["utilisateurs"])
def totp_reset(user_id: uuid.UUID, admin: Annotated[Principal, Depends(require_admin)], db: Db) -> Response:
    """Téléphone perdu : retire la double authentification d'un compte et ferme ses sessions (administrateurs seulement). Si elle
    est imposée, la personne la réactive à sa prochaine connexion."""
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "utilisateur introuvable")
    if user.id == admin.user.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "votre propre double authentification se désactive dans « Mon compte »")
    mfa.clear(user)
    revoke_sessions(db, user.id)
    db.commit()
    audit_event(db, "two_factor_reset", user_id=str(admin.user.id), target_type="user", target_id=str(user.id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Connexion d'entreprise --------------------------------------------------------------------------------------------

class MethodsOut(BaseModel):
    oidc: str | None = Field(description="texte du bouton de connexion d'entreprise, null si elle est désactivée")


class TicketIn(BaseModel):
    ticket: str = Field(min_length=20, max_length=100)


@router.get("/auth/methods", response_model=MethodsOut)
def methods(db: Db) -> MethodsOut:
    """Moyens de connexion proposés en plus du mot de passe (public : page de connexion)."""
    cfg = oidc.load_config(db)
    return MethodsOut(oidc=(cfg["label"] or "Compte d'entreprise") if cfg["enabled"] else None)


def _to_login(**params) -> RedirectResponse:
    r = RedirectResponse(f"{get_settings().public_url}/ui/#/login?{urlencode(params, quote_via=quote)}", status.HTTP_303_SEE_OTHER)
    r.delete_cookie(COOKIE, path=COOKIE_PATH)
    r.headers["Cache-Control"], r.headers["Referrer-Policy"] = "no-store", "no-referrer"
    return r


@router.get("/auth/oidc/login", status_code=status.HTTP_303_SEE_OTHER, response_class=RedirectResponse)
def oidc_login(request: Request, db: Db, next: str = "/", moved: bool = False) -> RedirectResponse:
    """Envoie le navigateur chez le fournisseur d'identité (public)."""
    cfg = oidc.load_config(db)
    if not cfg["enabled"]:
        return _to_login(sso="off")
    next_path = next[:500] if next.startswith("/") and not next.startswith("//") else "/"
    public = urlsplit(get_settings().public_url)
    if not moved and request.headers.get("host", "").lower() != public.netloc.lower():
        # Ouvert par une autre adresse (IP du serveur) : le retour se fera sur l'adresse publique, le cookie doit en venir.
        return RedirectResponse(f"{public.geturl()}/auth/oidc/login?{urlencode({'next': next_path, 'moved': 'true'})}", status.HTTP_303_SEE_OTHER)
    try:
        url, flow = oidc.begin(cfg, _redirect_uri(), next_path)
        cookie = secretbox.encrypt(json.dumps(flow))
    except oidc.OidcError as exc:
        audit_event(db, "login_failed", ip=client_ip(request), method="oidc", reason=str(exc)[:200])
        return _to_login(sso=exc.code)
    except secretbox.SecretKeyMissing:
        return _to_login(sso="provider")
    r = RedirectResponse(url, status.HTTP_303_SEE_OTHER)
    r.set_cookie(COOKIE, cookie, max_age=600, path=COOKIE_PATH, httponly=True, samesite="lax", secure=public.scheme == "https")
    r.headers["Cache-Control"] = "no-store"
    return r


@router.get("/auth/oidc/callback", status_code=status.HTTP_303_SEE_OTHER, response_class=RedirectResponse)
def oidc_callback(request: Request, db: Db, q: Annotated[TaskQueue, Depends(get_queue)], code: str = "", state: str = "",
                  error: str = "") -> RedirectResponse:
    """Retour du fournisseur : vérifie l'identité puis rend la main à la page de connexion avec un ticket à usage unique."""
    ip, cfg = client_ip(request), oidc.load_config(db)
    try:
        if not cfg["enabled"]:
            raise oidc.OidcError("off", "connexion d'entreprise désactivée")
        try:
            flow = json.loads(secretbox.decrypt(request.cookies.get(COOKIE, "")))
        except (secretbox.SecretUnreadable, secretbox.SecretKeyMissing) as exc:
            raise oidc.OidcError("expired", "retour sans demande en cours") from exc
        if flow["exp"] < time.time() or not state or not secrets.compare_digest(flow["state"].encode(), state.encode()):
            raise oidc.OidcError("expired", "demande expirée ou différente")
        if error or not code:
            raise oidc.OidcError("denied", f"refus du fournisseur : {error[:80] or 'sans code'}")
        try:
            secret = oidc.load_secret(db)
        except (secretbox.SecretUnreadable, secretbox.SecretKeyMissing) as exc:
            raise oidc.OidcError("provider", str(exc)) from exc
        user, done = oidc.resolve_user(db, cfg, oidc.finish(cfg, secret, _redirect_uri(), code, flow))
        ticket = secrets.token_urlsafe(32)
        q.r.set(f"mam:oidc:ticket:{ticket}", str(user.id), ex=TICKET_SECONDS)
    except oidc.OidcError as exc:
        db.rollback()
        audit_event(db, "login_failed", ip=ip, method="oidc", reason=str(exc)[:200])
        return _to_login(sso=exc.code)
    except redis.RedisError:
        return _to_login(sso="provider")
    if done:
        audit_event(db, f"oidc_user_{done}", target_type="user", target_id=str(user.id), username=user.username, ip=ip)
    return _to_login(ticket=ticket, next=flow["next"])


@router.post("/auth/oidc/session", response_model=LoginOut)
def oidc_session(body: TicketIn, request: Request, db: Db, q: Annotated[TaskQueue, Depends(get_queue)]) -> LoginOut:
    """Échange le ticket reçu après une connexion d'entreprise contre une session. Un ticket sert une fois, pendant une minute."""
    ip = client_ip(request)
    try:
        user_id = q.r.getdel(f"mam:oidc:ticket:{body.ticket}")
    except redis.RedisError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "connexion temporairement indisponible") from exc
    user = db.get(User, uuid.UUID(user_id)) if user_id else None
    if user is None or not user.is_active:
        audit_event(db, "login_failed", ip=ip, method="oidc", reason="ticket")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "connexion d'entreprise expirée, recommencer")
    closed = close_previous_sessions(db, user)
    token, session = create_session(db, user, get_settings().session_ttl_seconds, ip, request.headers.get("user-agent"))
    audit_event(db, "login", user_id=str(user.id), session_id=str(session.id), ip=ip, method="oidc", **({"sessions_closed": closed} if closed else {}))
    return LoginOut(access_token=token, expires_at=session.expires_at)
