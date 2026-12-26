"""SRT en mode rendez-vous : deux côtés qui s'appellent, arrivée en décalé, phrase secrète différente, réglages."""
import socket
import subprocess
import sys
import threading
import time

import pytest

from mam.ingest import srt_rendezvous as rdv
from mam.ingest.connectors import ConfigError, get_connector

SECRET = "phrase-secrete-srt-42"
try:
    LIB = rdv.load()
except OSError:
    LIB = None
needs_srt = pytest.mark.skipif(LIB is None, reason="bibliothèque SRT absente")


def _receiver(port, passphrase=SECRET):
    args = get_connector("srt").listen_args(port, {"latency_ms": 60, "key_length": 16, "mode": "rendezvous", "peer": "127.0.0.2"}, passphrase, "pipe:9").feeder
    return subprocess.Popen([*args, "--bind", "127.0.0.1"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _free():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _peer(port, passphrase=SECRET):
    return rdv.connect(LIB, "127.0.0.2", port, "127.0.0.1", 60, passphrase, 16)


@needs_srt
def test_late_peer_then_stream_received_unchanged():
    port = _free()
    p = _receiver(port)
    try:
        time.sleep(1.5)                                        # l'autre côté arrive après Theia
        sock, why = _peer(port)
        assert why is None
        time.sleep(0.3)                                        # un côté se croit relié avant l'autre : libsrt peut perdre le tout premier paquet
        packets = [i.to_bytes(4, "big") * 329 for i in range(400)]             # 1 316 octets : taille d'un envoi SRT
        got = []
        reader = threading.Thread(target=lambda: got.append(p.stdout.read()))
        reader.start()
        for x in packets:
            assert LIB.srt_send(sock, x, len(x)) > 0
            time.sleep(0.001)
        time.sleep(1)
        LIB.srt_close(sock)
        assert p.wait(15) == 0                                 # fin du flux : le récepteur se termine, la source se remet en attente
        reader.join(5)
        ids = [int.from_bytes(got[0][k:k + 4], "big") for k in range(0, len(got[0]), 1316)]
        assert ids == list(range(400))                         # lisible en cas d'échec : quels paquets manquent
        assert got[0] == b"".join(packets)
    finally:
        p.kill()


@needs_srt
def test_wrong_passphrase_explained_and_secret_not_printed():
    port = _free()
    p = _receiver(port)
    try:
        time.sleep(0.5)
        sock, why = _peer(port, "une-autre-phrase-42")
        assert sock == -1
        assert "en attente de l'autre côté" in get_connector("srt").diagnose(p.stderr.readline().decode().strip())
        line = p.stderr.readline().decode()
        assert "phrase secrète n'est pas la même" in get_connector("srt").diagnose(line.strip()) and SECRET not in line
        assert p.poll() is None                                # attend toujours
    finally:
        p.send_signal(2)                                       # arrêt de la source : immédiat, même pendant une tentative
        assert p.wait(2) != 0


@needs_srt
def test_absent_peer_and_busy_port_are_told_apart(monkeypatch):
    monkeypatch.setattr(rdv, "ATTEMPT_MS", 50)
    port = _free()
    assert rdv.connect(LIB, "127.0.0.1", port, "127.0.0.3", 60, SECRET, 16) == (-1, "autre côté injoignable")
    port = _free()                                             # libsrt rend le précédent en différé
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as busy:
        busy.bind(("127.0.0.1", port))
        assert "inutilisable" in rdv.connect(LIB, "127.0.0.1", port, "127.0.0.3", 60, SECRET, 16)[1]


def test_settings():
    c = get_connector("srt")
    ok = dict(current=None, has_secret=False, ports_in_use=set())
    base = {"port": 9000, "passphrase": SECRET}
    assert c.validate(base, **ok).config == {"latency_ms": 120, "key_length": 16}                      # sources existantes inchangées
    v = c.validate({**base, "mode": "rendezvous", "peer": " codec.example.org "}, **ok)
    assert v.config["mode"] == "rendezvous" and v.config["peer"] == "codec.example.org"
    for extra, field in (({"mode": "caller"}, "mode"), ({"mode": "rendezvous"}, "peer"), ({"mode": "rendezvous", "peer": "10.0.0.1:9000"}, "peer"),
                         ({"mode": "rendezvous", "peer": "-x"}, "peer"), ({"mode": "rendezvous", "peer": "a b"}, "peer"), ({"mode": "rendezvous", "peer": ["x"]}, "peer")):
        with pytest.raises(ConfigError) as e:
            c.validate({**base, **extra}, **ok)
        assert e.value.field == field
    assert "mode=rendezvous" in c.address_hint("10.0.0.3", 9000, v.config) and "codec.example.org" in c.describe(v.config)
    spec = c.capture_args(9000, v.config, SECRET, "/x.ts", 60, 1000)
    assert spec.feeder[0] == sys.executable and "-fs" in spec.args and SECRET in spec.secrets
