"""Destinations distantes (Paramètres → Destinations) : SFTP, FTPS, FTP et S3 (AWS, MinIO, Ceph, Garage…).

Utilisées par la brique « Livrer » (envoi d'un fichier à un client, un diffuseur, un cloud) et par « Archiver » /
« Restaurer ». Les transferts se font sur le nœud media (service transcoder), jamais dans l'API :
- envoi **atomique** : fichier caché temporaire puis renommage (S3 : objet visible seulement une fois complet) ;
- nom déjà pris : échouer, remplacer ou renommer (« nom_2.ext ») ;
- SFTP : clé du serveur vérifiée par son empreinte SHA256 (comme OpenSSH) ; sans empreinte enregistrée, la connexion
  est refusée et l'empreinte reçue est indiquée (Paramètres → Tester, puis « Faire confiance ») ;
- FTPS : TLS explicite (AUTH TLS) et canal de données chiffré (PROT P) ; FTP en clair seulement si choisi ;
- secrets (mot de passe, clé privée SSH, clé secrète S3) chiffrés en base (MAM_SECRET_KEY), jamais renvoyés.
"""
from __future__ import annotations

import base64
import ftplib
import hashlib
import io
import posixpath
import socket
import ssl
import uuid
from datetime import datetime, timezone
from typing import Callable

from sqlalchemy.orm import Session

SETTING_KEY = "delivery_targets"
KINDS = {"sftp": "SFTP", "ftps": "FTPS (FTP sur TLS)", "ftp": "FTP (non chiffré)", "s3": "S3 (AWS, MinIO, Ceph…)", "aspera": "Aspera (FASP)", "tams": "TAMS"}
DEFAULT_PORTS = {"sftp": 22, "ftps": 21, "ftp": 21, "s3": None, "aspera": 22, "tams": None}
S3_CLASSES = {"": "Par défaut du service", "STANDARD": "Standard", "STANDARD_IA": "Accès peu fréquent",
              "GLACIER_IR": "Glacier (accès instantané)", "GLACIER": "Glacier (restauration en heures)",
              "DEEP_ARCHIVE": "Glacier Deep Archive (restauration en 12 h et plus)"}
COLD_CLASSES = {"GLACIER", "DEEP_ARCHIVE"}
TMP_PREFIX = ".theia-part-"
TIMEOUT = 30
CHUNK = 1024 * 1024
CONFLICTS = {"fail": "Échouer", "overwrite": "Remplacer", "rename": "Renommer (nom_2.ext)"}


class TransferError(Exception):
    """Échec définitif, message lisible (identifiants refusés, nom déjà pris, clé du serveur inconnue…)."""


class ColdObject(TransferError):
    """Objet S3 en stockage froid : restauration demandée, à réessayer plus tard."""


def get_targets(db: Session) -> list[dict]:
    """Destinations, secrets chiffrés compris (usage interne : jamais renvoyé tel quel par l'API)."""
    from mam.models import AppSetting
    row = db.get(AppSetting, SETTING_KEY)
    return list(((row.value or {}) if row else {}).get("items") or [])


def get_target(db: Session, target_id: str) -> dict | None:
    return next((t for t in get_targets(db) if t.get("id") == target_id), None)


def file_targets(db: Session) -> list[dict]:
    """Destinations qui se lisent et s'écrivent (Livrer, Archiver, sauvegardes, watch folder) : ni TAMS, ni Aspera (envoi seul)."""
    return [t for t in get_targets(db) if t.get("kind") not in ("tams", "aspera")]


def get_file_target(db: Session, target_id: str) -> dict | None:
    return next((t for t in file_targets(db) if t.get("id") == target_id), None)


def get_delivery_target(db: Session, target_id: str) -> dict | None:
    """Destination de la brique « Livrer » : un fichier y est envoyé, jamais relu."""
    return next((t for t in get_targets(db) if t.get("id") == target_id and t.get("kind") != "tams"), None)


def public(t: dict) -> dict:
    """Destination sans secret (listes, options des briques)."""
    return {k: v for k, v in t.items() if k != "secret"} | {"secret_set": bool(t.get("secret"))}


