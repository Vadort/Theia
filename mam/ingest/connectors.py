"""Interface commune des connecteurs d'ingest et registre.

Ajouter un protocole = écrire une sous-classe de `StreamConnector` (flux reçu puis enregistré dans un
fichier) et l'enregistrer avec `register()`. Ni l'API, ni le modèle, ni le service d'enregistrement ne
changent : la configuration propre au protocole est validée par le connecteur et rangée dans `config`.

Un connecteur de flux décrit :
- la validation de ses paramètres (`validate`) et la partie publique de sa configuration ;
- la commande FFmpeg qui écoute, reçoit et enregistre le flux tel quel (`capture_args`, sans réencodage) ;
- l'interprétation des messages de son protocole (`diagnose`), pour signaler par exemple un refus de connexion.
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from mam.config import get_settings


class ConfigError(ValueError):
    """Paramètre de source invalide ; `field` désigne le champ fautif (pour l'interface)."""

    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class ValidatedConfig:
    listen_port: int | None
    config: dict                          # paramètres publics (renvoyés par l'API)
    secret: str | None = None             # jamais renvoyé ni journalisé
    keep_secret: bool = False             # True : conserver le secret déjà enregistré


@dataclass(frozen=True)
class CaptureSpec:
    """Ce que le service d'enregistrement exécute pour une source."""
    args: list[str]                       # arguments FFmpeg (sans « ffmpeg » ni options globales)
    secrets: list[str] = field(default_factory=list)   # valeurs à masquer dans les messages d'erreur
    # Source locale (ex. MXL) : commande dont la sortie standard alimente FFmpeg (« -i pipe:0 ») ; aussi le récepteur RTMP ; None pour un flux
    # réseau reçu directement par FFmpeg (SRT).
    feeder: list[str] | None = None
    # Avec une source locale : fin de l'enregistrement si rien n'est reçu pendant ce délai (écrivain arrêté).
    stall_seconds: int | None = None


class StreamConnector(ABC):
    protocol: str = ""
    label: str = ""
    transport: str = ""                   # « udp » ou « tcp » : port à ouvrir sur le serveur
    output_extension: str = ""            # fichier enregistré (sans réencodage)
    output_mime: str = ""
    # REC / STOP : l'écoute reste active et le flux reçu passe par un robinet (mam.ingest.gate) qui n'écrit qu'entre
    # REC et STOP ; `listen_args` remplace alors `capture_args` (sortie MPEG-TS sur un tube, sans limite de durée).
    gated: bool = False

    @abstractmethod
    def validate(self, data: dict, *, current: dict | None, has_secret: bool, ports_in_use: set[int]) -> ValidatedConfig:
        """Contrôle et normalise les paramètres saisis ; lève ConfigError."""

    @abstractmethod
    def capture_args(self, listen_port: int | None, config: dict, secret: str | None,
                     output_path: str, max_seconds: int, max_bytes: int | None) -> CaptureSpec:
        """Commande d'enregistrement : écoute, attend l'émetteur, enregistre jusqu'à sa déconnexion."""

    def listen_args(self, listen_port: int | None, config: dict, secret: str | None, output: str) -> CaptureSpec:
        """Connecteur à REC / STOP (`gated`) : écoute et copie du flux reçu vers `output` (tube), sans limite."""
        raise NotImplementedError

    def diagnose(self, stderr_line: str) -> str | None:
        """Message compréhensible pour une ligne d'erreur du protocole (None : ligne sans intérêt)."""
        return None

    def address_hint(self, host: str, listen_port: int | None, config: dict) -> str | None:
        """Adresse à donner à l'émetteur (affichée dans l'interface)."""
        return None

    def ports(self) -> tuple[int, int]:
        """Plage de ports ouverte pour ce protocole."""
        return port_range()

    def availability(self) -> tuple[bool, str | None]:
        """Réception possible dans ce service (outils, configuration) ? (False, raison) sinon."""
        return True, None

    def tls_ready(self) -> bool | None:
        """Certificat disponible dans ce service pour une réception chiffrée ; None : sans objet pour ce protocole."""
        return None

    def describe(self, config: dict) -> str:
        """Résumé lisible de la configuration (vérification d'une source)."""
        return ", ".join(f"{k} {v}" for k, v in config.items())


_REGISTRY: dict[str, StreamConnector] = {}


def register(connector: StreamConnector) -> StreamConnector:
    if not connector.protocol or connector.protocol in _REGISTRY:
        raise ValueError(f"protocole d'ingest invalide ou déjà enregistré : {connector.protocol!r}")
    _REGISTRY[connector.protocol] = connector
    return connector


def get_connector(protocol: str) -> StreamConnector:
    try:
        return _REGISTRY[protocol]
    except KeyError:
        raise ConfigError("protocol", f"protocole d'ingest inconnu : « {protocol} »") from None


def protocols() -> list[StreamConnector]:
    return list(_REGISTRY.values())


def port_range() -> tuple[int, int]:
    s = get_settings()
    return s.ingest_port_min, s.ingest_port_max


# Connecteurs fournis (import en fin de module : ils s'enregistrent eux-mêmes).
from mam.ingest import srt  # noqa: E402,F401,I001  (SRT en premier : protocole historique)
from mam.ingest import rtmp  # noqa: E402,F401
from mam.ingest import mxl  # noqa: E402,F401
