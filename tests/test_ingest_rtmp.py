"""Ingest RTMP : clé vérifiée avant toute image, flux recopié tel quel, émetteurs refusés sans gêner les autres."""
import io
import shutil
import socket
import ssl
import struct
import subprocess
import threading
import time

import pytest

from mam.ingest import rtmp_server as rs
from mam.ingest.connectors import ConfigError, get_connector

KEY = "cle-de-flux-0123456789"


class Receiver:
    def __init__(self, tls=None):
        self.out, self.logs = io.BytesIO(), []
        self.server = rs.Server(0, KEY, self.out.write, self.logs.append, host="127.0.0.1", tls=tls)
        self.thread = threading.Thread(target=self.server.serve, daemon=True)
        self.thread.start()

    def close(self):
        self.server.done.set()
        self.thread.join(3)


@pytest.fixture
def receiver():
    r = Receiver()
    yield r
    r.close()


class Client:
    """Émetteur minimal ; `chunk` : taille des blocs annoncée."""

    def __init__(self, port, tls=None):
        self.s = socket.create_connection(("127.0.0.1", port), timeout=5)
        if tls:
            self.s = tls.wrap_socket(self.s, server_hostname="localhost")

    def hello(self):
        self.s.sendall(b"\x03" + bytes(1536))
        self.exactly(1 + 1536 * 2)
        self.s.sendall(bytes(1536))
        return self

    def exactly(self, n):
        data = b""
        while len(data) < n:
            part = self.s.recv(n - len(data))
            assert part, "connexion fermée"
            data += part
        return data

    def msg(self, kind, payload, stamp=0, csid=4):
        head = bytes([csid]) + min(stamp, 0xFFFFFF).to_bytes(3, "big") + len(payload).to_bytes(3, "big") + bytes([kind]) + b"\x01\0\0\0"
        ext = struct.pack(">I", stamp) if stamp >= 0xFFFFFF else b""
        parts = [payload[i:i + 128] for i in range(0, len(payload), 128)] or [b""]
        self.s.sendall(head + ext + (bytes([0xC0 | csid]) + ext).join(parts))

    def publish(self, key):
        self.msg(20, rs.amf_string("connect") + rs.amf_number(1) + rs.amf_object({"app": "live"}))
        self.msg(20, rs.amf_string("createStream") + rs.amf_number(2) + b"\x05")
        self.msg(20, rs.amf_string("publish") + rs.amf_number(3) + b"\x05" + rs.amf_string(key) + rs.amf_string("live"))

    def closed(self):
        try:
            while self.s.recv(4096):
                pass
            return True
        except ConnectionResetError:
            return True
        except TimeoutError:
            return False