def label(t: dict) -> str:
    where = t.get("bucket") if t.get("kind") == "s3" else t.get("host") or t.get("endpoint_url") or ""
    return f"{t.get('name')} ({KINDS.get(t.get('kind'), t.get('kind'))} {where})"


def fingerprint(key_bytes: bytes) -> str:
    """Empreinte d'une clé SSH au format d'OpenSSH (SHA256:…)."""
    return "SHA256:" + base64.b64encode(hashlib.sha256(key_bytes).digest()).decode().rstrip("=")


def remote_path(t: dict, rel: str) -> str:
    """Chemin distant : dossier de base de la destination + chemin relatif (sans « .. », sans sortir de la base)."""
    rel = (rel or "").replace("\\", "/")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise TransferError("chemin invalide (« .. » interdit)")
    raw = (t.get("base_path") or "").strip()
    base = raw.strip("/")
    joined = "/".join([*([base] if base else []), *parts])
    if t.get("kind") == "s3":
        return joined
    # SFTP / FTP : « /chemin » absolu, sinon relatif au dossier de connexion (dossier personnel du compte)
    return "/" + joined if raw.startswith("/") else joined


def _secret(t: dict) -> str:
    from mam import secretbox
    if not t.get("secret"):
        return ""
    try:
        return secretbox.decrypt(t["secret"])
    except Exception:
        raise TransferError(f"secret de la destination « {t.get('name')} » illisible (MAM_SECRET_KEY changée ?) : "
                            "ressaisissez-le dans Paramètres → Destinations") from None


def _renamed(path: str, n: int) -> str:
    stem, ext = posixpath.splitext(path)
    return f"{stem}_{n}{ext}"


class _Progress:
    def __init__(self, total: int | None, report: Callable[[int], None] | None):
        self.total, self.report, self.done = total or 0, report, 0

    def add(self, n: int) -> None:
        self.done += n
        if self.report:
            self.report(self.done)


class _CountingReader:
    def __init__(self, raw, progress: _Progress):
        self.raw, self.progress = raw, progress

    def read(self, n: int = -1) -> bytes:
        data = self.raw.read(n)
        self.progress.add(len(data))
        return data


# --- Connexions ----------------------------------------------------------------------------------------------------

class Remote:
    """Connexion à une destination (gestionnaire de contexte). Chemins : remote_path()."""
    lists = True                         # le serveur dit si un nom est déjà pris

    def __init__(self, t: dict):
        self.t = t

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        pass

    def free_name(self, path: str, conflict: str) -> str:
        """Nom final selon la règle de conflit (vérifié avant l'envoi)."""
        if not self.exists(path):
            return path
        if conflict == "overwrite":
            return path
        if conflict == "rename":
            for n in range(2, 1000):
                if not self.exists(candidate := _renamed(path, n)):
                    return candidate
        raise TransferError(f"« {posixpath.basename(path)} » existe déjà sur « {self.t.get('name')} »")

    def put(self, reader, path: str, size: int | None, conflict: str, report=None) -> dict:
        final = self.free_name(path, conflict)
        progress = _Progress(size, report)
        self._put(_CountingReader(reader, progress), final, size, overwrite=conflict == "overwrite")
        return {"path": final, "size": progress.done}

    # À définir par chaque protocole
    def exists(self, path: str) -> bool: raise NotImplementedError
    def _put(self, reader, path: str, size: int | None, overwrite: bool) -> None: raise NotImplementedError
    def get(self, path: str, writer, report=None) -> int: raise NotImplementedError
    def size(self, path: str) -> int: raise NotImplementedError
    def get_range(self, path: str, start: int, length: int, writer) -> None:
        """Octets [start, start + length[ écrits dans `writer` (restauration partielle)."""
        raise NotImplementedError
    def delete(self, path: str) -> None: raise NotImplementedError
    def listing(self, path: str, recursive: bool, limit: int) -> dict[str, tuple[int, float]]:
        """{chemin distant complet : (taille, date)} des fichiers du dossier ; fichiers et dossiers cachés ignorés."""
        raise NotImplementedError
    def check(self) -> str: raise NotImplementedError


