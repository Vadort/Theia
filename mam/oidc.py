"""Connexion d'entreprise par OpenID Connect (Keycloak, Microsoft Entra ID, Google Workspace, Authentik…).

Désactivée par défaut ; réglée dans Paramètres → Connexions. Flux « authorization code » avec PKCE, state et nonce ; jeton
d'identité vérifié (signature, émetteur, destinataire, expiration). Le secret du client est chiffré en base et jamais renvoyé.
Un compte est reconnu par son identifiant stable chez le fournisseur (iss + sub), jamais par son seul e-mail."""
import base64
import hashlib
import json
import secrets
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from mam import secretbox
from mam.auth import validate_email, validate_username
from mam.models import AppSetting, Group, GroupMember, User

SETTINGS_KEY, SECRET_KEY = "oidc", "oidc_secret"
PASSWORD_MARKER = "!oidc"                 # mot de passe local inutilisable
DEFAULTS = {"enabled": False, "label": "", "issuer": "", "client_id": "", "scopes": "openid profile email", "ca_cert": "",
            "username_claim": "preferred_username", "groups_claim": "groups", "auto_create": True, "link_existing": False,
            "group_mappings": []}
ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"]    # jamais HS* ni « none »
TIMEOUT, MAX_BYTES, LEEWAY = 8, 1024 * 1024, 60
LOCAL = ("localhost", "127.0.0.1", "::1")
_metadata_cache: dict[tuple[str, str], tuple[float, dict]] = {}


class OidcError(Exception):
    """`code` : raison courte transmise à la page de connexion ; le message détaillé reste pour l'administrateur."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def load_config(db: Session) -> dict:
    row = db.get(AppSetting, SETTINGS_KEY)
    return {**DEFAULTS, **(row.value if row else {})}


def load_secret(db: Session) -> str | None:
    row = db.get(AppSetting, SECRET_KEY)
    token = (row.value or {}).get("token") if row else None
    return secretbox.decrypt(token) if token else None


def secret_set(db: Session) -> bool:
    row = db.get(AppSetting, SECRET_KEY)
    return bool(row and (row.value or {}).get("token"))


def url_ok(url: str) -> bool:
    """HTTPS obligatoire (HTTP seulement vers la machine elle-même, pour un essai)."""
    try:
        u = urllib.parse.urlsplit(url)
        return bool(u.hostname) and not u.username and (u.scheme == "https" or (u.scheme == "http" and u.hostname in LOCAL))
    except ValueError:
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _http(cfg: dict, url: str, *, form: dict | None = None, headers: dict | None = None) -> dict:
    if not url_ok(url):
        raise OidcError("provider", "adresse du fournisseur refusée : HTTPS obligatoire")
    context = ssl.create_default_context()
    if cfg.get("ca_cert"):
        context.load_verify_locations(cadata=cfg["ca_cert"])
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=context))
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    request = urllib.request.Request(url, data=data, headers={"Accept": "application/json", **(headers or {})})
    try:
        with opener.open(request, timeout=TIMEOUT) as r:
            body = json.loads(r.read(MAX_BYTES))
    except urllib.error.HTTPError as exc:
        reason = ""
        try:
            reason = str(json.loads(exc.read(4096)).get("error") or "")[:80]
        except (ValueError, AttributeError, OSError):
            pass
        raise OidcError("provider", f"le fournisseur répond {exc.code}{' : ' + reason if reason else ''}") from exc
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "reason", None) or exc
        raise OidcError("provider", f"fournisseur injoignable ou réponse illisible : {str(reason)[:200]}") from exc
    if not isinstance(body, dict):
        raise OidcError("provider", "réponse du fournisseur illisible")
    return body


def metadata(cfg: dict, *, fresh: bool = False) -> dict:
    """Document de découverte du fournisseur, gardé 5 minutes (la page de connexion est publique)."""
    issuer = cfg["issuer"].rstrip("/")
    key = (issuer, cfg.get("ca_cert") or "")
    if not fresh and (hit := _metadata_cache.get(key)) and hit[0] > time.monotonic():
        return hit[1]
    doc = _http(cfg, f"{issuer}/.well-known/openid-configuration")
    if str(doc.get("issuer") or "").rstrip("/") != issuer:
        raise OidcError("provider", f"le fournisseur se présente sous une autre adresse : {str(doc.get('issuer'))[:200]}")
    for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not url_ok(str(doc.get(name) or "")):
            raise OidcError("provider", f"« {name} » absent ou sans HTTPS dans la réponse du fournisseur")
    _metadata_cache.clear()
    _metadata_cache[key] = (time.monotonic() + 300, doc)
    return doc


def begin(cfg: dict, redirect_uri: str, next_path: str) -> tuple[str, dict]:
    """Adresse du fournisseur où envoyer le navigateur, et ce qu'il faudra retrouver à son retour (cookie chiffré)."""
    flow = {"state": secrets.token_urlsafe(24), "nonce": secrets.token_urlsafe(24), "verifier": secrets.token_urlsafe(48),
            "next": next_path, "exp": int(time.time()) + 600}
    challenge = base64.urlsafe_b64encode(hashlib.sha256(flow["verifier"].encode()).digest()).rstrip(b"=").decode()
    endpoint = metadata(cfg)["authorization_endpoint"]
    query = urllib.parse.urlencode({
        "response_type": "code", "client_id": cfg["client_id"], "redirect_uri": redirect_uri, "scope": cfg["scopes"],
        "state": flow["state"], "nonce": flow["nonce"], "code_challenge": challenge, "code_challenge_method": "S256"})
    return f"{endpoint}{'&' if '?' in endpoint else '?'}{query}", flow


