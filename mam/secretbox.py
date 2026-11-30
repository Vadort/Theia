"""Chiffrement des secrets saisis dans l'interface et conservés en base (mot de passe du compte de service AD/LDAP).

Fernet (AES-128-CBC + HMAC-SHA256, bibliothèque `cryptography`) avec une clé dérivée de MAM_SECRET_KEY, fournie
par l'environnement (`.env`, secret Swarm `mam_secret_key`) et jamais stockée en base : une sauvegarde de la base
seule ne révèle pas le secret. Sans MAM_SECRET_KEY, l'enregistrement d'un secret est refusé (message explicite).

Rotation de MAM_SECRET_KEY : les secrets chiffrés avec l'ancienne clé deviennent illisibles ; il faut les saisir
de nouveau dans l'interface (docs/installation.md, « Secrets »)."""
import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from mam.config import get_settings

PREFIX = "fernet1:"
MIN_KEY_LENGTH = 32


class SecretKeyMissing(Exception):
    """MAM_SECRET_KEY absente ou trop courte."""


class SecretUnreadable(Exception):
    """Secret chiffré avec une autre clé (rotation de MAM_SECRET_KEY) ou altéré."""


def key_status(key: str | None = None) -> str | None:
    """None si la clé est utilisable, sinon la raison (sans jamais afficher la clé)."""
    key = get_settings().secret_key if key is None else key
    if not key:
        return "MAM_SECRET_KEY absente : définir une clé aléatoire (scripts/install.sh la génère) puis redémarrer"
    if len(key) < MIN_KEY_LENGTH:
        return f"MAM_SECRET_KEY trop courte ({MIN_KEY_LENGTH} caractères au moins)"
    return None


def _fernet(key: str | None = None) -> Fernet:
    key = get_settings().secret_key if key is None else key
    problem = key_status(key)
    if problem:
        raise SecretKeyMissing(problem)
    derived = hashlib.sha256(b"theia-secretbox-v1:" + key.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(derived))


def encrypt(value: str, key: str | None = None) -> str:
    return PREFIX + _fernet(key).encrypt(value.encode()).decode()


def decrypt(token: str, key: str | None = None) -> str:
    if not token.startswith(PREFIX):
        raise SecretUnreadable("format de secret inconnu")
    try:
        return _fernet(key).decrypt(token[len(PREFIX):].encode()).decode()
    except InvalidToken as exc:
        raise SecretUnreadable("secret illisible avec la MAM_SECRET_KEY actuelle (clé changée ?) : le saisir de nouveau") from exc
