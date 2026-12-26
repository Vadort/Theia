"""Paramètres d'un stockage SMB ou NFS : validation stricte et construction de la commande de montage.

Les options de montage sont construites ici à partir de champs validés : aucune option libre n'est
acceptée (une virgule ou un « = » dans une valeur pourrait sinon ajouter des options arbitraires)."""
import ipaddress
import re
from dataclasses import dataclass

PROTOCOLS = ("smb", "nfs")
SMB_VERSIONS = ("3.1.1", "3.0", "2.1")
NFS_VERSIONS = ("4.2", "4.1", "4", "3")
HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
SHARE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.$-]{0,79}$")              # nom de partage SMB
EXPORT_RE = re.compile(r"^/[A-Za-z0-9 _./-]{0,254}$")                        # chemin d'export NFS
SUBDIR_RE = re.compile(r"^[A-Za-z0-9 _.@()+-]+(/[A-Za-z0-9 _.@()+-]+)*$")   # sous-dossier relatif
USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.@-]{0,63}$")
DOMAIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$")
MOUNT_UID = MOUNT_GID = 10001                                                 # utilisateur des services de Theia


class SpecError(ValueError):
    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class StorageSpec:
    protocol: str
    host: str
    share: str
    options: dict
    read_only: bool


def _choice(value, allowed, field, default):
    value = default if value in (None, "") else value
    if value not in allowed:
        raise SpecError(field, f"valeur autorisée : {', '.join(allowed)}")
    return value


def validate_host(host) -> str:
    if not isinstance(host, str) or not host.strip():
        raise SpecError("host", "adresse du serveur obligatoire")
    host = host.strip()
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if not HOSTNAME_RE.fullmatch(host):
            raise SpecError("host", "nom d'hôte ou adresse IP invalide") from None
        return host.lower()
    if ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_link_local:
        raise SpecError("host", "adresse non autorisée (boucle locale, multidiffusion…)")
    return str(ip)


def validate_subdir(value, field="subdir") -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise SpecError(field, "texte attendu")
    value = value.strip().strip("/")
    if not value:
        return None
    if len(value) > 200 or not SUBDIR_RE.fullmatch(value) or any(p in (".", "..") for p in value.split("/")):
        raise SpecError(field, "sous-dossier invalide (lettres, chiffres, espaces, _ . - @ ( ) +, séparés par /)")
    return value


def validate(protocol, host, share, options: dict | None, read_only) -> StorageSpec:
    if protocol not in PROTOCOLS:
        raise SpecError("protocol", "protocole : smb ou nfs")
    host = validate_host(host)
    options = options or {}
    if not isinstance(options, dict):
        raise SpecError("options", "objet attendu")
    if not isinstance(read_only, bool):
        raise SpecError("read_only", "booléen attendu")
    if not isinstance(share, str):
        raise SpecError("share", "texte attendu")
    share = share.strip()
    if protocol == "smb":
        share = share.strip("/\\")
        if not SHARE_RE.fullmatch(share):
            raise SpecError("share", "nom de partage SMB invalide (ex. « videos »)")
        clean = {"version": _choice(options.get("version"), SMB_VERSIONS, "version", "3.1.1")}
        user = (options.get("username") or "").strip()
        if user:
            if not USER_RE.fullmatch(user):
                raise SpecError("username", "identifiant SMB invalide")
            clean["username"] = user
            domain = (options.get("domain") or "").strip()
            if domain:
                if not DOMAIN_RE.fullmatch(domain):
                    raise SpecError("domain", "domaine invalide")
                clean["domain"] = domain
    else:
        if not EXPORT_RE.fullmatch(share) or "/../" in f"{share}/" or "/./" in f"{share}/":
            raise SpecError("share", "chemin d'export NFS invalide (ex. « /exports/videos »)")
        clean = {"version": _choice(options.get("version"), NFS_VERSIONS, "version", "4.1")}
    return StorageSpec(protocol, host, share, clean, read_only)


def mount_command(spec: StorageSpec, target: str, credentials_file: str | None) -> list[str]:
    """Commande `mount` (arguments séparés). Toujours nosuid, nodev, noexec ; lecture seule par défaut."""
    common = ["ro" if spec.read_only else "rw", "nosuid", "nodev", "noexec"]
    if spec.protocol == "smb":
        # nohandlecache : sans elle, un Samba 4.22 ou plus laisse le client garder la liste d'un dossier sans limite de temps, et un
        # fichier déposé autrement que par SMB (NFS, directement sur le NAS) reste invisible.
        opts = [*common, f"vers={spec.options['version']}", f"uid={MOUNT_UID}", f"gid={MOUNT_GID}",
                "file_mode=0640", "dir_mode=0750", "iocharset=utf8", "soft", "echo_interval=15", "noperm", "nohandlecache"]
        opts += [f"credentials={credentials_file}"] if credentials_file else ["guest"]
        return ["mount", "-t", "cifs", f"//{spec.host}/{spec.share}", target, "-o", ",".join(opts)]
    vers = spec.options["version"]
    opts = [*common, f"vers={vers}", "soft", "timeo=150", "retrans=3"]
    if vers == "3":
        opts.append("nolock")                                   # pas de rpc.statd dans le conteneur
    return ["mount", "-t", "nfs", f"{spec.host}:{spec.share}", target, "-o", ",".join(opts)]


def credentials_file_content(username: str, password: str, domain: str | None) -> str:
    """Format attendu par mount.cifs (credentials=). Refuse les retours à la ligne (injection de lignes)."""
    for field, value in (("username", username), ("password", password), ("domain", domain or "")):
        if "\n" in value or "\r" in value or "\x00" in value:
            raise SpecError(field, "caractère non autorisé")
    lines = [f"username={username}", f"password={password}"]
    if domain:
        lines.append(f"domain={domain}")
    return "\n".join(lines) + "\n"
