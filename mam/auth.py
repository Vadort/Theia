"""Mots de passe, sessions et limitation des tentatives de connexion.

- Mots de passe : scrypt (bibliothèque standard), sel aléatoire, comparaison à temps constant.
- Sessions : jeton opaque aléatoire « mam_sess_… », seul son SHA-256 est stocké ;
  expiration absolue, expiration d'inactivité, révocation.
- Tentatives : compteurs Redis par compte et par IP sur une fenêtre glissante simple.
Ne jamais journaliser un mot de passe ni un jeton.
"""
import base64
import hashlib
import hmac
import re
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import redis
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from mam.config import API_TOKEN_ABSOLUTE_MAX_DAYS
from mam.models import ApiToken, AppSetting, User, UserSession

SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_DKLEN = 2**14, 8, 1, 32
SESSION_PREFIX = "mam_sess_"
API_TOKEN_PREFIX = "mam_pat_"
# Permissions d'un token. Aucune ne donne les droits d'administration : ceux-ci exigent une session.
# « users » : gestion des comptes (GET/POST /users) ; attribuable par un administrateur seulement, effective tant
# que le propriétaire du token reste administrateur. Ne donne aucun droit sur les dossiers.
SCOPES = ("read", "upload", "edit", "delete", "users")
LAST_SEEN_RESOLUTION = timedelta(seconds=60)  # limite les écritures à chaque requête


