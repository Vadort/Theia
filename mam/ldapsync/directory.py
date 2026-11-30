"""Accès à l'annuaire AD/LDAP (ldap3) : connexion chiffrée, lecture des comptes, vérification d'un mot de passe.

Toujours chiffré (LDAPS ou StartTLS) avec vérification du certificat et du nom du serveur. Les erreurs sont
traduites en messages compréhensibles (DirectoryError) ; aucun mot de passe n'apparaît dans les messages."""
import re
import ssl
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field

from ldap3 import BASE, SUBTREE, Connection, Server, Tls
from ldap3.core import exceptions as lx

from mam.config import get_settings
from mam.ldapsync import norm_dn

PAGE_SIZE = 500


class DirectoryError(Exception):
    """Erreur de connexion, de chiffrement, d'authentification du compte de service ou de recherche."""

    def __init__(self, step: str, message: str):
        super().__init__(message)
        self.step = step          # connect | tls | bind | search
        self.message = message


class DirectoryUnavailable(DirectoryError):
    """Annuaire injoignable (réseau, délai, chiffrement) : à distinguer d'un mot de passe refusé."""


@dataclass
class DirUser:
    external_id: str
    dn: str
    username: str | None
    email: str | None
    groups: set[str] = field(default_factory=set)   # DN normalisés (norm_dn)


def _first(raw: dict, attr: str) -> bytes | None:
    if not attr:
        return None
    for k, v in raw.items():
        if k.lower() == attr.lower() and v:
            return v[0] if isinstance(v, list) else v
    return None


def _all(raw: dict, attr: str) -> list[bytes]:
    if not attr:
        return []
    for k, v in raw.items():
        if k.lower() == attr.lower():
            return list(v or [])
    return []


def stable_id(value: bytes | str | None) -> str | None:
    """objectGUID (16 octets, ordre AD) ou entryUUID (texte) → UUID en minuscules ; autre valeur → hexadécimal."""
    if value is None:
        return None
    if isinstance(value, str):
        value = value.encode()
    try:
        return str(uuid.UUID(value.decode("ascii").strip("{} ")))
    except (UnicodeDecodeError, ValueError):
        pass
    if len(value) == 16:
        return str(uuid.UUID(bytes_le=value))
    return value.hex() if value else None


def _text(value: bytes | None) -> str | None:
    if value is None:
        return None
    try:
        return value.decode("utf-8").strip() or None
    except UnicodeDecodeError:
        return None


def _explain_open(exc: Exception, cfg: dict) -> DirectoryUnavailable:
    text = str(exc)
    low = text.lower()
    where = f"{cfg['host']}:{cfg['port']}"
    if "hostname" in low and "mismatch" in low or "doesn't match" in low or "does not match" in low:
        return DirectoryUnavailable("tls", f"le certificat de {where} ne correspond pas au nom « {cfg['host']} » : "
                                           "utiliser le nom DNS présent dans le certificat")
    if "certificate verify failed" in low or "certificate" in low and "verify" in low:
        m = re.search(r"certificate verify failed: ([^(]+?)\s*\(", text)
        reason = m.group(1).strip() if m else "autorité inconnue ou certificat expiré"
        return DirectoryUnavailable("tls", f"certificat du serveur {where} refusé ({reason}) : fournir le certificat "
                                           "de l'autorité (PEM) dans la configuration, ou faire corriger le certificat")
    if "hostname" in low or "doesn't match" in low or "does not match" in low:
        return DirectoryUnavailable("tls", f"le certificat de {where} ne correspond pas au nom « {cfg['host']} » : "
                                           "utiliser le nom DNS présent dans le certificat")
    # Plusieurs adresses essayées (IPv6 puis IPv4) : une erreur TLS sur l'une prime sur un refus sur l'autre.
    if ("wrong version number" in low or "unknown protocol" in low or "ssl wrapping error" in low
            or "eof occurred" in low or "ssl" in low and "handshake" in low):
        return DirectoryUnavailable("tls", f"échec de la négociation TLS avec {where} : port ou chiffrement "
                                           "incorrect ? (LDAPS : 636 ; StartTLS : 389)")
    if "timed out" in low or "timeout" in low:
        return DirectoryUnavailable("connect", f"{where} ne répond pas (délai dépassé) : adresse, port ou pare-feu")
    if "refused" in low:
        return DirectoryUnavailable("connect", f"connexion refusée par {where} : port ou service LDAP arrêté")
    if "name or service not known" in low or "nodename nor servname" in low or "getaddrinfo" in low or "no address" in low:
        return DirectoryUnavailable("connect", f"nom « {cfg['host']} » introuvable (DNS)")
    return DirectoryUnavailable("connect", f"connexion impossible à {where}")


def _server(cfg: dict) -> Server:
    timeout = get_settings().ldap_timeout_seconds
    tls = Tls(validate=ssl.CERT_REQUIRED, ca_certs_data=cfg.get("ca_cert") or None,
              version=None, ssl_options=None)
    return Server(cfg["host"], port=int(cfg["port"]), use_ssl=cfg["encryption"] == "ldaps", tls=tls,
                  connect_timeout=timeout, get_info="NO_INFO")