def _verify_id_token(cfg: dict, meta: dict, token: str, nonce: str) -> dict:
    import jwt
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") not in ALGORITHMS:
            raise OidcError("token", f"signature « {header.get('alg')} » refusée")
        keys = [k for k in jwt.PyJWKSet.from_dict(_http(cfg, meta["jwks_uri"])).keys if k.public_key_use in (None, "sig")]
        kid = header.get("kid")
        key = next((k for k in keys if k.key_id == kid), None) if kid else (keys[0] if len(keys) == 1 else None)
        if key is None:
            raise OidcError("token", "clé de signature du fournisseur introuvable")
        claims = jwt.decode(token, key.key, algorithms=[header["alg"]], audience=cfg["client_id"], issuer=meta["issuer"],
                            leeway=LEEWAY, options={"require": ["exp", "iat", "iss", "aud", "sub"]})
    except jwt.PyJWTError as exc:
        raise OidcError("token", f"jeton d'identité refusé : {exc}") from exc
    if not secrets.compare_digest(str(claims.get("nonce") or "").encode(), nonce.encode()):
        raise OidcError("token", "jeton d'identité refusé : nonce différent")
    if isinstance(claims["aud"], list) and len(claims["aud"]) > 1 and claims.get("azp") != cfg["client_id"]:
        raise OidcError("token", "jeton d'identité destiné à une autre application")
    if not str(claims["sub"]):
        raise OidcError("token", "jeton d'identité sans identifiant")
    return claims