def utcnow() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    """SQLite renvoie des dates sans fuseau : on les considère en UTC."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def normalize_email(email: str) -> str:
    return email.strip().lower()


# Identifiant de connexion : 2 à 64 caractères, lettres ASCII, chiffres, . _ - @ ; commence par une lettre ou un
# chiffre ; enregistré en minuscules. « @ » est accepté (anciens comptes identifiés par leur e-mail), jamais exigé.
USERNAME_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789"
USERNAME_RE = re.compile(rf"^[{USERNAME_CHARS}][{USERNAME_CHARS}._@-]{{1,63}}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_username(value: str) -> str:
    return value.strip().lower()


def validate_username(value: str) -> str:
    value = normalize_username(value)
    if not USERNAME_RE.match(value):
        raise ValueError("identifiant invalide : 2 à 64 caractères (lettres sans accent, chiffres, . _ - @), "
                         "commençant par une lettre ou un chiffre")
    return value


def validate_email(value: str) -> str:
    value = normalize_email(value)
    if len(value) > 254 or not EMAIL_RE.match(value):
        raise ValueError("adresse e-mail invalide")
    return value


# --- Mots de passe -------------------------------------------------------------------------

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=SCRYPT_DKLEN)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${b64(salt)}${b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, digest = stored.split("$")
        if algo != "scrypt":
            return False
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                                dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


# Vérifiée quand l'e-mail est inconnu : même durée de réponse qu'un mauvais mot de passe.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


# Mots de passe connus ou par défaut, refusés partout (développement compris) : aucun compte ne peut
# fonctionner avec un identifiant par défaut du type admin / adminadminadmin.
FORBIDDEN_PASSWORDS = frozenset({"adminadminadmin", "administrator", "changeme1234", "motdepasse123", "password1234"})


def check_password_policy(password: str, min_length: int) -> None:
    if password.strip().lower() in FORBIDDEN_PASSWORDS:
        raise ValueError("ce mot de passe est trop connu, choisissez-en un autre")
    if len(password) < min_length:
        raise ValueError(f"le mot de passe doit contenir au moins {min_length} caractères")
    if len(password) > 1024:
        raise ValueError("mot de passe trop long")


def find_user(db: Session, identifier: str) -> User | None:
    """Compte désigné par son identifiant, ou à défaut par son adresse e-mail (sans tenir compte de la casse)."""
    ident = normalize_username(identifier)
    user = db.scalar(select(User).where(User.username == ident))
    if user is None and "@" in ident:
        user = db.scalar(select(User).where(User.email == ident))
    return user


def authenticate(db: Session, identifier: str, password: str) -> User | None:
    """Renvoie l'utilisateur actif si le couple (identifiant ou e-mail, mot de passe) est valide, sinon None (sans
    dire pourquoi)."""
    user = find_user(db, identifier)
    if user is None:
        verify_password(password, _DUMMY_HASH)
        return None
    if user.auth_source == "ldap":
        # Compte synchronisé depuis l'annuaire : mot de passe vérifié par l'annuaire (jamais stocké ici). Lève
        # mam.ldapsync.directory.DirectoryUnavailable si l'annuaire est injoignable.
        if not user.is_active or not password or not user.ldap_dn:
            return None
        from mam.ldapsync import configured, load_config
        from mam.ldapsync.directory import check_password
        cfg = load_config(db)
        if not cfg.get("enabled") or not configured(cfg):
            return None
        return user if check_password(cfg, user.ldap_dn, password) else None
    if not verify_password(password, user.password_hash) or not user.is_active:
        return None
    return user


# --- Sessions ------------------------------------------------------------------------------

def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(db: Session, user: User, ttl_seconds: int, ip: str | None = None,
                   user_agent: str | None = None, mfa_pending: bool = False) -> tuple[str, UserSession]:
    """Crée une session ; renvoie le jeton en clair (à ne transmettre qu'une fois) et la session."""
    token = SESSION_PREFIX + secrets.token_urlsafe(32)
    now = utcnow()
    session = UserSession(user_id=user.id, token_hash=hash_token(token), expires_at=now + timedelta(seconds=ttl_seconds),
                          last_seen_at=now, ip=ip, user_agent=(user_agent or "")[:255] or None, mfa_pending=mfa_pending)
    user.last_login_at = now
    db.add(session)
    db.commit()
    return token, session


@dataclass(frozen=True)
class Principal:
    """Identité authentifiée : soit une session (tous les droits de l'utilisateur), soit un token
    (droits limités à `scopes`, intersectés avec ceux de l'utilisateur)."""
    user: User
    session: UserSession | None = None
    token: ApiToken | None = None
    # Droits effectifs (mam.capabilities), calculés une fois par requête : un Principal est recréé à chaque appel.
    capabilities_cache: list = field(default_factory=list, compare=False, repr=False)

    @property
    def is_token(self) -> bool:
        return self.token is not None

    def has_scope(self, scope: str) -> bool:
        return self.token is None or scope in self.token.scopes


def resolve_session(db: Session, token: str, idle_seconds: int) -> Principal | None:
    """Session valide (non révoquée, non expirée, active récemment, utilisateur actif) ou None."""
    if not token.startswith(SESSION_PREFIX):
        return None
    session = db.scalar(select(UserSession).where(UserSession.token_hash == hash_token(token)))
    if session is None or session.revoked_at is not None:
        return None
    now = utcnow()
    last_seen = as_utc(session.last_seen_at)
    if as_utc(session.expires_at) <= now or last_seen + timedelta(seconds=idle_seconds) <= now:
        return None
    user = session.user
    if not user.is_active:
        return None
    if now - last_seen >= LAST_SEEN_RESOLUTION:
        session.last_seen_at = now
        db.commit()
    return Principal(user, session)


def create_api_token(db: Session, user: User, name: str, scopes: list[str],
                     days: int, root_folder_id: uuid.UUID | None = None) -> tuple[str, ApiToken]:
    """Crée un token ; renvoie la valeur en clair (à afficher une seule fois) et l'enregistrement."""
    unknown = set(scopes) - set(SCOPES)
    if not scopes or unknown:
        raise ValueError(f"permissions invalides : {sorted(unknown) or 'aucune'}")
    if not 1 <= days <= API_TOKEN_ABSOLUTE_MAX_DAYS:
        raise ValueError(f"validité invalide : de 1 à {API_TOKEN_ABSOLUTE_MAX_DAYS} jours")
    token = API_TOKEN_PREFIX + secrets.token_urlsafe(32)
    record = ApiToken(user_id=user.id, name=name, token_prefix=token[:12], token_hash=hash_token(token),
                      scopes=sorted(set(scopes)), expires_at=utcnow() + timedelta(days=days),
                      root_folder_id=root_folder_id)
    db.add(record)
    db.commit()
    return token, record


def resolve_api_token(db: Session, token: str) -> Principal | None:
    """Token valide (non révoqué, non expiré, propriétaire actif) ou None."""
    if not token.startswith(API_TOKEN_PREFIX):
        return None
    record = db.scalar(select(ApiToken).where(ApiToken.token_hash == hash_token(token)))
    now = utcnow()
    if record is None or record.revoked_at is not None or as_utc(record.expires_at) <= now:
        return None
    if not record.user.is_active:
        return None
    if record.last_used_at is None or now - as_utc(record.last_used_at) >= LAST_SEEN_RESOLUTION:
        record.last_used_at = now
        db.commit()
    return Principal(record.user, token=record)


def revoke_sessions(db: Session, user_id: uuid.UUID, except_id: uuid.UUID | None = None) -> int:
    """Révoque toutes les sessions actives d'un utilisateur (sauf `except_id`). Ne valide pas la transaction."""
    query = update(UserSession).where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
    if except_id is not None:
        query = query.where(UserSession.id != except_id)
    return db.execute(query.values(revoked_at=utcnow())).rowcount


SESSIONS_KEY = "sessions"            # réglage : Paramètres → Connexions


def single_session(db: Session) -> bool:
    """Une seule session par compte (réglage) ; par défaut, autant de sessions que l'on veut."""
    row = db.get(AppSetting, SESSIONS_KEY)
    return bool(row and row.value and row.value.get("single"))


def close_previous_sessions(db: Session, user: User) -> int:
    """Avant d'ouvrir une session : ferme les autres si une seule est autorisée. Le compte est verrouillé jusqu'à la
    création de la session (même transaction) : deux connexions simultanées en laissent une ouverte, jamais zéro ni deux."""
    if not single_session(db):
        return 0
    db.execute(select(User.id).where(User.id == user.id).with_for_update())
    return revoke_sessions(db, user.id)


# --- Limitation des tentatives --------------------------------------------------------------

class TooManyAttempts(Exception):
    def __init__(self, retry_after: int):
        super().__init__("trop de tentatives")
        self.retry_after = retry_after


class LoginLimiter:
    """Compte les échecs par compte depuis une IP, par IP, et par compte toutes IP confondues ; bloque au-delà des
    seuils pendant la fenêtre.

    Le seuil par compte (max_account) s'applique au couple (compte, IP) : quelqu'un qui connaît un identifiant ne peut
    plus bloquer son titulaire depuis une autre machine avec quelques mots de passe faux. Contre une attaque répartie
    sur de nombreuses IP, un seuil global par compte, plus haut (GLOBAL_FACTOR × max_account), reste appliqué."""

    GLOBAL_FACTOR = 10

    def __init__(self, client: redis.Redis, max_account: int, max_ip: int, window: int):
        self.r, self.max_account, self.max_ip, self.window = client, max_account, max_ip, window

    def _keys(self, account: str, ip: str) -> tuple[str, str, str]:
        # Identifiant du compte (canonique : le même compte compte une fois, qu'on saisisse identifiant ou e-mail),
        # haché : pas de donnée personnelle en clair dans Redis.
        acct = hashlib.sha256(normalize_username(account).encode()).hexdigest()
        return (f"mam:login:fail:acctip:{acct}:{ip}", f"mam:login:fail:ip:{ip}", f"mam:login:fail:acct:{acct}")

    def check(self, email: str, ip: str) -> None:
        keys = self._keys(email, ip)
        counts = self.r.mget(*keys)
        limits = (self.max_account, self.max_ip, self.max_account * self.GLOBAL_FACTOR)
        for key, count, limit in zip(keys, counts, limits):
            if count is not None and int(count) >= limit:
                raise TooManyAttempts(max(1, self.r.ttl(key)))

    def failure(self, email: str, ip: str) -> None:
        pipe = self.r.pipeline()
        for key in self._keys(email, ip):
            pipe.incr(key)
            pipe.expire(key, self.window, nx=True)
        pipe.execute()

    def blocked(self, email: str, ip: str) -> None:
        """Retient l'adresse d'où ce compte est refusé, même si elle a été bloquée par d'autres comptes (voir unlock)."""
        self.r.set(self._keys(email, ip)[0], 0, nx=True, ex=self.window)

    def success(self, email: str, ip: str) -> None:
        acct_ip, _, acct = self._keys(email, ip)
        self.r.delete(acct_ip, acct)

    def unlock(self, account: str) -> bool:
        """Efface les échecs du compte, et ceux des adresses d'où il a échoué (sinon une adresse bloquée le retiendrait
        encore). Renvoie True si la connexion était bloquée. Décision d'un administrateur seulement."""
        prefix, _, acct = self._keys(account, "")
        pairs = list(self.r.scan_iter(match=f"{prefix}*", count=1000))
        ips = [f"mam:login:fail:ip:{(k.decode() if isinstance(k, bytes) else k)[len(prefix):]}" for k in pairs]
        limits = [(k, self.max_account) for k in pairs] + [(k, self.max_ip) for k in ips] + [(acct, self.max_account * self.GLOBAL_FACTOR)]
        counts = self.r.mget([k for k, _ in limits])
        self.r.delete(*(k for k, _ in limits))
        return any(int(n or 0) >= limit for n, (_, limit) in zip(counts, limits))


# --- Code d'installation (/setup) ---------------------------------------------------------------
# Sans lui, la première personne qui atteint une installation neuve depuis le réseau en devenait administrateur.
# Dérivé de MAM_SECRET_KEY (déjà générée par scripts/install.sh, secret Swarm mam_secret_key) : rien de plus à
# stocker ; seul qui accède au serveur peut l'afficher (`python -m mam.cli setup-code`).

def setup_code(key: str | None = None) -> str | None:
    """Code à saisir sur la page de configuration initiale ; None si MAM_SECRET_KEY est absente ou trop courte."""
    from mam.secretbox import key_status
    from mam.config import get_settings
    key = get_settings().secret_key if key is None else key
    if key_status(key):
        return None
    raw = hmac.new(key.encode(), b"theia-setup-code-v1", hashlib.sha256).hexdigest()[:20]
    return "-".join(raw[i:i + 4] for i in range(0, 20, 4))


def setup_code_matches(given: str, key: str | None = None) -> bool:
    expected = setup_code(key)
    normalized = re.sub(r"[\s-]", "", given or "").lower()
    return expected is not None and hmac.compare_digest(normalized.encode(), expected.replace("-", "").encode())
