"""Récepteur SRT en mode rendez-vous : les deux côtés s'appellent en même temps, sur le même port, puis le flux (MPEG-TS) est écrit
sur la sortie standard.

Lancé par le connecteur (mam.ingest.srt) : `python -I srt_rendezvous.py --port 9000 --peer HÔTE …` ; FFmpeg lit la sortie. FFmpeg
ne fait pas ce mode lui-même : il se lie à l'adresse de l'AUTRE côté (libsrt.c, constaté en 7.1), ce qui échoue entre deux machines.
La bibliothèque SRT est celle dont dépend déjà FFmpeg ; rien d'autre que la bibliothèque standard de Python."""
import argparse
import ctypes
import os
import signal
import socket
import struct
import sys
import time

LIBRARIES = ("libsrt-gnutls.so.1.5", "libsrt.so.1.5", "libsrt-openssl.so.1.5")
RCVSYN, RENDEZVOUS, LATENCY, PASSPHRASE, PBKEYLEN, CONNTIMEO = 2, 12, 23, 26, 27, 36      # SRT_SOCKOPT (srt.h, 1.5)
BADSECRET, UNSECURE = 10, 11                                                              # SRT_REJECT_REASON
NOT_REACHED = (1000, 1001, 1002, 2001)      # SRT_ERRNO : échec, délai dépassé, refus, connexion perdue ; le reste vient de ce serveur
ATTEMPT_MS = 1000            # libsrt multiplie par 10 en rendez-vous : une tentative de 10 s, puis une autre
RETRY_SECONDS = 1


def load() -> ctypes.CDLL:
    for name in LIBRARIES:
        try:
            lib = ctypes.CDLL(name)
        except OSError:
            continue
        lib.srt_getlasterror_str.restype = ctypes.c_char_p
        lib.srt_startup()
        lib.srt_setloglevel(2)                      # messages propres à libsrt : critiques seulement, les nôtres suffisent
        return lib
    raise OSError("bibliothèque SRT absente")


def address(host: str, port: int) -> bytes:
    """sockaddr_in (IPv4) ; le nom est relu à chaque tentative : une adresse qui change est suivie."""
    ip = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)[0][4][0]
    return struct.pack("=H", socket.AF_INET) + struct.pack(">H", port) + socket.inet_aton(ip) + bytes(8)


def option(lib, sock: int, name: int, value: int | bytes) -> None:
    raw = value if isinstance(value, bytes) else struct.pack("=i", value)
    if lib.srt_setsockflag(sock, name, raw, len(raw)) < 0:
        raise OSError(lib.srt_getlasterror_str().decode())


def connect(lib, bind: str, port: int, peer: str, latency_ms: int, passphrase: str, key_length: int) -> tuple[int, str | None]:
    """(prise, None) une fois les deux côtés reliés, sinon (-1, raison)."""
    sock = lib.srt_create_socket()
    try:
        for name, value in ((RENDEZVOUS, 1), (RCVSYN, 1), (LATENCY, latency_ms), (CONNTIMEO, ATTEMPT_MS),
                            (PASSPHRASE, passphrase.encode()), (PBKEYLEN, key_length)):
            option(lib, sock, name, value)
        local, remote = address(bind, port), address(peer, port)
    except socket.gaierror:
        lib.srt_close(sock)
        return -1, "adresse de l'autre côté introuvable"
    if lib.srt_rendezvous(sock, local, len(local), remote, len(remote)) >= 0:
        return sock, None
    code, reason = lib.srt_getlasterror(None), lib.srt_getrejectreason(sock)
    lib.srt_close(sock)
    if reason == BADSECRET:
        return -1, "phrase secrète différente"
    if reason == UNSECURE:
        return -1, "chiffrement absent"
    if code in NOT_REACHED:
        return -1, "autre côté injoignable"
    return -1, f"port {port} inutilisable"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bind", default="0.0.0.0")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--peer", required=True)
    parser.add_argument("--latency", type=int, required=True)
    parser.add_argument("--passphrase", required=True)
    parser.add_argument("--key-length", type=int, required=True)
    a = parser.parse_args()
    signal.signal(signal.SIGINT, signal.SIG_DFL)      # arrêt immédiat, même pendant un appel à libsrt
    try:
        lib = load()
    except OSError as exc:
        print(f"srt-rdv: {exc}", file=sys.stderr, flush=True)
        return 1
    said = "autre côté injoignable"
    print(f"srt-rdv: {said}", file=sys.stderr, flush=True)      # dit tout de suite ce qui est attendu : une tentative dure 10 s
    while True:
        sock, why = connect(lib, a.bind, a.port, a.peer, a.latency, a.passphrase, a.key_length)
        if sock >= 0:
            break
        if why != said:                               # une fois par cause, pas à chaque tentative
            print(f"srt-rdv: {why}", file=sys.stderr, flush=True)
            said = why
        time.sleep(RETRY_SECONDS)
    buffer = ctypes.create_string_buffer(2048)
    while (size := lib.srt_recv(sock, buffer, len(buffer))) > 0:
        try:
            sys.stdout.buffer.write(buffer.raw[:size])
            sys.stdout.buffer.flush()
        except BrokenPipeError:
            break
    return 0


if __name__ == "__main__":
    code = main()
    sys.stderr.flush()
    os._exit(code)
