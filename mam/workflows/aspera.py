"""Destination Aspera (FASP) de la brique « Livrer » : envoi seul, par le programme `ascp` d'IBM.

`ascp` est propriétaire : Theia ne le fournit pas. L'administrateur l'installe sur le nœud media avec sa licence et le monte dans le
service transcoder (ASPERA_DIR, stack.aspera.yml ou docker-compose.aspera.yml). L'identité du serveur est vérifiée par SSH, comme en SFTP, avant chaque envoi ; mot de passe ou clé
passent par l'environnement du programme, jamais par sa ligne de commande."""
from __future__ import annotations

import os
import posixpath
import socket
import subprocess
import tempfile
import time

from mam.workflows import transfer
from mam.workflows.transfer import Remote, TransferError

DEFAULT_ASCP = "/opt/aspera/bin/ascp"
DEFAULT_RATE = 100                       # Mbit/s : FASP prend tout le débit demandé, un défaut élevé étoufferait le réseau
DEFAULT_UDP = 33001


def program() -> str:
    return os.environ.get("ASPERA_ASCP") or DEFAULT_ASCP


def command(t: dict, src: str, dst: str, overwrite: bool) -> list[str]:
    """`-d` : dossiers créés au besoin ; `-k 2` : reprise d'un envoi coupé ; `never` : un fichier déjà là n'est jamais remplacé."""
    return [program(), "-q", "-d", "-k", "2", "-c", "aes128", "-l", f"{int(t.get('rate_mbps') or DEFAULT_RATE)}M", "-P", str(int(t.get("port") or 22)),
            "-O", str(int(t.get("udp_port") or DEFAULT_UDP)), f"--overwrite={'always' if overwrite else 'never'}", "--mode=send",
            f"--host={t['host']}", f"--user={t.get('username') or ''}", src, f"./{dst}" if dst.startswith("-") else dst]


class AsperaRemote(Remote):
    lists = False

    def __init__(self, t: dict, trust_any: bool = False):
        super().__init__(t)
        import paramiko
        self.secret, transport = transfer._secret(t), None
        try:
            try:
                transport = paramiko.Transport(socket.create_connection((t["host"], int(t.get("port") or 22)), timeout=transfer.TIMEOUT))
                transport.start_client(timeout=transfer.TIMEOUT)
            except (OSError, paramiko.SSHException) as exc:
                raise ConnectionError(f"connexion à {t['host']} impossible : {exc}") from None
            self.host_key = transfer.fingerprint(transport.get_remote_server_key().asbytes())
            expected = (t.get("host_key") or "").strip()
            if not trust_any and self.host_key != expected:
                raise TransferError(f"clé du serveur Aspera {'différente de celle enregistrée' if expected else 'non enregistrée'} (reçue : {self.host_key}) : "
                                    "Paramètres → Destinations → Tester, puis « Faire confiance »")
            try:
                if self.secret.lstrip().startswith("-----BEGIN"):
                    transport.auth_publickey(t.get("username") or "", transfer._private_key(self.secret))
                else:
                    transport.auth_password(t.get("username") or "", self.secret)
            except paramiko.AuthenticationException:
                raise TransferError(f"identifiants refusés par {t['host']}") from None
            except paramiko.SSHException as exc:
                raise ConnectionError(f"{t['host']} : {exc}") from None
        finally:
            if transport is not None:
                transport.close()

    def check(self) -> str:
        return "identifiants acceptés par le serveur ; le port UDP et le programme ascp ne sont vérifiés qu'au premier envoi"

    def exists(self, path: str) -> bool:
        """Inconnu avant l'envoi (ascp ne sait pas lister) : `--overwrite=never` protège le fichier déjà présent."""
        return False

    def put(self, reader, path: str, size: int | None, conflict: str, report=None) -> dict:
        progress = transfer._Progress(size, report)
        with tempfile.TemporaryDirectory(prefix="mam-aspera-", dir=os.environ.get("FFMPEG_WORK_ROOT") or None) as work:
            src = os.path.join(work, posixpath.basename(path))
            with open(src, "wb") as f:
                r = transfer._CountingReader(reader, progress)
                while data := r.read(transfer.CHUNK):
                    f.write(data)
            self.send(src, path, conflict == "overwrite", lambda: report(progress.done) if report else None)
        return {"path": path, "size": progress.done}

    def send(self, src: str, dst: str, overwrite: bool, beat) -> None:
        if not os.path.isfile(program()):
            raise TransferError(f"programme ascp introuvable ({program()}) : installez le client IBM Aspera sur le nœud media et montez-le dans "
                                "le service transcoder (docs/workflows.md)")
        key = "ASPERA_SCP_KEY" if self.secret.lstrip().startswith("-----BEGIN") else "ASPERA_SCP_PASS"
        env = {"PATH": os.environ.get("PATH", ""), "HOME": os.path.dirname(src), "LANG": "C.UTF-8", key: self.secret}
        with tempfile.TemporaryFile() as out:
            proc = subprocess.Popen(command(self.t, src, dst, overwrite), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, env=env)
            try:
                while proc.poll() is None:
                    time.sleep(1)
                    beat()
            finally:
                if proc.poll() is None:                          # job annulé
                    proc.terminate()
                    try:
                        proc.wait(10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
            out.seek(0)
            text = " ".join(out.read().decode("utf-8", "replace").split())[-400:]
        if proc.returncode != 0:
            low = text.lower()
            if any(x in low for x in ("license", "licence", "authenticat", "permission", "no such file", "denied")):
                raise TransferError(f"Aspera : {text}")
            raise ConnectionError(f"Aspera : {text or f'code {proc.returncode}'}")      # réseau : nouvel essai, l'envoi reprend
