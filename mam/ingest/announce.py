"""Adresse annoncée aux émetteurs SRT (partie « hôte » de srt://HÔTE:PORT).

Le service API tourne dans un conteneur : ses interfaces (172.x, réseau Docker) ne sont jamais celles que
l'émetteur peut joindre, et il n'a pas à lire celles de l'hôte. L'adresse est donc choisie ainsi :

1. ``INGEST_PUBLIC_HOST`` s'il est renseigné (IP ou nom) : choix explicite, prioritaire. Indispensable
   lorsque le serveur a plusieurs interfaces, est derrière un NAT, ou en Swarm quand le nœud d'ingest
   (ports publiés en mode host) n'est pas celui par lequel on ouvre l'interface.
2. ``INGEST_BIND`` s'il désigne une IP précise (ni 0.0.0.0, ni ::) : les ports UDP ne sont publiés que sur
   cette IP, c'est la seule joignable.
3. Sinon, l'hôte de la page (en-tête Host) : l'adresse par laquelle l'utilisateur joint ce serveur, qui est
   aussi celle où les ports d'ingest sont publiés en Compose. Elle suit automatiquement un changement d'IP.
4. À défaut, le libellé ``IP_DU_SERVEUR`` à remplacer.

Aucune adresse n'est mémorisée : tout est recalculé à chaque requête.
"""
import ipaddress
import logging
import re

log = logging.getLogger(__name__)

PLACEHOLDER = "IP_DU_SERVEUR"
_HOSTNAME = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")


def _ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value.strip("[]"))
    except ValueError:
        return None


def valid_host(value: str | None) -> bool:
    """IP (v4/v6, adresse non « 0.0.0.0 ») ou nom d'hôte DNS ; rien d'autre (pas de port, schéma, espace)."""
    if not value:
        return False
    ip = _ip(value)
    if ip is not None:
        return not ip.is_unspecified
    return bool(_HOSTNAME.match(value))


def _fmt(host: str) -> str:
    ip = _ip(host)
    return f"[{ip}]" if ip is not None and ip.version == 6 else (str(ip) if ip is not None else host)


def announce_host(public_host: str | None, bind: str | None, request_host: str | None) -> tuple[str, str]:
    """Retourne (hôte à afficher, origine) ; origine ∈ config | bind | request | placeholder."""
    public_host = (public_host or "").strip()
    if valid_host(public_host):
        return _fmt(public_host), "config"
    if public_host:
        log.warning("INGEST_PUBLIC_HOST ignoré : IP ou nom d'hôte attendu (sans schéma ni port)")
    bind_ip = _ip((bind or "").strip())
    if bind_ip is not None and not bind_ip.is_unspecified and not bind_ip.is_loopback:
        return _fmt(str(bind_ip)), "bind"
    request_host = (request_host or "").strip()
    if valid_host(request_host):
        return _fmt(request_host), "request"
    return PLACEHOLDER, "placeholder"


def announce_note(bind: str | None, origin: str) -> str | None:
    """Avertissement à afficher avec l'adresse quand elle risque de ne pas être joignable."""
    bind_ip = _ip((bind or "").strip())
    if bind_ip is not None and bind_ip.is_loopback:
        return ("Ports d'ingest publiés sur la boucle locale (INGEST_BIND=127.0.0.1) : seul un émetteur situé sur "
                "ce serveur peut se connecter. Pour le réseau : INGEST_BIND=0.0.0.0 et pare-feu UDP à ouvrir.")
    if origin == "placeholder":
        return "Adresse du serveur inconnue : remplacez IP_DU_SERVEUR ou renseignez INGEST_PUBLIC_HOST."
    return None
