"""Synchronisation des utilisateurs depuis Active Directory / LDAP.

- Configuration modifiable depuis l'interface (administrateurs), conservée en base (`app_settings`, clé « ldap ») ;
  le mot de passe du compte de service est chiffré à part (clé « ldap_secret », mam.secretbox), jamais renvoyé.
- Chiffrement obligatoire : LDAPS ou StartTLS, certificat du serveur vérifié (autorité système ou certificat
  d'autorité fourni). Aucune connexion LDAP en clair.
- Comptes synchronisés : origine « ldap », mot de passe vérifié par l'annuaire à chaque connexion (bind), jamais
  stocké. Correspondance par identifiant stable (objectGUID, entryUUID) : pas de doublon.
- Exécution : worker indexer (mam.ldapsync.scheduler), une fois par jour par défaut, ou à la demande.
"""
import re
from dataclasses import dataclass

from sqlalchemy.orm import Session

from mam.models import AppSetting

SETTINGS_KEY = "ldap"
SECRET_KEY = "ldap_secret"
REQUEST_KEY = "mam:ldap:sync:request"       # demande de synchronisation manuelle (Redis)
LOCK_KEY = "mam:ldap:sync:lock"             # une seule synchronisation à la fois, même avec plusieurs workers
LOCK_SECONDS = 120                          # renouvelé pendant l'exécution
STALE_SECONDS = 600                         # exécution sans signe de vie : interrompue (service arrêté)
PASSWORD_MARKER = "!ldap"                   # mot de passe local inutilisable : vérifié par l'annuaire

ENCRYPTIONS = ("ldaps", "starttls")
MISSING_RULES = ("flag", "disable")
AD_FILTER = "(&(objectCategory=person)(objectClass=user)(!(userAccountControl:1.2.840.113556.1.4.803:=2)))"
PRESETS = {
    "ad": {"label": "Active Directory", "port_ldaps": 636, "port_starttls": 389, "user_filter": AD_FILTER,
           "attributes": {"id": "objectGUID", "username": "sAMAccountName", "email": "mail", "groups": "memberOf"}},
    "openldap": {"label": "OpenLDAP", "port_ldaps": 636, "port_starttls": 389, "user_filter": "(objectClass=inetOrgPerson)",
                 "attributes": {"id": "entryUUID", "username": "uid", "email": "mail", "groups": "memberOf"}},
}
DIRECTORY_TYPES = ("", "ad", "openldap", "custom")      # « » : pas encore choisi (interface)
DEFAULTS = {
    "directory_type": "", "enabled": False, "host": "", "port": 636, "encryption": "ldaps", "ca_cert": "", "base_dn": "", "bind_dn": "",
    "user_filter": AD_FILTER, "attributes": dict(PRESETS["ad"]["attributes"]), "interval_minutes": 1440,
    "missing_rule": "flag", "missing_max_percent": 20, "group_mappings": [],
}
HOST_RE = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
                     r"|^\d{1,3}(?:\.\d{1,3}){3}$|^\[?[0-9A-Fa-f:]{2,39}\]?$")
ATTR_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}$|^\d+(?:\.\d+)+$")


@dataclass
class ConfigError(Exception):
    field: str
    message: str

    def __str__(self) -> str:
        return f"{self.field} : {self.message}"


def _dn_ok(value: str) -> bool:
    from ldap3.utils.dn import parse_dn
    try:
        return bool(parse_dn(compact_dn(value)))
    except Exception:  # noqa: BLE001 - toute erreur d'analyse : DN invalide
        return False


def filter_ok(value: str) -> bool:
    """Filtre LDAP plausible : entre parenthèses, équilibré, sans caractère de contrôle."""
    if not (value.startswith("(") and value.endswith(")")) or any(ord(c) < 32 for c in value):
        return False
    depth = 0
    for c in value:
        depth += c == "("
        depth -= c == ")"
        if depth < 0:
            return False
    return depth == 0


