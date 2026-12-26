"""Connecteur SRT (Secure Reliable Transport) : Theia écoute (mode listener, ou rendez-vous) sur un port UDP ; l'émetteur
(encodeur, OBS, FFmpeg…) s'y connecte en mode caller avec la même phrase secrète. Le flux MPEG-TS reçu est
enregistré tel quel (sans réencodage) ; les dérivés sont produits ensuite par les workers habituels.

Chiffrement obligatoire : sans phrase secrète, n'importe quelle machine du réseau pourrait déposer des
médias. Phrase de 10 à 79 caractères (limites du protocole SRT), clé AES de 128, 192 ou 256 bits."""
import os
import re
import sys

from mam.ingest.connectors import CaptureSpec, ConfigError, StreamConnector, ValidatedConfig, port_range, register

LATENCY_MIN_MS, LATENCY_MAX_MS, LATENCY_DEFAULT_MS = 20, 8000, 120
KEY_LENGTHS = (16, 24, 32)


def _int(data: dict, name: str, default=None) -> int:
    value = data.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(name, "nombre entier attendu")
    return value


RENDEZVOUS_HINTS = {
    "phrase secrète différente": "rendez-vous refusé : la phrase secrète n'est pas la même des deux côtés",
    "chiffrement absent": "rendez-vous refusé : l'autre côté n'utilise pas de chiffrement",
    "injoignable": "en attente de l'autre côté : il doit être en mode rendez-vous, sur le même port, vers l'adresse de Theia",
    "introuvable": "nom de l'autre équipement introuvable (DNS)",
    "inutilisable": "port déjà utilisé sur le serveur",
    "absente": "bibliothèque SRT absente du service d'ingest : mode rendez-vous impossible"}
RECEIVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "srt_rendezvous.py")   # autonome, lancé seul
HOST_RE = re.compile(r"(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*")


