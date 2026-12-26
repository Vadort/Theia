"""Récepteur RTMP d'une source d'ingest : attend UN émetteur muni de la bonne clé, puis écrit son flux (FLV) sur la sortie standard.

Lancé par le connecteur (mam.ingest.rtmp) : `python -I rtmp_server.py --port 1935 --key … [--cert … --cert-key …]` (RTMPS) ; FFmpeg lit la sortie
et la recopie sans réencodage. Le mode serveur de FFmpeg n'est pas utilisé : avec une mauvaise clé il se contente d'un avertissement
et reçoit quand même. Ici, aucune image n'est acceptée avant une clé exacte.

Bibliothèque standard seulement. Une connexion par fil ; un balayage de port ou un émetteur refusé ne gêne pas les autres."""
import argparse
import hmac
import os
import socket
import ssl
import struct
import sys
import threading
import time

AUTH_SECONDS = 10            # délai pour présenter la clé
IDLE_SECONDS = 15            # émetteur muet (câble débranché, réseau coupé) : fin du flux
MAX_PENDING = 16             # connexions non identifiées en même temps
MAX_COMMAND = 64 * 1024      # message d'un émetteur non identifié
MAX_MESSAGE = 16 * 1024 * 1024
MAX_STREAMS = 64             # flux de blocs (chunk streams) suivis par connexion
ACK_WINDOW = 2_500_000
AUDIO, VIDEO, DATA, COMMAND = 8, 9, 18, 20


class Refused(Exception):
    """Connexion terminée ; le message (sans aucune valeur reçue) est lu par le connecteur."""


# --- AMF0 : le strict nécessaire ----------------------------------------------------------------------------------------

def amf_string(value: str) -> bytes:
    raw = value.encode()
    return b"\x02" + struct.pack(">H", len(raw)) + raw


def amf_number(value: float) -> bytes:
    return b"\x00" + struct.pack(">d", value)


def amf_object(items: dict) -> bytes:
    out = b"\x03"
    for k, v in items.items():
        out += struct.pack(">H", len(k)) + k.encode() + (amf_string(v) if isinstance(v, str) else amf_number(v))
    return out + b"\x00\x00\x09"


def amf_read(buf: bytes, pos: int, depth: int = 0):
    """(valeur, position suivante). Types rares ou imbrication anormale : ValueError."""
    if depth > 8:
        raise ValueError("imbrication")
    kind, pos = buf[pos], pos + 1
    if kind == 0:
        return struct.unpack_from(">d", buf, pos)[0], pos + 8
    if kind == 1:
        return bool(buf[pos]), pos + 1
    if kind in (2, 12):
        size, pos = (struct.unpack_from(">H", buf, pos)[0], pos + 2) if kind == 2 else (struct.unpack_from(">I", buf, pos)[0], pos + 4)
        if pos + size > len(buf):
            raise ValueError("texte coupé")
        return buf[pos:pos + size].decode("utf-8", "replace"), pos + size
    if kind in (3, 8):
        pos, out = pos + (4 if kind == 8 else 0), {}
        while True:
            size = struct.unpack_from(">H", buf, pos)[0]
            name, pos = buf[pos + 2:pos + 2 + size], pos + 2 + size
            if not size and buf[pos] == 9:
                return out, pos + 1
            out[name.decode("utf-8", "replace")], pos = amf_read(buf, pos, depth + 1)
    if kind in (5, 6):
        return None, pos
    raise ValueError(f"type AMF {kind}")


def command_values(payload: bytes) -> list:
    values, pos = [], 0
    try:
        while pos < len(payload) and len(values) < 8:
            value, pos = amf_read(payload, pos)
            values.append(value)
    except (ValueError, IndexError, struct.error):
        pass                       # argument inconnu après ceux qui servent : ignoré
    return values


# --- Connexion d'un émetteur ----------------------------------------------------------------------------------------------