class SftpRemote(Remote):
    def __init__(self, t: dict, trust_any: bool = False):
        super().__init__(t)
        import paramiko
        self.transport = self.sftp = None
        try:
            sock = socket.create_connection((t["host"], int(t.get("port") or 22)), timeout=TIMEOUT)
            self.transport = paramiko.Transport(sock)
            self.transport.start_client(timeout=TIMEOUT)
        except (OSError, paramiko.SSHException) as exc:
            self.close()
            raise ConnectionError(f"connexion SFTP à {t['host']} impossible : {exc}") from None
        self.host_key = fingerprint(self.transport.get_remote_server_key().asbytes())
        expected = (t.get("host_key") or "").strip()
        if not trust_any and self.host_key != expected:
            self.close()
            if not expected:
                raise TransferError(f"clé du serveur SFTP non enregistrée (empreinte reçue : {self.host_key}) : "
                                    "Paramètres → Destinations → Tester, puis « Faire confiance »")
            raise TransferError(f"clé du serveur SFTP différente de celle enregistrée (reçue : {self.host_key}) : "
                                "serveur changé ou interception ; vérifiez avant de lui faire confiance")
        secret = _secret(t)
        try:
            if secret.lstrip().startswith("-----BEGIN"):
                self.transport.auth_publickey(t.get("username") or "", _private_key(secret))
            else:
                self.transport.auth_password(t.get("username") or "", secret)
        except paramiko.AuthenticationException:
            self.close()
            raise TransferError(f"identifiants SFTP refusés par {t['host']}") from None
        except paramiko.SSHException as exc:
            self.close()
            raise ConnectionError(f"SFTP {t['host']} : {exc}") from None
        except TransferError:                             # clé privée illisible
            self.close()
            raise
        self.sftp = paramiko.SFTPClient.from_transport(self.transport)
        # Serveur disparu en plein transfert : erreur (nouvel essai) au lieu d'une attente sans fin.
        self.transport.set_keepalive(30)
        self.sftp.get_channel().settimeout(120)

    def close(self) -> None:
        for x in (self.sftp, self.transport):
            try:
                if x is not None:
                    x.close()
            except Exception:
                pass

    def exists(self, path: str) -> bool:
        try:
            self.sftp.stat(path)
            return True
        except FileNotFoundError:
            return False

    def _makedirs(self, directory: str) -> None:
        cur = "/" if directory.startswith("/") else ""
        for part in [p for p in directory.split("/") if p]:
            cur = posixpath.join(cur, part) if cur else part
            if not self.exists(cur):
                try:
                    self.sftp.mkdir(cur)
                except OSError:
                    if not self.exists(cur):
                        raise TransferError(f"dossier « {cur} » impossible à créer sur « {self.t.get('name')} »") from None

    def _put(self, reader, path: str, size, overwrite: bool) -> None:
        directory = posixpath.dirname(path)
        self._makedirs(directory)
        tmp = posixpath.join(directory, f"{TMP_PREFIX}{uuid.uuid4().hex}")
        try:
            with self.sftp.open(tmp, "wb") as fh:
                fh.set_pipelined(True)
                while data := reader.read(CHUNK):
                    fh.write(data)
            if size is not None and self.sftp.stat(tmp).st_size != size:
                raise TransferError("envoi incomplet (taille différente)")
            if overwrite:
                try:
                    self.sftp.posix_rename(tmp, path)
                except OSError:                       # serveur sans l'extension posix-rename
                    if self.exists(path):
                        self.sftp.remove(path)
                    self.sftp.rename(tmp, path)
            else:
                self.sftp.rename(tmp, path)
            tmp = None
        finally:
            if tmp:
                try:
                    self.sftp.remove(tmp)
                except OSError:
                    pass

    def get(self, path: str, writer, report=None) -> int:
        progress = _Progress(None, report)
        try:
            with self.sftp.open(path, "rb") as fh:
                fh.prefetch()
                while data := fh.read(CHUNK):
                    writer.write(data)
                    progress.add(len(data))
        except FileNotFoundError:
            raise TransferError(f"« {path} » introuvable sur « {self.t.get('name')} »") from None
        return progress.done

    def size(self, path: str) -> int:
        try:
            return self.sftp.stat(path).st_size
        except FileNotFoundError:
            raise TransferError(f"« {path} » introuvable sur « {self.t.get('name')} »") from None

    def get_range(self, path: str, start: int, length: int, writer) -> None:
        with self.sftp.open(path, "rb") as fh:
            for data in fh.readv([(at, min(CHUNK, start + length - at)) for at in range(start, start + length, CHUNK)]):
                writer.write(data)

    def listing(self, path: str, recursive: bool, limit: int) -> dict[str, tuple[int, float]]:
        import stat
        out: dict[str, tuple[int, float]] = {}
        stack = [path or "."]
        while stack and len(out) < limit:
            current = stack.pop()
            try:
                entries = self.sftp.listdir_attr(current)
            except FileNotFoundError:
                if current == (path or "."):
                    raise TransferError(f"dossier « {path} » introuvable sur « {self.t.get('name')} »") from None
                continue
            except OSError as exc:
                raise ConnectionError(f"SFTP « {self.t.get('name')} » : {exc}") from None
            for e in entries:
                full = posixpath.join(current, e.filename) if current != "." else e.filename
                if e.filename.startswith((".", "#", "@")) or e.st_mode is None:
                    continue
                if stat.S_ISDIR(e.st_mode):
                    if recursive:
                        stack.append(full)
                elif stat.S_ISREG(e.st_mode) and len(out) < limit:       # liens symboliques ignorés
                    out[full] = (int(e.st_size or 0), float(e.st_mtime or 0))
        return out

    def delete(self, path: str) -> None:
        try:
            self.sftp.remove(path)
        except FileNotFoundError:
            pass

    def check(self) -> str:
        base = remote_path(self.t, "") or "."
        try:
            n = len(self.sftp.listdir(base))
        except FileNotFoundError:
            return f"connexion réussie ; dossier de base « {base} » absent (créé au premier envoi)"
        return f"connexion réussie ; {n} élément(s) dans « {base} »"


