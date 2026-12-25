"""Client du stockage objet S3-compatible (MinIO en local)."""
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import BinaryIO

import boto3
from botocore.client import Config
from botocore.exceptions import BotoCoreError, ClientError

from mam.config import get_settings


class StorageError(Exception):
    """Échec d'une opération sur le stockage objet."""


class ObjectNotFound(StorageError):
    """Objet absent du stockage."""


class RangeNotSatisfiable(StorageError):
    """Plage d'octets demandée hors du fichier (HTTP 416)."""


@dataclass
class StoredObject:
    """Contenu d'un objet lu en flux. `content_range` est renseigné pour une lecture partielle."""
    chunks: Iterator[bytes]
    length: int
    content_range: str | None
    close: Callable[[], None]


class S3Storage:
    def __init__(self, client, bucket: str):
        self.client = client
        self.bucket = bucket
        self._bucket_ready = False

    def ensure_bucket(self) -> None:
        if self._bucket_ready:
            return
        try:
            self.client.head_bucket(Bucket=self.bucket)
        except ClientError:
            try:
                self.client.create_bucket(Bucket=self.bucket)
            except (BotoCoreError, ClientError) as exc:
                raise StorageError(f"bucket {self.bucket!r} indisponible") from exc
        except BotoCoreError as exc:
            raise StorageError("stockage objet injoignable") from exc
        self._bucket_ready = True

    def ping(self) -> None:
        """Vérifie que le stockage répond et accepte nos identifiants (bucket absent = OK, il sera créé)."""
        try:
            self.client.head_bucket(Bucket=self.bucket)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") not in ("404", "NoSuchBucket"):
                raise StorageError("stockage objet : accès refusé ou erreur") from exc
        except BotoCoreError as exc:
            raise StorageError("stockage objet injoignable") from exc

    def put(self, key: str, fileobj: BinaryIO, content_type: str) -> None:
        self.ensure_bucket()
        try:
            self.client.upload_fileobj(fileobj, self.bucket, key, ExtraArgs={"ContentType": content_type})
        except (BotoCoreError, ClientError) as exc:
            raise StorageError(f"échec de l'envoi de {key!r}") from exc

    # Envoi par morceaux (mam.api.chunked_uploads).
    def _multipart(self, call, **args):
        try:
            return call(Bucket=self.bucket, **args)
        except (BotoCoreError, ClientError) as exc:
            raise StorageError("échec de l'envoi par morceaux") from exc

    def multipart_start(self, key: str, content_type: str) -> str:
        self.ensure_bucket()
        return self._multipart(self.client.create_multipart_upload, Key=key, ContentType=content_type)["UploadId"]

    def multipart_put(self, key: str, upload_id: str, number: int, fileobj: BinaryIO, size: int) -> None:
        self._multipart(self.client.upload_part, Key=key, UploadId=upload_id, PartNumber=number, Body=fileobj, ContentLength=size)

    def multipart_parts(self, key: str, upload_id: str) -> list[dict]:
        """Morceaux reçus : [{PartNumber, ETag, Size}]."""
        out, after = [], 0
        while True:
            page = self._multipart(self.client.list_parts, Key=key, UploadId=upload_id, PartNumberMarker=after)
            out += [{k: p[k] for k in ("PartNumber", "ETag", "Size")} for p in page.get("Parts") or []]
            if not page.get("IsTruncated"):
                return out
            after = page["NextPartNumberMarker"]

    def multipart_complete(self, key: str, upload_id: str, parts: list[dict]) -> None:
        self._multipart(self.client.complete_multipart_upload, Key=key, UploadId=upload_id,
                        MultipartUpload={"Parts": [{"PartNumber": p["PartNumber"], "ETag": p["ETag"]} for p in parts]})

    def multipart_abort(self, key: str, upload_id: str) -> None:
        """Efface les morceaux ; un envoi déjà disparu n'est pas une erreur."""
        try:
            self.client.abort_multipart_upload(Bucket=self.bucket, Key=key, UploadId=upload_id)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "NoSuchUpload":
                raise StorageError("échec de l'annulation de l'envoi") from exc
        except BotoCoreError as exc:
            raise StorageError("stockage objet injoignable") from exc

    def download(self, key: str, fileobj: BinaryIO) -> None:
        try:
            self.client.download_fileobj(self.bucket, key, fileobj)
        except (BotoCoreError, ClientError) as exc:
            raise StorageError(f"échec du téléchargement de {key!r}") from exc

    def open(self, key: str, byte_range: str | None = None) -> StoredObject:
        """Lecture en flux, entière ou partielle (`byte_range` au format HTTP « bytes=début-fin »)."""
        kwargs = {"Bucket": self.bucket, "Key": key}
        if byte_range:
            kwargs["Range"] = byte_range
        try:
            r = self.client.get_object(**kwargs)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code in ("NoSuchKey", "404", "NotFound"):
                raise ObjectNotFound(key) from exc
            if code == "InvalidRange":
                raise RangeNotSatisfiable(key) from exc
            raise StorageError(f"échec de la lecture de {key!r}") from exc
        except BotoCoreError as exc:
            raise StorageError("stockage objet injoignable") from exc
        body = r["Body"]
        return StoredObject(body.iter_chunks(64 * 1024), r["ContentLength"], r.get("ContentRange"), body.close)

    def probe_source(self, key: str, expires: int = 300) -> str:
        """URL signée de courte durée (lecture seule de cet objet) : ffprobe n'en lit que les octets utiles
        (requêtes partielles) au lieu d'un téléchargement complet. Secret : ne jamais la journaliser."""
        try:
            return self.client.generate_presigned_url("get_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=expires)
        except (BotoCoreError, ClientError) as exc:
            raise StorageError("URL de lecture indisponible") from exc

    def copy(self, src: str, dst: str, on_progress=None) -> None:
        """Copie dans le stockage objet, côté serveur (aucun octet ne transite par le service ; découpée en
        parties). `on_progress(octets)` : appelé à chaque partie copiée."""
        self.ensure_bucket()
        try:
            self.client.copy({"Bucket": self.bucket, "Key": src}, self.bucket, dst, Callback=on_progress)
        except (BotoCoreError, ClientError) as exc:
            raise StorageError(f"échec de la copie de {src!r}") from exc

    def version(self, key: str) -> tuple[str, int]:
        """Version (ETag) et taille d'un objet : change si le fichier est remplacé sous la même clé."""
        try:
            head = self.client.head_object(Bucket=self.bucket, Key=key)
        except (BotoCoreError, ClientError) as exc:
            raise StorageError(f"échec de la lecture de {key!r}") from exc
        return str(head.get("ETag") or ""), int(head["ContentLength"])

    def size(self, key: str) -> int:
        try:
            return int(self.client.head_object(Bucket=self.bucket, Key=key)["ContentLength"])
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                raise ObjectNotFound(key) from exc
            raise StorageError(f"taille de {key!r} indisponible") from exc
        except BotoCoreError as exc:
            raise StorageError(f"taille de {key!r} indisponible") from exc

    def delete(self, key: str) -> None:
        try:
            self.client.delete_object(Bucket=self.bucket, Key=key)
        except (BotoCoreError, ClientError) as exc:
            raise StorageError(f"échec de la suppression de {key!r}") from exc

    def delete_prefix(self, prefix: str) -> int:
        """Supprime tous les objets sous `prefix` (lus dans le stockage, pas déduits de la base) ; nombre supprimé."""
        if not prefix or not prefix.endswith("/"):
            raise ValueError("préfixe de dossier attendu (se termine par /)")
        removed, token = 0, None
        try:
            while True:
                page = self.client.list_objects_v2(Bucket=self.bucket, Prefix=prefix,
                                                   **({"ContinuationToken": token} if token else {}))
                keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
                if keys:
                    self.client.delete_objects(Bucket=self.bucket, Delete={"Objects": keys, "Quiet": True})
                    removed += len(keys)
                if not page.get("IsTruncated"):
                    return removed
                token = page.get("NextContinuationToken")
        except (BotoCoreError, ClientError) as exc:
            raise StorageError(f"échec de la suppression de {prefix!r}") from exc


@lru_cache
def get_storage():
    """Stockage objet, précédé du routage vers les stockages réseau (originaux indexés en place)."""
    from mam.storages.files import RoutingStorage
    return RoutingStorage(get_s3_storage(), get_settings().storage_mount_root)


@lru_cache
def get_s3_storage() -> S3Storage:
    s = get_settings()
    client = boto3.client(
        "s3",
        endpoint_url=s.s3_endpoint_url,
        aws_access_key_id=s.s3_access_key,
        aws_secret_access_key=s.s3_secret_key,
        region_name=s.s3_region,
        # Pool de 50 connexions : celui par défaut (10) débordait sous la charge (lectures de proxys simultanées dans
        # les 4 processus de l'API, téléchargements du transcoder : « Connection pool is full, discarding connection »).
        config=Config(s3={"addressing_style": "path"}, connect_timeout=5, retries={"max_attempts": 2},
                      max_pool_connections=50),
    )
    return S3Storage(client, s.s3_bucket)