class Connection:
    def __init__(self, sock: socket.socket, key: str, claim, output):
        self.sock, self.key, self.claim, self.output = sock, key.encode(), claim, output
        self.buffer = b""
        self.deadline: float | None = time.monotonic() + AUTH_SECONDS       # tant que la clé n'est pas vérifiée
        self.received = self.acked = 0
        self.in_chunk = 128
        self.streams: dict[int, dict] = {}
        self.accepted = False

    def read(self, n: int) -> bytes:
        while len(self.buffer) < n:
            left = IDLE_SECONDS if self.deadline is None else self.deadline - time.monotonic()
            if left <= 0:
                raise Refused("délai dépassé sans clé de flux")
            self.sock.settimeout(left)
            try:
                data = self.sock.recv(65536)
            except TimeoutError:
                raise Refused("émetteur muet" if self.accepted else "délai dépassé sans clé de flux") from None
            if not data:
                raise EOFError
            self.received += len(data)
            self.buffer += data
        out, self.buffer = self.buffer[:n], self.buffer[n:]
        return out

    def send(self, kind: int, payload: bytes, *, csid: int = 3, stream: int = 0) -> None:
        head = bytes([csid]) + b"\x00\x00\x00" + len(payload).to_bytes(3, "big") + bytes([kind]) + stream.to_bytes(4, "little")
        parts = [payload[i:i + 128] for i in range(0, len(payload), 128)] or [b""]
        self.sock.sendall(head + bytes([0xC0 | csid]).join(parts))

    def handshake(self) -> None:
        version = self.read(1)
        if version[0] == 0x16:
            raise Refused("connexion chiffrée reçue par une source sans chiffrement")
        if version[0] != 3:
            raise Refused("ce n'est pas un émetteur RTMP")
        hello = version + self.read(1536)
        self.sock.sendall(b"\x03" + bytes(8) + os.urandom(1528) + hello[1:])        # S0, S1, S2 (copie de C1)
        self.read(1536)

    def message(self) -> tuple[int, int, bytes]:
        """Prochain message complet : (type, horodatage en ms, contenu)."""
        while True:
            first = self.read(1)[0]
            fmt, csid = first >> 6, first & 63
            if csid == 0:
                csid = 64 + self.read(1)[0]
            elif csid == 1:
                csid = 64 + int.from_bytes(self.read(2), "little")
            st = self.streams.get(csid)
            if st is None:
                if fmt != 0 and fmt != 1 or len(self.streams) >= MAX_STREAMS:
                    raise Refused("flux RTMP illisible")
                st = self.streams[csid] = {"time": 0, "field": 0, "size": 0, "kind": 0, "data": bytearray()}
            if st["data"] and fmt != 3:
                st["data"] = bytearray()                                             # message abandonné par l'émetteur
            if fmt < 3:
                head = self.read((11, 7, 3)[fmt])
                st["field"] = int.from_bytes(head[:3], "big")
                if fmt < 2:
                    st["size"], st["kind"] = int.from_bytes(head[3:6], "big"), head[6]
            stamp = int.from_bytes(self.read(4), "big") if st["field"] == 0xFFFFFF else st["field"]
            if fmt == 0:
                st["delta"], st["time"] = 0, stamp
            elif not st["data"]:                                                      # début de message (fmt 3 : même écart)
                if fmt < 3:
                    st["delta"] = stamp
                st["time"] = (st["time"] + st.get("delta", 0)) & 0xFFFFFFFF
            if st["size"] > (MAX_MESSAGE if self.accepted else MAX_COMMAND):
                raise Refused("message RTMP trop long")
            st["data"] += self.read(min(self.in_chunk, st["size"] - len(st["data"])))
            if self.received - self.acked >= ACK_WINDOW:
                self.acked = self.received
                self.send(3, struct.pack(">I", self.received & 0xFFFFFFFF), csid=2)
            if len(st["data"]) >= st["size"]:
                data, st["data"] = bytes(st["data"]), bytearray()
                return st["kind"], st["time"], data

    def command(self, payload: bytes) -> bool:
        """Répond à une commande ; False : l'émetteur annonce la fin."""
        values = command_values(payload)
        name, number = (values + [None, None])[:2]
        number = number if isinstance(number, float) else 0.0
        if name == "connect":
            self.send(5, struct.pack(">I", ACK_WINDOW), csid=2)
            self.send(6, struct.pack(">IB", ACK_WINDOW, 2), csid=2)
            self.send(COMMAND, amf_string("_result") + amf_number(number) + amf_object({"fmsVer": "FMS/3,0,1,123", "capabilities": 31.0})
                      + amf_object({"level": "status", "code": "NetConnection.Connect.Success", "description": "ok", "objectEncoding": 0.0}))
        elif name == "createStream":
            self.send(COMMAND, amf_string("_result") + amf_number(number) + b"\x05" + amf_number(1))
        elif name == "publish":
            given = values[3] if len(values) > 3 and isinstance(values[3], str) else ""
            good = hmac.compare_digest(given.encode(), self.key)
            if not good or not self.accepted and not self.claim(self):
                self.status("error", "NetStream.Publish.BadName", "refused")
                time.sleep(1 if not good else 0)                                      # essais en série ralentis
                raise Refused("clé de flux incorrecte" if not good else "un émetteur est déjà connecté")
            if not self.accepted:
                self.accepted, self.deadline = True, None
                self.output(b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00")
            self.status("status", "NetStream.Publish.Start", "ok")
        elif name in ("FCUnpublish", "deleteStream", "closeStream"):
            return not self.accepted
        return True

    def status(self, level: str, code: str, text: str) -> None:
        self.send(COMMAND, amf_string("onStatus") + amf_number(0) + b"\x05" + amf_object({"level": level, "code": code, "description": text}), stream=1)

    def run(self) -> None:
        self.handshake()
        while True:
            kind, stamp, data = self.message()
            if kind == 1 and len(data) >= 4:
                self.in_chunk = max(1, min(struct.unpack(">I", data[:4])[0] & 0x7FFFFFFF, MAX_MESSAGE))
            elif kind in (COMMAND, 17):
                if not self.command(data[1:] if kind == 17 else data):
                    return
            elif kind in (AUDIO, VIDEO, DATA):
                if not self.accepted:
                    raise Refused("flux envoyé sans clé")
                if kind == DATA and data[:16] == amf_string("@setDataFrame"):
                    data = data[16:]
                if data:
                    self.output(bytes([kind]) + len(data).to_bytes(3, "big") + (stamp & 0xFFFFFF).to_bytes(3, "big")
                                + bytes([stamp >> 24 & 0xFF]) + b"\x00\x00\x00" + data + struct.pack(">I", len(data) + 11))


class Server:
    """Écoute jusqu'à la fin du premier flux accepté."""

    def __init__(self, port: int, key: str, output, log, host: str = "0.0.0.0", tls: ssl.SSLContext | None = None):
        self.tls = tls
        self.key, self.output, self.log = key, output, log
        self.lock, self.done = threading.Lock(), threading.Event()
        self.owner: Connection | None = None
        self.pending = threading.BoundedSemaphore(MAX_PENDING)
        self.sock = socket.create_server((host, port), backlog=8)
        self.port = self.sock.getsockname()[1]

    def claim(self, connection: Connection) -> bool:
        with self.lock:
            if self.owner is not None:
                return False
            self.owner = connection
            return True

    def handle(self, sock: socket.socket) -> None:
        connection = None
        try:
            if self.tls:                                       # négociation dans ce fil : un émetteur lent ne bloque que lui
                sock.settimeout(AUTH_SECONDS)
                sock = self.tls.wrap_socket(sock, server_side=True)
            connection = Connection(sock, self.key, self.claim, self.output)
            connection.run()
        except Refused as exc:
            self.log(f"rtmp: {exc}")
        except ssl.SSLError as exc:
            reason = exc.reason or ""
            if "ALERT" in reason and ("CA" in reason or "CERTIFICATE" in reason):
                self.log("rtmp: certificat refusé par l'émetteur")
            elif reason in ("WRONG_VERSION_NUMBER", "HTTP_REQUEST", "UNKNOWN_PROTOCOL", "PACKET_LENGTH_TOO_LONG", "RECORD_LAYER_FAILURE"):
                self.log("rtmp: connexion sans chiffrement refusée")
        except BrokenPipeError:
            pass
        except (EOFError, OSError):
            pass                                                                      # émetteur parti
        finally:
            sock.close()
            self.pending.release()
            if connection is not None and self.owner is connection:
                self.done.set()

    def serve(self) -> None:
        self.sock.settimeout(0.5)
        while not self.done.is_set():
            try:
                sock, _ = self.sock.accept()
            except TimeoutError:
                continue
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if not self.pending.acquire(blocking=False):
                sock.close()
                continue
            threading.Thread(target=self.handle, args=(sock,), daemon=True).start()
        self.sock.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--cert")
    parser.add_argument("--cert-key")
    args = parser.parse_args()

    def output(data: bytes) -> None:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()

    def log(text: str) -> None:
        print(text, file=sys.stderr, flush=True)
    tls = None
    if args.cert:
        try:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)      # TLS 1.2 au moins
            tls.load_cert_chain(args.cert, args.cert_key)
        except OSError:
            log("rtmp: certificat illisible")
            return 1
    try:
        server = Server(args.port, args.key, output, log, tls=tls)
    except OSError as exc:
        log(f"rtmp: écoute impossible sur le port {args.port} : {exc.strerror}")
        return 1
    try:
        server.serve()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    # Sortie immédiate : des connexions refusées peuvent encore attendre dans leur fil.
    code = main()
    sys.stderr.flush()
    os._exit(code)