def wait(cond, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def tags(data):
    assert data[:13] == b"FLV\x01\x05\0\0\0\x09\0\0\0\0"
    pos, out = 13, []
    while pos < len(data):
        size = int.from_bytes(data[pos + 1:pos + 4], "big")
        stamp = int.from_bytes(data[pos + 4:pos + 7], "big") | data[pos + 7] << 24
        out.append((data[pos], stamp, data[pos + 11:pos + 11 + size]))
        assert struct.unpack(">I", data[pos + 11 + size:pos + 15 + size])[0] == size + 11
        pos += size + 15
    return out


def test_good_key_writes_flv_unchanged(receiver):
    c = Client(receiver.server.port).hello()
    c.publish(KEY)
    big = bytes(range(256)) * 20
    c.msg(18, rs.amf_string("@setDataFrame") + rs.amf_string("onMetaData") + rs.amf_object({"width": 320.0}))
    c.msg(9, big, stamp=40)
    c.msg(8, b"\xaf\x01son", stamp=0x01000005, csid=5)                      # horodatage long (plus de 4 h 39)
    c.msg(20, rs.amf_string("deleteStream") + rs.amf_number(5) + b"\x05" + rs.amf_number(1))
    receiver.thread.join(5)
    got = tags(receiver.out.getvalue())
    assert got[0][2].startswith(rs.amf_string("onMetaData")) and got[1:] == [(9, 40, big), (8, 0x01000005, b"\xaf\x01son")]
    assert not receiver.thread.is_alive() and not receiver.logs


@pytest.mark.parametrize("attempt", [
    lambda c: c.publish("mauvaise-cle"), lambda c: c.publish(""), lambda c: c.publish(KEY + "\0"), lambda c: c.publish(KEY.upper()),
    lambda c: c.msg(9, b"image sans publication"),
    lambda c: c.msg(20, rs.amf_string("FCPublish") + rs.amf_number(3) + b"\x05" + rs.amf_string(KEY)) or c.msg(9, b"image"),
    lambda c: c.msg(20, rs.amf_string("onStatus") + rs.amf_number(0) + b"\x05" + rs.amf_object({"code": "NetStream.Publish.Start"})) or c.msg(8, b"son"),
    lambda c: c.msg(20, b"x" * 70000)])
def test_nothing_accepted_without_the_exact_key(receiver, attempt):
    c = Client(receiver.server.port).hello()
    try:
        attempt(c)
    except (BrokenPipeError, ConnectionResetError):
        pass
    assert c.closed() and receiver.out.getvalue() == b"" and wait(lambda: receiver.logs)
    assert not any("mauvaise" in x or KEY in x for x in receiver.logs)       # jamais de clé dans les messages
    good = Client(receiver.server.port).hello()                              # la source écoute toujours
    good.publish(KEY)
    good.msg(9, b"ok")
    assert wait(lambda: b"ok" in receiver.out.getvalue())


def test_scans_and_second_sender_do_not_disturb(receiver, monkeypatch):
    idle = [socket.create_connection(("127.0.0.1", receiver.server.port)) for _ in range(5)]
    noise = socket.create_connection(("127.0.0.1", receiver.server.port))
    noise.sendall(b"GET / HTTP/1.1\r\n\r\n" * 100)
    a = Client(receiver.server.port).hello()
    a.publish(KEY)
    a.msg(9, b"premier")
    assert wait(lambda: b"premier" in receiver.out.getvalue())
    b = Client(receiver.server.port).hello()
    b.publish(KEY)
    assert b.closed()
    a.msg(9, b"encore", stamp=40)
    assert wait(lambda: b"encore" in receiver.out.getvalue()) and any("déjà connecté" in x for x in receiver.logs)
    for s in idle:
        s.close()


def test_silent_sender_ends_the_stream(monkeypatch):
    monkeypatch.setattr(rs, "IDLE_SECONDS", 0.3)
    monkeypatch.setattr(rs, "AUTH_SECONDS", 0.3)
    r = Receiver()
    slow = Client(r.server.port)
    assert slow.closed() and any("délai" in x for x in r.logs)
    c = Client(r.server.port).hello()
    c.publish(KEY)
    r.thread.join(4)
    assert not r.thread.is_alive() and any("muet" in x for x in r.logs)


@pytest.fixture(scope="module")
def cert(tmp_path_factory):
    d = tmp_path_factory.mktemp("tls")
    if not shutil.which("openssl"):
        pytest.skip("openssl absent")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", str(d / "k.pem"), "-out", str(d / "c.pem"),
                    "-days", "2", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"], check=True, capture_output=True)
    return d / "c.pem", d / "k.pem"


def test_rtmps_accepts_trusted_sender_and_explains_refusals(cert):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(*cert)
    r = Receiver(ctx)
    diagnose = get_connector("rtmp").diagnose
    try:
        with pytest.raises(ssl.SSLCertVerificationError):
            Client(r.server.port, ssl.create_default_context())                    # autorité inconnue de l'émetteur
        assert wait(lambda: r.logs) and "autorité locale" in diagnose(r.logs[-1])
        r.logs.clear()
        clear = Client(r.server.port)
        clear.s.sendall(b"\x03" + bytes(1536))                                     # émetteur resté en rtmp://
        assert clear.closed() and wait(lambda: r.logs) and "rtmps://" in diagnose(r.logs[-1])
        slow = socket.create_connection(("127.0.0.1", r.server.port))               # négociation jamais commencée
        bad = Client(r.server.port, ssl.create_default_context(cafile=str(cert[0]))).hello()
        bad.publish("mauvaise-cle")
        assert bad.closed() and r.out.getvalue() == b""
        good = Client(r.server.port, ssl.create_default_context(cafile=str(cert[0]))).hello()
        good.publish(KEY)
        good.msg(9, b"image" * 5000)
        assert wait(lambda: b"image" * 5000 in r.out.getvalue())
        slow.close()
    finally:
        r.close()


def test_encrypted_sender_on_a_clear_source_is_explained(receiver):
    with pytest.raises((ssl.SSLError, ConnectionError)):
        Client(receiver.server.port, ssl.create_default_context())
    assert wait(lambda: receiver.logs) and "n'est pas chiffrée" in get_connector("rtmp").diagnose(receiver.logs[-1])


def test_connector_tls(cert, monkeypatch):
    c = get_connector("rtmp")
    monkeypatch.setenv("INGEST_TLS_CERT", "/absent.pem")
    monkeypatch.setenv("INGEST_TLS_KEY", str(cert[1]))
    assert c.tls_ready() is False
    done = subprocess.run(c.listen_args(1935, {"tls": True}, KEY, "pipe:9").feeder, capture_output=True, text=True, timeout=10)
    assert done.returncode == 1 and "introuvable ou illisible" in c.diagnose(done.stderr.strip())
    monkeypatch.setenv("INGEST_TLS_CERT", str(cert[0]))
    assert c.tls_ready() is True and "--cert" not in c.listen_args(1935, {}, KEY, "pipe:9").feeder
    assert c.address_hint("theia.av", 1935, {"tls": True}) == "rtmps://theia.av:1935/live"


def test_connector_settings():
    c = get_connector("rtmp")
    ok = dict(current=None, has_secret=False, ports_in_use=set())
    v = c.validate({"port": 1935, "passphrase": KEY}, **ok)
    assert (v.listen_port, v.config, v.secret) == (1935, {"tls": False}, KEY)
    assert c.validate({"port": 1936}, current={}, has_secret=True, ports_in_use=set()).keep_secret
    for data, field in (({"port": 9000, "passphrase": KEY}, "port"), ({"port": "1935", "passphrase": KEY}, "port"), ({"port": 1935}, "passphrase"),
                        ({"port": 1935, "passphrase": "courte"}, "passphrase"), ({"port": 1935, "passphrase": KEY, "tls": "oui"}, "tls"), ({"port": 1935, "passphrase": "a/b" * 8}, "passphrase")):
        with pytest.raises(ConfigError) as e:
            c.validate(data, **ok)
        assert e.value.field == field
    with pytest.raises(ConfigError):
        c.validate({"port": 1935, "passphrase": KEY}, current=None, has_secret=False, ports_in_use={1935})
    assert c.address_hint("10.0.0.3", 1935, {}) == "rtmp://10.0.0.3/live" and c.address_hint("10.0.0.3", 1936, {}) == "rtmp://10.0.0.3:1936/live"
    assert "clé de flux incorrecte" in c.diagnose("rtmp: clé de flux incorrecte")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg absent")
@pytest.mark.parametrize("tls", [False, True])
def test_real_sender_recorded_without_reencoding(tmp_path, cert, monkeypatch, tls):
    """Vrai émetteur (FFmpeg) → récepteur → même commande que l'enregistreur : images et son identiques à la source."""
    src = tmp_path / "source.flv"
    done = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25", "-f", "lavfi", "-i", "sine=r=48000", "-t", "3",
                           "-c:v", "libx264", "-preset", "ultrafast", "-bf", "2", "-g", "25", "-c:a", "aac", str(src)], capture_output=True, text=True)
    if done.returncode:
        done = subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25", "-f", "lavfi", "-i", "sine=r=48000", "-t", "3",
                               "-c:v", "libopenh264", "-b:v", "500k", "-g", "25", "-c:a", "aac", str(src)], capture_output=True, text=True)
    if done.returncode:
        pytest.skip("aucun encodeur H.264")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    out = tmp_path / "recu.ts"
    monkeypatch.setenv("INGEST_TLS_CERT", str(cert[0]))
    monkeypatch.setenv("INGEST_TLS_KEY", str(cert[1]))
    spec = get_connector("rtmp").capture_args(port, {"tls": tls}, KEY, str(out), 60, None)
    feeder = subprocess.Popen(spec.feeder, stdout=subprocess.PIPE)
    ff = subprocess.Popen(["ffmpeg", "-nostdin", "-v", "error", "-y", *spec.args], stdin=feeder.stdout, stderr=subprocess.PIPE, text=True)
    feeder.stdout.close()
    for _ in range(100):
        with socket.socket() as s:
            if not s.connect_ex(("127.0.0.1", port)):
                break
        time.sleep(0.05)
    sent = subprocess.run(["ffmpeg", "-v", "error", "-re", "-i", str(src), "-c", "copy", "-f", "flv", *(["-ca_file", str(cert[0])] if tls else []), f"rtmp{'s' if tls else ''}://localhost:{port}/live/{KEY}"],
                          capture_output=True, text=True, timeout=30)
    assert sent.returncode == 0, sent.stderr
    assert ff.wait(10) == 0, ff.stderr.read()
    assert feeder.wait(5) == 0

    def frames(path, stream):
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:{stream}:0", "-f", "framemd5", "-"], capture_output=True, text=True)
        return [line.rsplit(",", 1)[1].strip() for line in r.stdout.splitlines() if line and line[0] != "#"]
    assert frames(out, "v") == frames(src, "v") and len(frames(out, "v")) == 75
    assert frames(out, "a") == frames(src, "a")