def connect(cfg: dict, user: str, password: str) -> Connection:
    """Connexion chiffrée et authentifiée (bind). Lève DirectoryUnavailable (réseau, TLS) ou DirectoryError
    (identifiants refusés : step « bind »)."""
    if not password:
        # Un bind sans mot de passe serait « anonyme » et réussirait : toujours refusé.
        raise DirectoryError("bind", "mot de passe vide refusé")
    conn = Connection(_server(cfg), user=user, password=password, auto_bind="NONE", raise_exceptions=True,
                      read_only=True, receive_timeout=get_settings().ldap_timeout_seconds, auto_referrals=False)
    try:
        conn.open()
        if cfg["encryption"] == "starttls":
            try:
                conn.start_tls()
            except (lx.LDAPStartTLSError, lx.LDAPSocketOpenError, lx.LDAPSocketReceiveError) as exc:
                raise _explain_open(exc, cfg) if "certificate" in str(exc).lower() or "hostname" in str(exc).lower() \
                    else DirectoryUnavailable("tls", f"StartTLS refusé par {cfg['host']}:{cfg['port']} "
                                                     "(serveur sans StartTLS, ou port LDAPS : choisir « LDAPS »)") from exc
            except lx.LDAPOperationResult as exc:
                raise DirectoryUnavailable("tls", f"StartTLS refusé par le serveur ({exc.description})") from exc
        conn.bind()
    except lx.LDAPInvalidCredentialsResult as exc:
        _close(conn)
        raise DirectoryError("bind", "identifiant ou mot de passe refusé par l'annuaire") from exc
    except (lx.LDAPSocketOpenError, lx.LDAPSocketReceiveError, lx.LDAPCommunicationError, OSError) as exc:
        _close(conn)
        raise _explain_open(exc, cfg) from exc
    except DirectoryError:
        _close(conn)
        raise
    except lx.LDAPOperationResult as exc:
        _close(conn)
        raise DirectoryError("bind", f"authentification refusée par l'annuaire ({exc.description})") from exc
    except lx.LDAPException as exc:
        _close(conn)
        raise DirectoryUnavailable("connect", f"erreur LDAP : {type(exc).__name__}") from exc
    return conn


def _close(conn: Connection) -> None:
    try:
        conn.unbind()
    except Exception:  # noqa: BLE001
        pass


def _attrs(cfg: dict) -> list[str]:
    a = cfg["attributes"]
    return [x for x in (a["id"], a["username"], a.get("email"), a.get("groups")) if x]


def _search_error(exc: Exception, cfg: dict) -> DirectoryError:
    if isinstance(exc, lx.LDAPNoSuchObjectResult):
        return DirectoryError("search", f"base DN « {cfg['base_dn']} » introuvable dans l'annuaire")
    if isinstance(exc, lx.LDAPInvalidFilterError):
        return DirectoryError("search", "filtre de recherche refusé : vérifier sa syntaxe")
    if isinstance(exc, (lx.LDAPSocketReceiveError, lx.LDAPSocketOpenError, lx.LDAPCommunicationError)):
        return DirectoryUnavailable("search", "l'annuaire a cessé de répondre pendant la recherche")
    if isinstance(exc, lx.LDAPOperationResult):
        return DirectoryError("search", f"recherche refusée par l'annuaire ({exc.description})")
    return DirectoryError("search", f"recherche impossible : {type(exc).__name__}")


def _to_user(entry: dict, cfg: dict) -> DirUser | None:
    if entry.get("type") != "searchResEntry":
        return None          # références (AD) : ignorées
    raw = entry.get("raw_attributes") or {}
    a = cfg["attributes"]
    groups = {norm_dn(g) for g in (_text(v) for v in _all(raw, a.get("groups"))) if g}
    return DirUser(external_id=stable_id(_first(raw, a["id"])) or "", dn=entry["dn"],
                   username=_text(_first(raw, a["username"])), email=_text(_first(raw, a.get("email"))),
                   groups=groups)


def iter_users(conn: Connection, cfg: dict, limit: int | None = None) -> Iterator[DirUser]:
    """Comptes correspondant au filtre sous la base DN (recherche paginée). Lève DirectoryError."""
    try:
        if limit:
            conn.search(cfg["base_dn"], cfg["user_filter"], SUBTREE, attributes=_attrs(cfg), size_limit=limit)
            entries = conn.response or []
        else:
            entries = conn.extend.standard.paged_search(cfg["base_dn"], cfg["user_filter"], SUBTREE,
                                                        attributes=_attrs(cfg), paged_size=PAGE_SIZE, generator=True)
        for entry in entries:
            u = _to_user(entry, cfg)
            if u is not None:
                yield u
    except lx.LDAPSizeLimitExceededResult:
        for entry in conn.response or []:
            u = _to_user(entry, cfg)
            if u is not None:
                yield u
    except lx.LDAPException as exc:
        raise _search_error(exc, cfg) from exc


def check_password(cfg: dict, dn: str, password: str) -> bool:
    """Mot de passe d'un compte synchronisé : bind avec son DN, puis relecture de sa propre entrée avec le filtre
    configuré (un compte sorti du périmètre, ou désactivé dans AD, est refusé). Lève DirectoryUnavailable si
    l'annuaire est injoignable."""
    try:
        conn = connect(cfg, dn, password)
    except DirectoryUnavailable:
        raise
    except DirectoryError:
        return False
    try:
        conn.search(dn, cfg["user_filter"], BASE, attributes=["1.1"])
        return bool([e for e in (conn.response or []) if e.get("type") == "searchResEntry"])
    except lx.LDAPNoSuchObjectResult:
        return False
    except (lx.LDAPSocketReceiveError, lx.LDAPSocketOpenError, lx.LDAPCommunicationError) as exc:
        raise DirectoryUnavailable("search", "l'annuaire a cessé de répondre") from exc
    except lx.LDAPException:
        return False
    finally:
        _close(conn)