def _private_key(text: str):
    import paramiko
    for cls in (paramiko.Ed25519Key, paramiko.ECDSAKey, paramiko.RSAKey):
        try:
            return cls.from_private_key(io.StringIO(text))
        except (paramiko.SSHException, ValueError):
            continue
    raise TransferError("clé privée SSH illisible (format OpenSSH ou PEM sans phrase de passe attendu)")


class _FtpTls(ftplib.FTP_TLS):
    """Canal de données ouvert dans la session TLS du canal de commande : exigé par vsftpd (require_ssl_reuse) et ProFTPD,
    qui coupent sinon la connexion (« Connection reset by peer »). Python ne le fait pas de lui-même."""

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size


class FtpRemote(Remote):
    def __init__(self, t: dict):
        super().__init__(t)
        tls = t.get("kind") == "ftps"
        try:
            if tls:
                ctx = ssl.create_default_context()
                if t.get("verify_tls") is False:
                    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
                self.ftp = _FtpTls(context=ctx, timeout=TIMEOUT)
            else:
                self.ftp = ftplib.FTP(timeout=TIMEOUT)
            self.ftp.connect(t["host"], int(t.get("port") or 21))
            self.ftp.login(t.get("username") or "anonymous", _secret(t))
            if tls:
                self.ftp.prot_p()
            self.ftp.set_pasv(t.get("passive", True) is not False)
            self.ftp.voidcmd("TYPE I")
            self.home = self.ftp.pwd()
        except ftplib.error_perm as exc:
            raise TransferError(f"FTP {t['host']} : {exc}") from None
        except (OSError, EOFError, ftplib.Error) as exc:
            raise ConnectionError(f"connexion FTP à {t['host']} impossible : {exc}") from None

    def close(self) -> None:
        try:
            self.ftp.quit()
        except Exception:
            try:
                self.ftp.close()
            except Exception:
                pass

    def exists(self, path: str) -> bool:
        try:
            self.ftp.size(path)
            return True
        except ftplib.error_perm:
            return False

    def _makedirs(self, directory: str) -> None:
        cur = "/" if directory.startswith("/") else ""
        for part in [p for p in directory.split("/") if p]:
            cur = posixpath.join(cur, part) if cur else part
            try:
                self.ftp.mkd(cur)
            except ftplib.error_perm:
                pass                                  # déjà là (ou refusé : l'envoi le dira)

    def _put(self, reader, path: str, size, overwrite: bool) -> None:
        directory = posixpath.dirname(path)
        self._makedirs(directory)
        tmp = posixpath.join(directory, f"{TMP_PREFIX}{uuid.uuid4().hex}")
        try:
            self.ftp.storbinary(f"STOR {tmp}", reader, blocksize=CHUNK)
            if size is not None and self.ftp.size(tmp) != size:
                raise TransferError("envoi incomplet (taille différente)")
            if overwrite and self.exists(path):
                self.ftp.delete(path)
            self.ftp.rename(tmp, path)
            tmp = None
        except ftplib.error_perm as exc:
            raise TransferError(f"FTP : {exc}") from None
        finally:
            if tmp:
                try:
                    self.ftp.delete(tmp)
                except ftplib.Error:
                    pass

    def get(self, path: str, writer, report=None) -> int:
        progress = _Progress(None, report)

        def chunk(data: bytes) -> None:
            writer.write(data)
            progress.add(len(data))
        try:
            self.ftp.retrbinary(f"RETR {path}", chunk, blocksize=CHUNK)
        except ftplib.error_perm as exc:
            raise TransferError(f"« {path} » illisible sur « {self.t.get('name')} » : {exc}") from None
        return progress.done

    def size(self, path: str) -> int:
        try:
            self.ftp.voidcmd("TYPE I")
            return self.ftp.size(path)
        except ftplib.error_perm as exc:
            raise TransferError(f"« {path} » illisible sur « {self.t.get('name')} » : {exc}") from None

    def get_range(self, path: str, start: int, length: int, writer) -> None:
        self.ftp.voidcmd("TYPE I")
        conn = self.ftp.transfercmd(f"RETR {path}", rest=start or None)
        left = length
        try:
            while left and (data := conn.recv(min(CHUNK, left))):
                writer.write(data)
                left -= len(data)
        finally:
            conn.close()                                 # coupé avant la fin du fichier : le serveur le signale (426), sans gravité
        try:
            self.ftp.voidresp()
        except ftplib.Error:
            pass

    mlsd = True

    def _entries(self, directory: str) -> list[tuple[str, dict]]:
        """Contenu d'un dossier : MLSD, sinon (vsftpd…) noms seuls, puis taille et date de chacun ; sans taille : dossier."""
        if self.mlsd:
            try:
                return list(self.ftp.mlsd(directory, ["type", "size", "modify"]))
            except ftplib.error_perm as exc:
                if not str(exc).startswith("50"):
                    raise
                self.mlsd = False
        self.ftp.cwd(directory or ".")                       # dossier absent : erreur, et non une liste vide
        try:
            names = [posixpath.basename(n.rstrip("/")) for n in self.ftp.nlst()]
        except ftplib.error_perm:                            # dossier vide (550 sur certains serveurs)
            names = []
        self.ftp.voidcmd("TYPE I")
        out = []
        for name in names:
            if not name or name.startswith("."):
                continue
            try:
                size = self.ftp.size(name)
                when = self.ftp.sendcmd(f"MDTM {name}").split()[-1]
                out.append((name, {"type": "file", "size": size, "modify": when}))
            except ftplib.error_perm:
                out.append((name, {"type": "dir"}))
        self.ftp.cwd(self.home)
        return out

    def listing(self, path: str, recursive: bool, limit: int) -> dict[str, tuple[int, float]]:
        out: dict[str, tuple[int, float]] = {}
        stack = [path]
        while stack and len(out) < limit:
            current = stack.pop()
            try:
                entries = self._entries(current)
            except ftplib.error_perm as exc:
                if current == path:
                    raise TransferError(f"dossier « {path} » illisible sur « {self.t.get('name')} » : {exc}") from None
                continue
            except (OSError, EOFError, ftplib.Error) as exc:
                raise ConnectionError(f"FTP « {self.t.get('name')} » : {exc}") from None
            for name, facts in entries:
                if name.startswith((".", "#", "@")) or "/" in name:
                    continue
                full = posixpath.join(current, name) if current else name
                kind = (facts.get("type") or "").lower()
                if kind == "dir" and recursive:
                    stack.append(full)
                elif kind == "file" and len(out) < limit:
                    when = (facts.get("modify") or "19700101000000")[:14]
                    out[full] = (int(facts.get("size") or 0), datetime.strptime(when, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).timestamp())
        return out

    def delete(self, path: str) -> None:
        try:
            self.ftp.delete(path)
        except ftplib.error_perm:
            pass

    def check(self) -> str:
        base = remote_path(self.t, "") or "."
        try:
            n = len(self.ftp.nlst(base))
        except ftplib.error_perm:
            return f"connexion réussie ; dossier de base « {base} » absent (créé au premier envoi)"
        return f"connexion réussie ; {n} élément(s) dans « {base} »"


