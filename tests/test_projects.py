"""Projets de montage liés aux médias (mam.projects) : médias cités, liens automatiques et manuels, droits, versions."""
import gzip
import io
import uuid
import zipfile

import pytest

from mam import projects
from mam.indexer.worker import Indexer
from mam.models import Asset, AssetLink, AssetStatus
from mam.permissions import create_folder
from test_send_to import env  # noqa: F401
from test_storages import FakeMounterClient, api, scan_env, smb  # noqa: F401  (fixtures)

PRPROJ = gzip.compress(('<PremiereData><Media><ActualMediaFilePath>C:\\Rushes\\Été &amp; plage.mov</ActualMediaFilePath>'
                        '<FilePath>/Volumes/NAS/A001.MXF</FilePath><Name>file%20deux.mp4</Name></Media></PremiereData>').encode())


def _zip(**members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


def test_names_are_read_from_each_format():
    read = lambda data: projects.cited_media(io.BytesIO(data))  # noqa: E731
    assert read(PRPROJ) == ["Été & plage.mov", "A001.MXF", "file deux.mp4"]
    assert read(_zip(**{"project.xml": "<A>x</A>", "MediaPool/a.xml": "<Name>B 002.mov</Name><P>D:\\r\\son.wav</P>"})) == ["B 002.mov", "son.wav"]
    assert read(b'RIFX\x00\x00\x01\x00Egg!\x00{"fullpath":"/Users/x/logo.png"}\xff\xfe\x00') == ["logo.png"]
    assert read("\x00RIFX /n/clip.mov\x00".encode("utf-16-le")) == ["clip.mov"]
    assert read(b"* FROM CLIP NAME: plan 1.mxf\n") == ["plan 1.mxf"]
    assert read(b"rien : v1.0.mode, truc.movie") == [] and read(b"") == []


def test_a_name_across_two_blocks_is_whole_and_unique():
    data = b"<x>" + b"a" * (projects.CHUNK - 12) + b"</x><p>A001_C002.mov</p>" + b" " * 3000 + b"<p>fin.wav</p>"
    assert projects.cited_media(io.BytesIO(data)) == ["A001_C002.mov", "fin.wav"]


def test_reading_is_bounded(monkeypatch):
    monkeypatch.setattr(projects, "MAX_READ", 1024 * 1024)
    bomb = gzip.compress(b"\0" * (20 * 1024 * 1024) + b"<p>loin.mov</p>")
    assert projects.cited_media(io.BytesIO(bomb)) == []


class Store:
    def __init__(self, data):
        self.data = data

    def download(self, key, f):
        f.write(self.data)


def _add(s, folder_id, filename, **kw):
    a = Asset(id=uuid.uuid4(), title=filename.rsplit(".", 1)[0], filename=filename, mime_type=projects_mime(filename), size_bytes=10,
              storage_key=f"originals/{uuid.uuid4()}", folder_id=folder_id, status=AssetStatus.INDEXED, **kw)
    s.add(a)
    s.flush()
    return a


def projects_mime(name):
    from mam.mediatypes import mime_for
    return mime_for(name)


def test_indexing_links_the_cited_media(env):  # noqa: F811
    client, Session, queue, folders, login, login_op, root, ids = env
    with Session() as s:
        home = s.get(Asset, ids["asset"]).folder_id
        other = create_folder(s, "Ailleurs", None)
        s.flush()
        a001, twin, plage = _add(s, home, "a001.mxf"), _add(s, other.id, "A001.mxf"), _add(s, other.id, "Été & plage.mov")
        project = _add(s, home, "montage.prproj")
        s.commit()
        pid, wanted, left = project.id, {a001.id, plage.id}, twin.id
    worker = Indexer(Session, Store(PRPROJ), queue, probe=lambda *a: pytest.fail("ffprobe inutile"))
    worker.index(str(pid))
    with Session() as s:
        p = s.get(Asset, pid)
        assert p.status is AssetStatus.INDEXED and p.media_metadata["project"]["software"] == "Premiere Pro"
        assert len(p.media_metadata["project"]["media"]) == 3
        links = s.query(AssetLink).all()
        assert {ln.media_id for ln in links} == wanted and left not in wanted and all(ln.auto and ln.document_id == pid for ln in links)
    Indexer(Session, Store(gzip.compress(b"<p>A001.mxf</p>")), queue).index(str(pid))          # nouvelle version : relue
    with Session() as s:
        assert [ln.media_id for ln in s.query(AssetLink)] == [a001.id]
    Indexer(Session, Store(b"\x1f\x8bcass\xc3\xa9"), queue).index(str(pid))                       # illisible : liens gardés
    with Session() as s:
        assert s.get(Asset, pid).status is AssetStatus.INDEXED and s.query(AssetLink).count() == 1


def test_manual_link_rights_and_removal(env):  # noqa: F811
    client, Session, queue, folders, login, login_op, root, ids = env
    h = login("admin")
    media = str(ids["asset"])
    with Session() as s:
        home = s.get(Asset, ids["asset"]).folder_id
        secret = create_folder(s, "Secret", None)
        s.flush()
        project, hidden = str(_add(s, home, "habillage.aep").id), str(_add(s, secret.id, "resolve.drp").id)
        s.commit()
    assert client.post(f"/assets/{media}/links", headers=h, json={"asset_id": media}).status_code == 422
    for _ in range(2):                                                    # déjà lié : sans effet
        assert client.post(f"/assets/{media}/links", headers=h, json={"asset_id": project}).status_code == 204
    assert client.post(f"/assets/{hidden}/links", headers=h, json={"asset_id": media}).status_code == 204
    rows = client.get(f"/assets/{media}/links", headers=h).json()
    assert [(r["software"], r["file_version"], r["auto"], r["can_edit"]) for r in rows] == [
        ("After Effects", 1, False, True), ("DaVinci Resolve", 1, False, True)]
    assert [r["id"] for r in client.get(f"/assets/{project}/links", headers=h).json()] == [media]
    seen = client.get(f"/assets/{media}/links", headers=login_op())                  # lecteur du NAS, sans accès à « Secret »
    assert seen.status_code == 200 and [(r["id"], r["can_edit"]) for r in seen.json()] == [(project, False)]
    assert client.post(f"/assets/{media}/links", headers=login_op(), json={"asset_id": project}).status_code == 403
    assert client.delete(f"/assets/{project}/links/{media}", headers=h).status_code == 204          # depuis l'autre fiche
    assert client.delete(f"/assets/{media}/links/{project}", headers=h).status_code == 404
    assert client.delete(f"/assets/{hidden}", headers=h).status_code == 204                          # le média reste
    assert client.get(f"/assets/{media}", headers=h).status_code == 200


def test_project_folder_keeps_its_tree(env):  # noqa: F811
    client, Session, queue, folders, login, login_op, root, ids = env
    h, media = login("admin"), str(ids["asset"])

    def upload(name, data, **form):
        r = client.post("/assets", headers=h, data={"title": name, **form}, files={"file": (name, data, "application/octet-stream")})
        assert r.status_code == 201, r.text
        return r.json()["id"]
    project, lut, voice = upload("film.drp", _zip(a="b")), upload("log.cube", b"LUT_3D_SIZE 2"), upload("voix.wav", b"RIFFson")
    put = lambda other, **body: client.post(f"/assets/{project}/links", headers=h, json={"asset_id": other, **body}).status_code  # noqa: E731
    for bad in ("../x", "/etc/x", "a//b", "C:\\x", "a/\x00", "x" * 1001):
        assert put(lut, path=bad) == 422, bad
    assert [put(project, path="Projets/film.drp"), put(lut, path="Étalonnage/log.cube"), put(voice)] == [204] * 3
    rows = {r["title"]: (r["path"], r["grade"]) for r in client.get(f"/assets/{project}/links", headers=h).json()}
    assert rows == {"log.cube": ("Étalonnage/log.cube", "LUT"), "voix.wav": (None, None)}
    r = client.get(f"/assets/{project}/project.zip", headers=h)
    assert r.status_code == 200 and "film.drp.zip" in r.headers["content-disposition"], r.text
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        assert z.testzip() is None and sorted(z.namelist()) == ["Médias/voix.wav", "Projets/film.drp", "Étalonnage/log.cube"]
        assert z.read("Étalonnage/log.cube") == b"LUT_3D_SIZE 2"
    assert client.get(f"/assets/{project}/project.zip").status_code == 401
    assert put(media) == 204                                                # original absent du stockage : l'archive reste complète
    with zipfile.ZipFile(io.BytesIO(client.get(f"/assets/{project}/project.zip", headers=h).content)) as z:
        assert z.testzip() is None and z.read("FICHIERS MANQUANTS.txt").decode() == "Médias/jt.mxf\n" and len(z.namelist()) == 4


def test_two_files_never_share_a_place():
    a = [Asset(id=uuid.uuid4(), filename=n) for n in ("p.prproj", "A.mov", "a.mov", "../x.mov")]
    assert [p for p, _ in projects.tree(a[0], [(x, None) for x in a[1:]], None)] == ["p.prproj", "Médias/A.mov", "Médias/a (2).mov", "Médias/_x.mov"]
