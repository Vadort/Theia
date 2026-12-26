"""Double authentification : code à 6 chiffres d'une application (TOTP, RFC 6238), réglée dans Paramètres → Connexions.

Désactivée par défaut. Le secret est chiffré en base (mam.secretbox) ; un code ne sert qu'une fois ; les codes de secours,
à usage unique, ne sont gardés que sous forme d'empreinte. Une connexion d'entreprise (mam.oidc) n'est pas concernée : son
fournisseur s'en charge. Les tokens d'API non plus."""
import base64
import hashlib
import hmac
import re
import secrets
import struct
import time
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.orm import Session

from mam import secretbox
from mam.auth import utcnow
from mam.models import AppSetting, User

SETTING_KEY = "two_factor"
POLICIES = ("off", "optional", "admins", "all")
PERIOD, DIGITS, WINDOW = 30, 6, 1        # une période d'avance ou de retard acceptée (horloge du téléphone)
RECOVERY_CODES = 10


def get_policy(db: Session) -> str:
    row = db.get(AppSetting, SETTING_KEY)
    value = (row.value or {}).get("policy") if row else None
    return value if value in POLICIES else "off"


def required(policy: str, user: User) -> bool:
    """Ce compte doit-il activer la double authentification ?"""
    return user.auth_source != "oidc" and (policy == "all" or (policy == "admins" and user.is_admin))


def asked(policy: str, user: User) -> bool:
    """Un code est-il demandé à la connexion de ce compte ?"""
    return policy != "off" and user.totp_enabled


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode()


def code_at(secret: str, step: int) -> str:
    digest = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 15
    return str((struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 10 ** DIGITS).zfill(DIGITS)


def otpauth_uri(secret: str, username: str) -> str:
    return f"otpauth://totp/Theia:{quote(username, safe='')}?secret={secret}&issuer=Theia&algorithm=SHA1&digits={DIGITS}&period={PERIOD}"


def _recovery_hash(code: str) -> str:
    return hashlib.sha256(re.sub(r"[\s-]", "", code).upper().encode()).hexdigest()


def new_recovery_codes() -> tuple[list[str], list[str]]:
    """Codes de secours en clair (affichés une fois) et leurs empreintes."""
    raw = [base64.b32encode(secrets.token_bytes(10)).decode() for _ in range(RECOVERY_CODES)]
    return ["-".join(c[i:i + 4] for i in range(0, 16, 4)) for c in raw], [_recovery_hash(c) for c in raw]


def check(db: Session, user: User, code: str, *, recovery: bool = True) -> str | None:
    """« totp », « recovery », ou None si le code est refusé. Le code accepté est consommé : à valider (commit) par l'appelant.
    Compte verrouillé jusque-là : le même code présenté deux fois en même temps n'est accepté qu'une fois."""
    user = db.scalar(select(User).where(User.id == user.id).with_for_update().execution_options(populate_existing=True))
    if user is None or not user.totp_secret:
        return None
    given = re.sub(r"[\s-]", "", code or "")
    if re.fullmatch(r"[0-9]{6}", given):
        secret, now = secretbox.decrypt(user.totp_secret), int(time.time()) // PERIOD
        for step in range(now - WINDOW, now + WINDOW + 1):
            if step > (user.totp_last_step or 0) and hmac.compare_digest(code_at(secret, step), given):
                user.totp_last_step = step
                return "totp"
        return None
    if recovery and given and (digest := _recovery_hash(given)) in (user.totp_recovery or []):
        user.totp_recovery = [c for c in user.totp_recovery if c != digest]
        return "recovery"
    return None


def enable(user: User) -> list[str]:
    codes, user.totp_recovery = new_recovery_codes()
    user.totp_enabled_at = utcnow()
    return codes


def clear(user: User) -> None:
    user.totp_secret = user.totp_enabled_at = user.totp_last_step = user.totp_recovery = None