class S3Remote(Remote):
    def __init__(self, t: dict):
        super().__init__(t)
        import boto3
        from botocore.config import Config
        endpoint = (t.get("endpoint_url") or "").strip() or None
        self.bucket = t["bucket"]
        self.client = boto3.client(
            "s3", endpoint_url=endpoint, aws_access_key_id=t.get("username") or None,
            aws_secret_access_key=_secret(t) or None, region_name=t.get("region") or "us-east-1",
            verify=t.get("verify_tls") is not False,
            config=Config(signature_version="s3v4", connect_timeout=TIMEOUT, read_timeout=120,
                          retries={"max_attempts": 3}, s3={"addressing_style": "path" if endpoint else "auto"}))

    def _error(self, exc) -> Exception:
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code in ("AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch", "NoSuchBucket", "AllAccessDisabled"):
            return TransferError(f"S3 « {self.t.get('name')} » : {code}")
        return ConnectionError(f"S3 « {self.t.get('name')} » : {exc}")

    def exists(self, path: str) -> bool:
        from botocore.exceptions import ClientError
        try:
            self.client.head_object(Bucket=self.bucket, Key=path)
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return False
            raise self._error(exc) from None

    def _put(self, reader, path: str, size, overwrite: bool) -> None:
        from boto3.s3.transfer import TransferConfig
        from botocore.exceptions import BotoCoreError, ClientError
        extra = {"StorageClass": self.t["storage_class"]} if self.t.get("storage_class") else {}
        try:
            self.client.upload_fileobj(reader, self.bucket, path, ExtraArgs=extra or None,
                                       Config=TransferConfig(multipart_chunksize=64 * CHUNK, max_concurrency=4))
        except ClientError as exc:
            raise self._error(exc) from None
        except BotoCoreError as exc:
            raise ConnectionError(f"S3 « {self.t.get('name')} » : {exc}") from None

    def get(self, path: str, writer, report=None) -> int:
        from botocore.exceptions import ClientError
        progress = _Progress(None, report)
        try:
            self.client.download_fileobj(self.bucket, path, _CountingWriter(writer, progress))
        except ClientError as exc:
            raise self._read_error(exc, path) from None
        return progress.done

    def size(self, path: str) -> int:
        from botocore.exceptions import ClientError
        try:
            return self.client.head_object(Bucket=self.bucket, Key=path)["ContentLength"]
        except ClientError as exc:
            raise self._read_error(exc, path) from None

    def get_range(self, path: str, start: int, length: int, writer) -> None:
        from botocore.exceptions import BotoCoreError, ClientError
        try:
            body = self.client.get_object(Bucket=self.bucket, Key=path, Range=f"bytes={start}-{start + length - 1}")["Body"]
            for data in body.iter_chunks(CHUNK):
                writer.write(data)
        except ClientError as exc:
            raise self._read_error(exc, path) from None
        except BotoCoreError as exc:
            raise ConnectionError(f"S3 « {self.t.get('name')} » : {exc}") from None

    def _read_error(self, exc, path: str) -> Exception:
        """Raison d'une lecture refusée ; objet en stockage froid : sa restauration est demandée."""
        from botocore.exceptions import ClientError
        code = exc.response.get("Error", {}).get("Code", "")
        if code == "InvalidObjectState":                 # Glacier : restauration à demander puis attendre
            try:
                self.client.restore_object(Bucket=self.bucket, Key=path,
                                           RestoreRequest={"Days": 7, "GlacierJobParameters": {"Tier": "Standard"}})
            except ClientError as again:
                if again.response.get("Error", {}).get("Code") != "RestoreAlreadyInProgress":
                    return self._error(again)
            return ColdObject("objet en stockage froid : restauration demandée au service S3 (quelques heures)")
        if code in ("404", "NoSuchKey"):
            return TransferError(f"« {path} » introuvable sur « {self.t.get('name')} »")
        return self._error(exc)

    def listing(self, path: str, recursive: bool, limit: int) -> dict[str, tuple[int, float]]:
        from botocore.exceptions import BotoCoreError, ClientError
        prefix = path.strip("/") + "/" if path.strip("/") else ""
        out: dict[str, tuple[int, float]] = {}
        try:
            for page in self.client.get_paginator("list_objects_v2").paginate(
                    Bucket=self.bucket, Prefix=prefix, **({} if recursive else {"Delimiter": "/"})):
                for o in page.get("Contents") or []:
                    parts = o["Key"][len(prefix):].split("/")
                    if not parts[-1] or any(x.startswith((".", "#", "@")) for x in parts):       # « dossier » vide, fichier caché
                        continue
                    if o.get("StorageClass") in COLD_CLASSES:          # à restaurer d'abord : jamais demandé d'office (payant)
                        continue
                    out[o["Key"]] = (int(o["Size"]), o["LastModified"].timestamp())
                    if len(out) >= limit:
                        return out
        except ClientError as exc:
            raise self._error(exc) from None
        except BotoCoreError as exc:
            raise ConnectionError(f"S3 « {self.t.get('name')} » : {exc}") from None
        return out

    def delete(self, path: str) -> None:
        from botocore.exceptions import ClientError
        try:
            self.client.delete_object(Bucket=self.bucket, Key=path)
        except ClientError as exc:
            raise self._error(exc) from None

    def check(self) -> str:
        from botocore.exceptions import BotoCoreError, ClientError
        try:
            r = self.client.list_objects_v2(Bucket=self.bucket, Prefix=remote_path(self.t, ""), MaxKeys=5)
        except ClientError as exc:
            raise self._error(exc) from None
        except BotoCoreError as exc:
            raise ConnectionError(str(exc)) from None
        return f"connexion réussie ; seau « {self.bucket} » accessible ({r.get('KeyCount', 0)} objet(s) listé(s))"


