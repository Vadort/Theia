import io

import pytest
import redis

from mam.models import Asset


@pytest.fixture(autouse=True)
def _logged_in(ctx, auth_headers):
    """Toutes les requêtes de ce module sont authentifiées (sauf test explicite)."""
    ctx[0].headers.update(auth_headers)


def upload(client, data=b"abc", name="clip.mp4", mime="video/mp4", title="Mon clip"):
    return client.post("/assets", data={"title": title}, files={"file": (name, io.BytesIO(data), mime)})


def test_import_creates_asset_and_object(ctx):
    client, storage, Session, _ = ctx
    r = upload(client)
    assert r.status_code == 201
    body = r.json()
    assert body["title"] == "Mon clip"
    assert body["filename"] == "clip.mp4"
    assert body["mime_type"] == "video/mp4"
    assert body["size_bytes"] == 3
    assert body["status"] == "pending"
    key = f"originals/{body['id']}"
    assert storage.objects[key] == (b"abc", "video/mp4")
    with Session() as s:
        assert s.query(Asset).one().storage_key == key


def test_storage_key_ignores_user_filename(ctx):
    client, storage, _, _ = ctx
    r = upload(client, name="../../etc/passwd")
    assert r.status_code == 201
    assert list(storage.objects) == [f"originals/{r.json()['id']}"]


def test_rejects_too_large(ctx, monkeypatch):
    client, storage, _, _ = ctx
    monkeypatch.setenv("MAX_UPLOAD_BYTES", "2")
    assert upload(client).status_code == 413
    assert storage.objects == {}


def test_rejects_empty_file(ctx):
    client, _, _, _ = ctx
    assert upload(client, data=b"").status_code == 400


def test_requires_title(ctx):
    client, _, _, _ = ctx
    assert upload(client, title="").status_code == 422


def test_storage_failure_returns_502_without_row(ctx):
    client, storage, Session, _ = ctx
    storage.fail = True
    assert upload(client).status_code == 502
    with Session() as s:
        assert s.query(Asset).count() == 0


def test_import_creates_index_task(ctx):
    client, _, _, queue = ctx
    asset_id = upload(client).json()["id"]
    task = queue.reserve("index", 0.1)
    assert (task.type, task.asset_id) == ("index", asset_id)


def test_import_succeeds_when_queue_down(ctx, monkeypatch):
    client, _, _, queue = ctx

    def down(*_):
        raise redis.ConnectionError("down")

    monkeypatch.setattr(queue, "enqueue", down)
    r = upload(client)
    assert r.status_code == 201 and r.json()["status"] == "pending"


from mam.models import AssetStatus  # noqa: E402


def seed(Session):
    rows = [
        ("Interview Marie", "interview_marie.mp4", "video/mp4", AssetStatus.INDEXED),
        ("Logo 100%", "logo.png", "image/png", AssetStatus.PENDING),
        ("Interview Paul", "paul.mov", "video/quicktime", AssetStatus.FAILED),
        ("Jingle", "jingle.mp3", "audio/mpeg", AssetStatus.INDEXED),
    ]
    from mam.permissions import default_folder
    with Session() as s:
        folder_id = default_folder(s).id
        for i, (title, name, mime, st) in enumerate(rows):
            s.add(Asset(title=title, filename=name, mime_type=mime, size_bytes=1,
                        storage_key=f"originals/{i}", status=st, folder_id=folder_id))
        s.commit()


def titles(r):
    assert r.status_code == 200, r.text
    return sorted(a["title"] for a in r.json()["items"])


def test_search_by_title_case_insensitive(ctx):
    client, _, Session, _ = ctx
    seed(Session)
    assert titles(client.get("/assets", params={"title": "interview"})) == ["Interview Marie", "Interview Paul"]


def test_search_by_filename(ctx):
    client, _, Session, _ = ctx
    seed(Session)
    assert titles(client.get("/assets", params={"filename": "MARIE"})) == ["Interview Marie"]


def test_search_by_exact_type_and_family(ctx):
    client, _, Session, _ = ctx
    seed(Session)
    assert titles(client.get("/assets", params={"type": "video/mp4"})) == ["Interview Marie"]
    assert titles(client.get("/assets", params={"type": "video"})) == ["Interview Marie", "Interview Paul"]


def test_search_by_status(ctx):
    client, _, Session, _ = ctx
    seed(Session)
    assert titles(client.get("/assets", params={"status": "indexed"})) == ["Interview Marie", "Jingle"]
    assert client.get("/assets", params={"status": "bogus"}).status_code == 422


def test_search_filters_combine(ctx):
    client, _, Session, _ = ctx
    seed(Session)
    r = client.get("/assets", params={"title": "interview", "type": "video", "status": "failed"})
    assert titles(r) == ["Interview Paul"]


def test_search_wildcards_are_literal(ctx):
    client, _, Session, _ = ctx
    seed(Session)
    assert titles(client.get("/assets", params={"title": "%"})) == ["Logo 100%"]
    assert titles(client.get("/assets", params={"title": "_"})) == []


def test_search_pagination(ctx):
    client, _, Session, _ = ctx
    seed(Session)
    all_ids = [a["id"] for a in client.get("/assets").json()["items"]]
    assert len(all_ids) == 4
    page = client.get("/assets", params={"limit": 2, "offset": 2}).json()["items"]
    assert [a["id"] for a in page] == all_ids[2:]
    assert client.get("/assets", params={"limit": 101}).status_code == 422


def test_assets_require_session(ctx):
    client = ctx[0]
    client.headers.pop("Authorization")
    assert upload(client).status_code == 401
    assert client.get("/assets").status_code == 401
    assert client.get("/assets", headers={"Authorization": "Bearer mam_sess_faux"}).status_code == 401


def test_upload_is_audited(ctx, caplog):
    import logging
    client = ctx[0]
    with caplog.at_level(logging.INFO, logger="mam.audit"):
        asset_id = upload(client).json()["id"]
    [rec] = [r for r in caplog.records if getattr(r, "action", None) == "asset_uploaded"]
    assert rec.target_id == asset_id and rec.target_type == "asset" and rec.user_id


def test_upload_goes_to_default_folder(ctx):
    from mam.models import Folder
    client, _, Session, _ = ctx
    asset_id = upload(client).json()["id"]
    with Session() as s:
        folder = s.get(Folder, s.get(Asset, __import__("uuid").UUID(asset_id)).folder_id)
    assert folder.name == "Médias" and folder.parent_id is None


@pytest.mark.parametrize("name,sent,stored", [("P1010261.MOV", "application/octet-stream", "video/quicktime"),
                                              ("rush.MXF", "application/octet-stream", "application/mxf"),
                                              ("clip.mkv", "", "video/x-matroska"),
                                              ("clip.mov", "video/quicktime", "video/quicktime")])
def test_generic_browser_type_replaced_by_extension_type(ctx, name, sent, stored):
    client, storage, _, _ = ctx
    r = upload(client, name=name, mime=sent)
    assert r.status_code == 201 and r.json()["mime_type"] == stored
    assert storage.objects[f"originals/{r.json()['id']}"][1] == stored