def finish(cfg: dict, secret: str | None, redirect_uri: str, code: str, flow: dict) -> dict:
    """Échange le code reçu contre l'identité vérifiée (claims)."""
    meta = metadata(cfg)
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri, "code_verifier": flow["verifier"]}
    headers = {}
    methods = meta.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
    if secret and "client_secret_basic" in methods:
        pair = f"{urllib.parse.quote(cfg['client_id'], safe='')}:{urllib.parse.quote(secret, safe='')}"
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    else:
        form["client_id"] = cfg["client_id"]
        if secret:
            form["client_secret"] = secret
    tokens = _http(cfg, meta["token_endpoint"], form=form, headers=headers)
    if not isinstance(tokens.get("id_token"), str):
        raise OidcError("token", "le fournisseur n'a pas renvoyé de jeton d'identité (portée « openid » manquante ?)")
    claims = _verify_id_token(cfg, meta, tokens["id_token"], flow["nonce"])
    wanted = [cfg["username_claim"]] + ([cfg["groups_claim"]] if cfg["group_mappings"] else [])
    if any(c not in claims for c in wanted) and meta.get("userinfo_endpoint") and isinstance(tokens.get("access_token"), str):
        info = _http(cfg, meta["userinfo_endpoint"], headers={"Authorization": f"Bearer {tokens['access_token']}"})
        if info.get("sub") != claims["sub"]:
            raise OidcError("token", "le fournisseur a répondu pour une autre personne")
        claims = {**info, **claims}
    return claims


def subject_key(claims: dict) -> str:
    return hashlib.sha256(f"{claims['iss']}\n{claims['sub']}".encode()).hexdigest()


def resolve_user(db: Session, cfg: dict, claims: dict) -> tuple[User, str | None]:
    """Compte Theia de cette identité, et ce qui vient d'être fait (« created », « linked » ou None). Validé ici."""
    subject, done = subject_key(claims), None
    user = db.scalar(select(User).where(User.oidc_subject == subject))
    if user is None:
        try:
            username = validate_username(str(claims.get(cfg["username_claim"]) or ""))
        except ValueError as exc:
            raise OidcError("username", f"« {cfg['username_claim']} » absent ou inutilisable comme identifiant") from exc
        user = db.scalar(select(User).where(User.username == username))
        if user is not None:
            # Rattacher donne ce compte à qui porte le même identifiant chez le fournisseur : seulement si c'est demandé, et
            # jamais un administrateur ni un compte déjà rattaché.
            if not cfg["link_existing"] or user.is_admin or user.oidc_subject:
                raise OidcError("exists", f"l'identifiant « {username} » est déjà pris par un compte Theia")
            user.oidc_subject, done = subject, "linked"
        elif not cfg["auto_create"]:
            raise OidcError("unknown", f"aucun compte Theia pour « {username} »")
        else:
            user = User(username=username, email=_free_email(db, claims), password_hash=PASSWORD_MARKER, is_active=True, is_admin=False,
                        must_change_password=False, auth_source="oidc", oidc_subject=subject)
            db.add(user)
            done = "created"
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise OidcError("exists", "identifiant ou e-mail pris entre-temps") from exc
    if not user.is_active:
        raise OidcError("disabled", "compte désactivé dans Theia")
    _sync_groups(db, cfg, user, claims)
    return user, done


def _free_email(db: Session, claims: dict) -> str | None:
    try:
        email = validate_email(str(claims.get("email") or ""))
    except ValueError:
        return None
    return None if db.scalar(select(User.id).where((User.email == email) | (User.username == email))) else email


def _sync_groups(db: Session, cfg: dict, user: User, claims: dict) -> None:
    """Appartenances « oidc » revues à chaque connexion ; les ajouts manuels et ceux de l'annuaire ne sont jamais touchés."""
    value = claims.get(cfg["groups_claim"])
    names = {str(v) for v in value} if isinstance(value, list) else {value} if isinstance(value, str) else set()
    wanted = {uuid.UUID(m["group_id"]) for m in cfg["group_mappings"] if m["value"] in names}
    wanted = set(db.scalars(select(Group.id).where(Group.id.in_(wanted)))) if wanted else set()
    have = {gm.group_id: gm for gm in db.scalars(select(GroupMember).where(GroupMember.user_id == user.id))}
    for gid in wanted - set(have):
        db.add(GroupMember(group_id=gid, user_id=user.id, source="oidc"))
    for gid, gm in have.items():
        if gm.source == "oidc" and gid not in wanted:
            db.delete(gm)
    try:
        db.commit()
    except IntegrityError:              # deux connexions simultanées de la même personne : l'autre a fait le travail
        db.rollback()