class _CountingWriter:
    def __init__(self, raw, progress: _Progress):
        self.raw, self.progress = raw, progress

    def write(self, data) -> int:
        n = self.raw.write(data)
        self.progress.add(len(data))
        return n


def connect(t: dict, trust_any: bool = False) -> Remote:
    """Connexion à une destination. ConnectionError : passager (réseau) ; TransferError : définitif."""
    kind = t.get("kind")
    if kind == "sftp":
        return SftpRemote(t, trust_any=trust_any)
    if kind in ("ftp", "ftps"):
        return FtpRemote(t)
    if kind == "s3":
        return S3Remote(t)
    if kind == "aspera":
        from mam.workflows.aspera import AsperaRemote
        return AsperaRemote(t, trust_any=trust_any)
    raise TransferError(f"type de destination inconnu : {kind}")


def test_target(t: dict) -> dict:
    """Essai de connexion (Paramètres → Tester) : {ok, message, host_key} (empreinte reçue pour SFTP)."""
    try:
        if t.get("kind") == "tams":
            from mam.workflows.tams import TamsClient
            return {"ok": True, "message": TamsClient(t).check(), "host_key": None}
        with connect(t, trust_any=True) as r:
            message = r.check()
            key = getattr(r, "host_key", None)
            trusted = key is None or key == (t.get("host_key") or "").strip()
            if not trusted:
                message += f" — empreinte du serveur {key} non encore approuvée"
            return {"ok": trusted, "message": message, "host_key": key}
    except (TransferError, ConnectionError, OSError) as exc:
        return {"ok": False, "message": str(exc), "host_key": None}