def validate(raw: dict) -> dict:
    """Configuration complète et vérifiée (lève ConfigError avec le champ en cause). Les contrôles de connexion
    (serveur joignable, certificat, compte de service, base DN) sont faits par « Tester la connexion »."""
    cfg = {**DEFAULTS, **{k: v for k, v in raw.items() if k in DEFAULTS}}
    cfg["host"] = str(cfg["host"] or "").strip()
    cfg["base_dn"] = compact_dn(str(cfg["base_dn"] or ""))
    cfg["bind_dn"] = compact_dn(str(cfg["bind_dn"] or ""))
    cfg["user_filter"] = str(cfg["user_filter"] or "").strip()
    cfg["ca_cert"] = str(cfg["ca_cert"] or "").strip()
    if not cfg["host"] or len(cfg["host"]) > 253 or not HOST_RE.match(cfg["host"]):
        raise ConfigError("host", "adresse du serveur invalide (nom DNS ou adresse IP, sans « ldap:// » ni port)")
    if not isinstance(cfg["port"], int) or not 1 <= cfg["port"] <= 65535:
        raise ConfigError("port", "port entre 1 et 65535 (636 pour LDAPS, 389 pour StartTLS)")
    if cfg["directory_type"] not in DIRECTORY_TYPES:
        raise ConfigError("directory_type", "type d'annuaire : Active Directory, OpenLDAP ou autre")
    if cfg["encryption"] not in ENCRYPTIONS:
        raise ConfigError("encryption", "chiffrement : « ldaps » ou « starttls » (aucune connexion en clair)")
    if cfg["ca_cert"]:
        from cryptography import x509
        try:
            x509.load_pem_x509_certificates(cfg["ca_cert"].encode())
        except ValueError as exc:
            raise ConfigError("ca_cert", "certificat d'autorité illisible : coller le certificat au format PEM "
                                         "(-----BEGIN CERTIFICATE----- …)") from exc
        if len(cfg["ca_cert"]) > 64 * 1024:
            raise ConfigError("ca_cert", "certificat trop long (64 Ko au plus)")
    if not cfg["base_dn"] or len(cfg["base_dn"]) > 1024 or not _dn_ok(cfg["base_dn"]):
        raise ConfigError("base_dn", "base DN invalide, ex. « OU=Utilisateurs,DC=exemple,DC=local »")
    bind = cfg["bind_dn"]
    if not bind or len(bind) > 1024 or ("=" in bind and not _dn_ok(bind)) or ("=" not in bind and "@" not in bind):
        raise ConfigError("bind_dn", "compte de service : DN (« CN=svc-theia,OU=Services,DC=exemple,DC=local ») "
                                     "ou nom principal (« svc-theia@exemple.local »)")
    if not cfg["user_filter"] or len(cfg["user_filter"]) > 2048 or not filter_ok(cfg["user_filter"]):
        raise ConfigError("user_filter", "filtre LDAP invalide : entre parenthèses et équilibré, ex. "
                                         "« (objectClass=user) »")
    attrs = cfg["attributes"] if isinstance(cfg["attributes"], dict) else {}
    out = {}
    for key, label, required in (("id", "identifiant stable", True), ("username", "identifiant de connexion", True),
                                 ("email", "e-mail", False), ("groups", "groupes", False)):
        v = str(attrs.get(key) or "").strip()
        if not v and not required:
            out[key] = ""
            continue
        if not ATTR_RE.match(v):
            raise ConfigError(f"attributes.{key}", f"attribut LDAP « {label} » invalide (ex. sAMAccountName, mail)")
        out[key] = v
    cfg["attributes"] = out
    if not isinstance(cfg["interval_minutes"], int) or not 15 <= cfg["interval_minutes"] <= 10080:
        raise ConfigError("interval_minutes", "fréquence entre 15 minutes et 7 jours (10080 minutes)")
    if cfg["missing_rule"] not in MISSING_RULES:
        raise ConfigError("missing_rule", "règle des comptes absents : « flag » (signaler) ou « disable » (désactiver)")
    if not isinstance(cfg["missing_max_percent"], int) or not 1 <= cfg["missing_max_percent"] <= 100:
        raise ConfigError("missing_max_percent", "seuil de protection entre 1 et 100 %")
    maps, seen = [], set()
    for i, m in enumerate(cfg["group_mappings"] or []):
        dn = compact_dn(str((m or {}).get("ldap_dn") or ""))
        gid = str((m or {}).get("group_id") or "").strip()
        if not dn or len(dn) > 1024 or not _dn_ok(dn):
            raise ConfigError(f"group_mappings.{i}.ldap_dn", "DN du groupe de l'annuaire invalide")
        if not gid:
            raise ConfigError(f"group_mappings.{i}.group_id", "groupe Theia obligatoire")
        if (norm_dn(dn), gid) in seen:
            raise ConfigError(f"group_mappings.{i}.ldap_dn", "correspondance en double")
        seen.add((norm_dn(dn), gid))
        maps.append({"ldap_dn": dn, "group_id": gid})
    if len(maps) > 200:
        raise ConfigError("group_mappings", "200 correspondances au plus")
    if maps and not out["groups"]:
        raise ConfigError("attributes.groups", "attribut des groupes requis pour les correspondances (ex. memberOf)")
    cfg["group_mappings"] = maps
    cfg["enabled"] = bool(cfg["enabled"])
    return cfg


def compact_dn(dn: str) -> str:
    """Espaces autour des séparateurs non échappés retirés (« CN=Régie, OU=Groupes », forme courante dans AD)."""
    return re.sub(r"(?<!\\)\s*([,=+])\s*", r"\1", dn.strip())


def norm_dn(dn: str) -> str:
    """DN comparable : attributs et valeurs en minuscules, sans espaces autour des séparateurs."""
    from ldap3.utils.dn import parse_dn
    compact = compact_dn(dn)
    try:
        return ",".join(f"{a.strip().lower()}={v.strip().lower()}" for a, v, _ in parse_dn(compact))
    except Exception:  # noqa: BLE001
        return compact.lower()


def load_config(db: Session) -> dict:
    """Configuration enregistrée (valeurs par défaut sinon), sans le secret."""
    row = db.get(AppSetting, SETTINGS_KEY)
    return {**DEFAULTS, **(row.value if row else {})}


def load_secret(db: Session) -> str | None:
    """Mot de passe du compte de service, déchiffré (None s'il n'est pas défini). Lève secretbox.SecretKeyMissing
    ou SecretUnreadable si la clé manque ou a changé."""
    from mam import secretbox
    row = db.get(AppSetting, SECRET_KEY)
    token = (row.value or {}).get("token") if row else None
    return secretbox.decrypt(token) if token else None


def secret_set(db: Session) -> bool:
    row = db.get(AppSetting, SECRET_KEY)
    return bool(row and (row.value or {}).get("token"))


def configured(cfg: dict) -> bool:
    return bool(cfg.get("host") and cfg.get("base_dn") and cfg.get("bind_dn"))