class SrtConnector(StreamConnector):
    protocol = "srt"
    label = "SRT (Secure Reliable Transport)"
    transport = "udp"
    output_extension, output_mime = "ts", "video/mp2t"
    gated = True              # REC / STOP : l'émetteur reste connecté, l'enregistrement se fait à la demande

    def validate(self, data, *, current, has_secret, ports_in_use):
        lo, hi = port_range()
        port = _int(data, "port")
        if not lo <= port <= hi:
            raise ConfigError("port", f"port hors de la plage ouverte pour l'ingest ({lo}–{hi})")
        if port in ports_in_use:
            raise ConfigError("port", f"port {port} déjà utilisé par une autre source")
        latency = _int(data, "latency_ms", LATENCY_DEFAULT_MS)
        if not LATENCY_MIN_MS <= latency <= LATENCY_MAX_MS:
            raise ConfigError("latency_ms", f"latence entre {LATENCY_MIN_MS} et {LATENCY_MAX_MS} ms")
        key = _int(data, "key_length", 16)
        if key not in KEY_LENGTHS:
            raise ConfigError("key_length", "longueur de clé : 16, 24 ou 32 octets (AES-128, 192 ou 256)")
        extra = {}
        mode = data.get("mode", "listener")
        if mode not in ("listener", "rendezvous"):
            raise ConfigError("mode", "mode SRT : « listener » (Theia attend l'émetteur) ou « rendezvous »")
        if mode == "rendezvous":
            peer = data.get("peer")
            if not isinstance(peer, str) or not HOST_RE.fullmatch(peer.strip()):
                raise ConfigError("peer", "adresse IPv4 ou nom de l'autre équipement, sans port")
            extra = {"mode": mode, "peer": peer.strip()}
        passphrase = data.get("passphrase")
        keep = False
        if passphrase in (None, ""):
            if not has_secret:
                raise ConfigError("passphrase", "phrase secrète obligatoire (chiffrement du flux)")
            keep, passphrase = True, None
        else:
            if not isinstance(passphrase, str) or not 10 <= len(passphrase) <= 79:
                raise ConfigError("passphrase", "phrase secrète de 10 à 79 caractères")
            if any(not (32 <= ord(c) <= 126) for c in passphrase):
                raise ConfigError("passphrase", "phrase secrète : caractères ASCII imprimables uniquement (sans accent)")
        return ValidatedConfig(listen_port=port, config={"latency_ms": latency, "key_length": key, **extra},
                               secret=passphrase, keep_secret=keep)

    def _rendezvous(self, listen_port, config, secret, output_args):
        return CaptureSpec(
            args=["-analyzeduration", "1000000", "-probesize", "5000000", "-f", "mpegts", "-i", "pipe:0", "-map", "0", "-c", "copy", *output_args],
            secrets=[secret] if secret else [],
            feeder=[sys.executable, "-I", RECEIVER, "--port", str(int(listen_port)), f"--peer={config['peer']}", "--latency", str(int(config["latency_ms"])),
                    f"--passphrase={secret or ''}", "--key-length", str(int(config["key_length"]))])

    def capture_args(self, listen_port, config, secret, output_path, max_seconds, max_bytes):
        if config.get("mode") == "rendezvous":
            return self._rendezvous(listen_port, config, secret, ["-t", str(int(max_seconds)), *(["-fs", str(int(max_bytes))] if max_bytes else []),
                                                                  "-flush_packets", "1", "-f", "mpegts", output_path])
        # Options passées à part (pas dans l'URL) : aucune valeur saisie n'est interprétée comme option.
        args = ["-mode", "listener", "-latency", str(int(config["latency_ms"]) * 1000),
                "-passphrase", secret or "", "-pbkeylen", str(int(config["key_length"])),
                # Analyse du flux limitée à 1 s (5 Mo au plus, assez pour ~40 Mbit/s) : la réception est
                # signalée environ 1,5 s après la connexion au lieu de 5 s, sans perdre de piste.
                "-analyzeduration", "1000000", "-probesize", "5000000",
                "-i", f"srt://0.0.0.0:{int(listen_port)}",
                "-map", "0", "-c", "copy", "-t", str(int(max_seconds)),
                *(["-fs", str(int(max_bytes))] if max_bytes else []),
                # Écriture au fil de l'eau (à chaque trame) : le fichier grossit en continu, ce qui permet au
                # proxy en direct de le suivre (sinon blocs de 256 Ko : jusqu'à ~10 s d'attente à bas débit).
                "-flush_packets", "1", "-f", "mpegts", output_path]
        return CaptureSpec(args=args, secrets=[secret] if secret else [])

    def listen_args(self, listen_port, config, secret, output):
        if config.get("mode") == "rendezvous":
            return self._rendezvous(listen_port, config, secret, ["-flush_packets", "1", "-f", "mpegts", output])
        # Écoute permanente (REC / STOP) : même réception que `capture_args`, sortie MPEG-TS vers le robinet
        # d'enregistrement (tube) ; les limites de durée et de taille s'appliquent à chaque enregistrement.
        args = ["-mode", "listener", "-latency", str(int(config["latency_ms"]) * 1000),
                "-passphrase", secret or "", "-pbkeylen", str(int(config["key_length"])),
                "-analyzeduration", "1000000", "-probesize", "5000000",
                "-i", f"srt://0.0.0.0:{int(listen_port)}",
                "-map", "0", "-c", "copy", "-flush_packets", "1", "-f", "mpegts", output]
        return CaptureSpec(args=args, secrets=[secret] if secret else [])

    def describe(self, config):
        rdv = f"rendez-vous avec {config['peer']}, " if config.get("mode") == "rendezvous" else ""
        return f"{rdv}latence {config.get('latency_ms')} ms, chiffrement AES-{int(config.get('key_length', 16)) * 8}"

    def diagnose(self, line):
        if line.startswith("srt-rdv:"):
            return next((text for key, text in RENDEZVOUS_HINTS.items() if key in line), None)
        if "BADSECRET" in line or "Incorrect passphrase" in line:
            return "connexion refusée : phrase secrète incorrecte côté émetteur"
        if "Unsupported encryption" in line or "KMREQ" in line and "NOSECRET" in line:
            return "connexion refusée : l'émetteur n'utilise pas de chiffrement"
        if "Address already in use" in line or "bind" in line.lower() and "fail" in line.lower():
            return "port déjà utilisé sur le serveur"
        return None

    def address_hint(self, host, listen_port, config):
        return f"srt://{host}:{listen_port}?mode={"rendezvous" if config.get("mode") == "rendezvous" else "caller"}&latency={int(config['latency_ms']) * 1000}&pbkeylen={config['key_length']}"


register(SrtConnector())
