"""Connecteur RTMP : OBS, vMix, drones, applications de téléphone. Theia écoute sur un port TCP ; l'émetteur envoie son flux avec
la clé de la source. Récepteur : mam.ingest.rtmp_server (la clé y est vérifiée avant toute image). Le flux est enregistré tel quel
en MPEG-TS, comme en SRT.

RTMP n'est pas chiffré : la clé et les images circulent en clair. Réseau interne ou VPN ; sinon, préférer SRT."""
import os
import re
import sys

from mam.config import get_settings
from mam.ingest.connectors import CaptureSpec, ConfigError, StreamConnector, ValidatedConfig, register

APP = "live"
RECEIVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rtmp_server.py")   # autonome : bibliothèque standard seulement
KEY_RE = re.compile(r"[A-Za-z0-9_-]{16,64}")


class RtmpConnector(StreamConnector):
    protocol = "rtmp"
    label = "RTMP"
    transport = "tcp"
    output_extension, output_mime = "ts", "video/mp2t"
    gated = True

    def ports(self):
        s = get_settings()
        return s.ingest_rtmp_port_min, s.ingest_rtmp_port_max

    def validate(self, data, *, current, has_secret, ports_in_use):
        lo, hi = self.ports()
        port = data.get("port")
        if isinstance(port, bool) or not isinstance(port, int):
            raise ConfigError("port", "nombre entier attendu")
        if not lo <= port <= hi:
            raise ConfigError("port", f"port hors de la plage ouverte pour l'ingest ({lo}–{hi})")
        if port in ports_in_use:
            raise ConfigError("port", f"port {port} déjà utilisé par une autre source")
        key = data.get("passphrase")
        if key in (None, ""):
            if not has_secret:
                raise ConfigError("passphrase", "clé de flux obligatoire")
            return ValidatedConfig(listen_port=port, config={}, keep_secret=True)
        if not isinstance(key, str) or not KEY_RE.fullmatch(key):
            raise ConfigError("passphrase", "clé de flux de 16 à 64 caractères : lettres sans accent, chiffres, - et _")
        return ValidatedConfig(listen_port=port, config={}, secret=key)

    def _spec(self, listen_port, secret, output_args):
        return CaptureSpec(
            args=["-analyzeduration", "3000000", "-probesize", "5000000", "-f", "flv", "-i", "pipe:0",
                  "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy", *output_args],
            secrets=[secret] if secret else [],
            feeder=[sys.executable, "-I", RECEIVER, "--port", str(int(listen_port)), f"--key={secret or ''}"])

    def capture_args(self, listen_port, config, secret, output_path, max_seconds, max_bytes):
        return self._spec(listen_port, secret, ["-t", str(int(max_seconds)), *(["-fs", str(int(max_bytes))] if max_bytes else []),
                                                "-flush_packets", "1", "-f", "mpegts", output_path])

    def listen_args(self, listen_port, config, secret, output):
        return self._spec(listen_port, secret, ["-flush_packets", "1", "-f", "mpegts", output])

    def describe(self, config):
        return "clé de flux exigée, flux non chiffré"

    def diagnose(self, line):
        if "clé de flux incorrecte" in line or "flux envoyé sans clé" in line:
            return "connexion refusée : clé de flux incorrecte côté émetteur"
        if "émetteur muet" in line:
            return "émetteur muet : flux terminé"
        if "écoute impossible" in line:
            return "port déjà utilisé sur le serveur"
        return None

    def address_hint(self, host, listen_port, config):
        return f"rtmp://{host}{'' if listen_port == 1935 else f':{listen_port}'}/{APP}"


register(RtmpConnector())
