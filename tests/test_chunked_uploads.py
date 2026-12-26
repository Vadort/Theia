"""Envoi par morceaux (/uploads), appels S3 correspondants et extension Premiere Pro servie par Theia."""
import io
import json
import zipfile
from datetime import timedelta

import pytest
from botocore.exceptions import ClientError

from mam.api import chunked_uploads
from mam.models import Asset, ChunkedUpload
from mam.storage import S3Storage
from tests.test_workflows import world  # noqa: F401


class FakeS3:
    """Le comportement de S3 utile ici : morceaux remplaçables, liste paginée, assemblage dans l'ordre."""

    def __init__(self):
        self.open, self.objects, self.page = {}, {}, 2

    def head_bucket(self, **k): pass

    def create_multipart_upload(self, Bucket, Key, ContentType):
        self.open["u-" + Key] = {}
        return {"UploadId": "u-" + Key}

    def _get(self, uid):
        if uid not in self.open:
            raise ClientError({"Error": {"Code": "NoSuchUpload"}}, "x")
        return self.open[uid]

    def upload_part(self, Bucket, Key, UploadId, PartNumber, Body, ContentLength):
        data = Body.read()
        assert len(data) == ContentLength
        self._get(UploadId)[PartNumber] = data

    def list_parts(self, Bucket, Key, UploadId, PartNumberMarker):
        rest = sorted(n for n in self._get(UploadId) if n > PartNumberMarker)
        now = rest[:self.page]
        return {"Parts": [{"PartNumber": n, "ETag": str(n), "Size": len(self.open[UploadId][n])} for n in now], "IsTruncated": len(rest) > len(now),
                "NextPartNumberMarker": now[-1] if now else 0}

    def complete_multipart_upload(self, Bucket, Key, UploadId, MultipartUpload):
        parts = self._get(UploadId)
        self.objects[Key] = b"".join(parts[p["PartNumber"]] for p in MultipartUpload["Parts"])
        del self.open[UploadId]

    def abort_multipart_upload(self, Bucket, Key, UploadId):
        self._get(UploadId)
        del self.open[UploadId]


@pytest.fixture()
def s3(world, monkeypatch):  # noqa: F811
    client = world[0]
    from mam.api.main import app
    from mam.storage import get_storage
    fake = FakeS3()
    monkeypatch.setitem(app.dependency_overrides, get_storage, lambda: S3Storage(fake, "b"))
    monkeypatch.setattr(chunked_uploads, "PART", 10)
    return client, world[1], world[2], world[3], fake


def test_upload_resume_complete(s3):
    client, Session, h, ids, fake = s3
    data = bytes(range(45))
    r = client.post("/uploads", headers=h["alice"], json={"title": " Montage ", "filename": "m.mxf", "size_bytes": 45, "folder_id": str(ids["rushes"])})
    assert r.status_code == 201, r.text
    up = r.json()
    url = f"/uploads/{up['id']}"
    assert (up["part_size"], up["parts"], up["done"]) == (10, 5, [])
    for n in (1, 3, 5):
        assert client.put(f"{url}/parts/{n}", headers=h["alice"], content=data[(n - 1) * 10:n * 10]).status_code == 204
    assert client.put(f"{url}/parts/2", headers=h["alice"], content=b"court").status_code == 400
    assert client.put(f"{url}/parts/2", headers=h["alice"], content=b"x" * 11).status_code == 413
    assert client.put(f"{url}/parts/6", headers=h["alice"], content=b"x").status_code == 422
    assert client.get(url, headers=h["alice"]).json()["done"] == [1, 3, 5]                  # reprise
    r = client.post(f"{url}/complete", headers=h["alice"])
    assert r.status_code == 409 and "2, 4" in r.text
    assert client.get(url, headers=h["bob"]).status_code == 404                              # envoi d'un autre
    for n in (2, 4):
        client.put(f"{url}/parts/{n}", headers=h["alice"], content=data[(n - 1) * 10:n * 10])
    r = client.post(f"{url}/complete", headers=h["alice"])
    assert r.status_code == 201 and r.json()["title"] == "Montage"
    assert client.post(f"{url}/complete", headers=h["alice"]).json() == r.json()              # réponse perdue : même média
    assert fake.objects == {f"originals/{up['id']}": data}
    with Session() as s:
        a = s.get(Asset, __import__("uuid").UUID(up["id"]))
        assert (a.size_bytes, a.filename, a.status.value) == (45, "m.mxf", "pending") and s.query(ChunkedUpload).count() == 0


def test_refusals_cancel_and_expiry(s3):
    client, Session, h, ids, fake = s3
    body = {"title": "a", "filename": "a.mov", "size_bytes": 5, "folder_id": str(ids["rushes"])}
    assert client.post("/uploads", json=body).status_code == 401
    assert client.post("/uploads", headers=h["bob"], json=body).status_code == 403                 # lecture seule
    assert client.post("/uploads", headers=h["bob"], json={**body, "folder_id": str(ids["prets"])}).status_code in (403, 404)
    assert client.post("/uploads", headers=h["alice"], json={**body, "size_bytes": 10**15}).status_code == 413
    assert client.post("/uploads", headers=h["alice"], json={**body, "filename": "a.cube"}).status_code == 422
    first = client.post("/uploads", headers=h["alice"], json=body).json()["id"]
    assert client.delete(f"/uploads/{first}", headers=h["alice"]).status_code == 204 and not fake.open
    old = client.post("/uploads", headers=h["alice"], json=body).json()["id"]
    with Session() as s:
        row = s.query(ChunkedUpload).one()
        row.created_at = row.created_at - timedelta(hours=25)
        s.commit()
    assert client.get(f"/uploads/{old}", headers=h["alice"]).status_code == 404
    for _ in range(chunked_uploads.MAX_OPEN):
        assert client.post("/uploads", headers=h["alice"], json=body).status_code == 201     # l'ancien est purgé
    assert client.post("/uploads", headers=h["alice"], json=body).status_code == 409


@pytest.mark.parametrize(("name", "app"), [("premiere", "premierepro"), ("aftereffects", "aftereffects")])
def test_adobe_extensions(world, name, app):  # noqa: F811
    r = world[0].get(f"/integrations/{name}.ccx")
    z = zipfile.ZipFile(io.BytesIO(r.content))
    manifest = json.loads(z.read("manifest.json"))
    assert set(z.namelist()) == {"manifest.json", "index.html", "main.js", "core.js", "config.js", "style.css", "host.js", f"{name}.js"}
    assert manifest["host"]["app"] == app and manifest["id"] == f"org.theia.{name}" and f"./{name}.js".encode() in z.read("host.js")
    assert manifest["requiredPermissions"]["network"]["domains"] == ["http://localhost:8000", "http://testserver"]
    assert b"http://localhost:8000" in z.read("config.js") and "mam_pat_" not in r.text
