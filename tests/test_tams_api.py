"""API TAMS en lecture seule : réponses conformes aux schémas officiels (tests/fixtures/tams), droits, pages, direct, segments gardés."""
import json
import pathlib
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012
from sqlalchemy import delete

from mam import live, tams
from mam.auth import hash_password
from mam.models import (AppSetting, Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, FolderGrant, FolderRole, IngestRecording, User,
                        UserCapability)
from mam.permissions import create_folder

PASSWORD = "Mot-de-passe-1"
SCHEMAS = pathlib.Path(__file__).parent / "fixtures" / "tams"
VIDEO = {"detected_kind": "video", "format_name": "mxf", "streams": [
    {"codec_type": "video", "codec_name": "mpeg2video", "width": 1920, "height": 1080, "r_frame_rate": "25/1", "field_order": "tt", "pix_fmt": "yuv422p"},
    {"codec_type": "audio", "codec_name": "pcm_s24le", "sample_rate": "48000", "channels": 2},
    {"codec_type": "audio", "codec_name": "pcm_s24le", "sample_rate": "48000", "channels": 1}]}


def _load(uri):
    return Resource.from_contents(json.loads((SCHEMAS / uri.rsplit("/", 1)[-1]).read_text()), default_specification=DRAFT202012)


REGISTRY = Registry(retrieve=_load)


def check(schema: str, doc) -> None:
    """Le document respecte le schéma officiel."""
    errors = [f"{'/'.join(map(str, e.absolute_path))}: {e.message[:300]}" for e in Draft202012Validator(_load(schema).contents, registry=REGISTRY).iter_errors(doc)]
    assert not errors, (schema, errors[:5])


@pytest.fixture
def world(ctx):
    client, storage, Session, queue = ctx
    with Session() as s:
        users = {n: User(email=f"{n}@example.org", password_hash=hash_password(PASSWORD), is_admin=n == "admin") for n in ("admin", "lecteur", "autre")}
        s.add_all(users.values())
        s.flush()
        folder = create_folder(s, "Rushes", None)
        s.flush()
        s.add(FolderGrant(folder_id=folder.id, user_id=users["lecteur"].id, role=FolderRole.READER))
        s.add(AppSetting(key=tams.SETTING_KEY, value={"enabled": True, "live_days": 0}))
        ids = {"folder": folder.id}
        now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        for i, (name, title, meta, duration) in enumerate((("video", "Plateau", VIDEO, 12.48), ("son", "Interview", {"detected_kind": "audio", "streams": VIDEO["streams"][1:2]}, 3.0),
                                                          ("image", "Logo", {"detected_kind": "image", "streams": [{"codec_type": "video", "codec_name": "png", "width": 640, "height": 360}]}, None))):
            a = Asset(title=title, filename={"video": "plateau.mxf", "son": "itw.wav", "image": "logo.png"}[name], mime_type="application/octet-stream", size_bytes=10,
                      storage_key=f"originals/{name}", folder_id=folder.id, status=AssetStatus.INDEXED, media_metadata=meta, duration_seconds=duration,
                      created_at=now + timedelta(minutes=i), fields={"lieu": "Paris", "mots": ["a", "b"]})
            s.add(a)
            s.flush()
            ids[name] = a.id
            storage.objects[a.storage_key] = (b"0123456789", "application/octet-stream")
        s.add(Derivative(asset_id=ids["video"], kind=DerivativeKind.PROXY, status=DerivativeStatus.READY, storage_key="proxies/v.mp4", format="mp4", width=1024, height=576, size_bytes=5))
        storage.objects["proxies/v.mp4"] = (b"proxy", "video/mp4")
        s.commit()

    def login(name):
        r = client.post("/auth/login", json={"email": f"{name}@example.org", "password": PASSWORD})
        return {"Authorization": f"Bearer {r.json()['access_token']}"}
    return client, Session, storage, ids, {n: login(n) for n in ("admin", "lecteur", "autre")}


def add_live(Session, storage, folder_id, status="live", segments=(2.0, 2.0, 1.52), asset_id=None):
    with Session() as s:
        r = IngestRecording(source_name="Plateau SRT", protocol="srt", status="receiving", folder_id=folder_id, asset_id=asset_id or uuid.uuid4(), live_status=status,
                            live_segments=list(segments))
        s.add(r)
        s.commit()
        for key in (live.init_key(r.id), *(live.segment_key(r.id, i) for i in range(len(segments)))):
            storage.objects[key] = (b"moov mp4a " + key.encode(), "video/mp4")
        return r.id, r.asset_id


def test_identifiers_are_reversible_and_valid():
    a = uuid.uuid4()
    for part in ("", "v", "a3"):
        for rendition in tams.RENDITIONS:
            f = uuid.UUID(tams.flow_uuid(a, rendition, part))
            assert f.version == a.version and f.variant == a.variant and a in tams.asset_candidates(f, True)
    assert tams.source_uuid(a) == str(a)
    assert len(set(tams.FLOW_MASKS.values()) | set(tams.SOURCE_MASKS.values())) == len(tams.FLOW_MASKS) + len(tams.SOURCE_MASKS)


def test_time_values():
    assert tams.ts(1_500_000_000) == "1:500000000" and tams.parse_ts("-0:5") == -5
    assert tams.parse_range("()") is None and tams.parse_range("[0:0_") == (0, True, None, True)
    inside = lambda text: tams.overlaps(tams.parse_range(text), 10, 20)  # noqa: E731
    assert [inside(x) for x in ("[0:20_0:30)", "[0:19_0:30)", "[0:0_0:10)", "[0:0_0:10]", "(0:19_", "[0:12]")] == [False, True, False, True, False, True]
    with pytest.raises(ValueError):
        tams.parse_range("demain")


def test_disabled_by_default_and_read_only(world):
    client, Session, storage, ids, h = world
    assert client.get("/settings/tams", headers=h["lecteur"]).status_code == 403
    assert client.put("/settings/tams", headers=h["admin"], json={"enabled": False, "live_days": 3}).json() == {"enabled": False, "live_days": 3}
    assert client.get("/tams/service", headers=h["admin"]).status_code == 404
    client.put("/settings/tams", headers=h["admin"], json={"enabled": True})
    assert client.get("/tams/service").status_code == 401
    for method, path in (("PUT", f"/tams/flows/{uuid.uuid4()}"), ("POST", "/tams/service"), ("DELETE", f"/tams/flows/{uuid.uuid4()}")):
        assert client.request(method, path, headers=h["admin"]).status_code == 405
    check("service.json", client.get("/tams/service", headers=h["admin"]).json())
    check("storage-backends-list.json", client.get("/tams/service/storage-backends", headers=h["admin"]).json())
    assert client.get("/tams", headers=h["admin"]).status_code == 200
    assert client.get("/tams/service/webhooks", headers=h["admin"]).status_code == 404


def test_sources_and_flows_follow_the_official_schemas(world):
    client, Session, storage, ids, h = world
    add_live(Session, storage, ids["folder"])
    sources, flows = (client.get(f"/tams/{x}", headers=h["admin"]) for x in ("sources", "flows"))
    for s in sources.json():
        check("source.json", s)
    for f in flows.json():
        check("flow-get.json", f)
        assert client.get(f"/tams/flows/{f['id']}", headers=h["admin"]).json() == f
        assert any(s["id"] == f["source_id"] for s in sources.json())
    # vidéo + 2 sons : 1 multi + 3 ; proxy : multi + 2 ; son : 1 ; image : 1 ; direct : multi + 2
    assert len(flows.json()) == 4 + 3 + 1 + 1 + 3
    assert [s["format"].rsplit(":", 1)[1] for s in sources.json() if s["id"] == str(ids["video"])] == ["multi"]
    main = next(f for f in flows.json() if f["id"] == tams.flow_uuid(ids["video"], "original"))
    assert main["container"] == "application/mxf" and main["timerange"] == "[0:0_12:480000000)" and main["tags"]["_theia_field_lieu"] == "Paris"
    picture = next(f for f in flows.json() if f["id"] == main["flow_collection"][0]["id"])
    assert picture["essence_parameters"]["interlace_mode"] == "interlaced_tff" and "container" not in picture
    head = client.head("/tams/flows", headers=h["admin"])
    assert head.status_code == 200 and not head.content and head.headers["x-paging-limit"] == "100"


def test_filters_and_pages(world):
    client, Session, storage, ids, h = world
    get = lambda q: client.get(f"/tams/{q}", headers=h["admin"])  # noqa: E731
    assert {f["id"] for f in get(f"flows?source_id={ids['video']}").json()} == {tams.flow_uuid(ids["video"], r) for r in ("original", "proxy")}
    assert len(get("flows?format=urn:x-nmos:format:audio").json()) == 2 + 1 + 1
    assert [s["label"] for s in get("sources?label=Logo").json()] == ["Logo"]
    assert len(get("sources?tag._theia_field_mots=b,z&collected_by_ids=").json()) == 3
    assert get("sources?tag_exists._theia_field_lieu=false").json() == []
    assert len(get("flows?frame_width=1024").json()) == 1
    assert get("flows?timerange=[100:0_").json() == []
    assert get("flows?inconnu=1").status_code == 400 and get("flows?limit=0").status_code == 400 and get("flows?page=zz").status_code == 400
    seen, url = [], "/tams/flows?limit=2"
    while url:
        r = client.get(url, headers=h["admin"])
        assert len(r.json()) <= 2
        seen += [f["id"] for f in r.json()]
        url = r.links.get("next", {}).get("url")
    everything = [f["id"] for f in get("flows").json()]
    assert seen == everything and len(set(seen)) == len(seen) == 9
    assert [s["label"] for s in get("sources?sort_by=label&collected_by_ids=").json()] == ["Interview", "Logo", "Plateau"]


def test_segments_urls_and_rights(world):
    client, Session, storage, ids, h = world
    flow = tams.flow_uuid(ids["video"], "original")
    path = f"/tams/flows/{flow}/segments"
    rows = client.get(path + "?include_object_timerange=true&verbose_storage=true", headers=h["admin"])
    assert len(rows.json()) == 1 and rows.headers["x-paging-timerange"] == "[0:0_12:480000000)"
    check("flow-segment.json", rows.json()[0])
    urls = {u["label"]: u["url"] for u in rows.json()[0]["get_urls"]}
    assert client.get(urls["theia"]).status_code == 401 and client.get(urls["theia"], headers=h["admin"]).content == b"0123456789"
    signed = client.get(urls["theia-presigned"], headers={"Range": "bytes=2-4"})
    assert (signed.status_code, signed.content) == (206, b"234")
    # jeton valable pour ce média seulement
    other = client.get(f"/tams/flows/{tams.flow_uuid(ids['son'], 'original')}/segments", headers=h["admin"]).json()[0]["object_id"]
    assert client.get(urls["theia-presigned"].replace(rows.json()[0]["object_id"], other)).status_code == 404
    assert [u["presigned"] for u in client.get(path + "?presigned=true", headers=h["admin"]).json()[0]["get_urls"]] == [True]
    assert client.get(path + "?accept_get_urls=", headers=h["admin"]).json()[0]["get_urls"] == []
    assert client.get(path + "?timerange=[20:0_", headers=h["admin"]).json() == []
    with Session() as s:
        s.execute(delete(UserCapability).where(UserCapability.capability == "assets.download"))
        s.commit()
    # lecteur : proxy oui, original sans adresse (droit « Télécharger l'original ») ; dossier interdit : rien
    assert client.get(path, headers=h["lecteur"]).json()[0]["get_urls"] == []
    assert client.get(urls["theia"], headers=h["lecteur"]).status_code == 403
    proxy = client.get(f"/tams/flows/{tams.flow_uuid(ids['video'], 'proxy')}/segments", headers=h["lecteur"]).json()[0]
    assert client.get(proxy["get_urls"][1]["url"]).content == b"proxy"
    assert client.get("/tams/flows", headers=h["autre"]).json() == [] and client.get(path, headers=h["autre"]).json() == []
    assert client.get(f"/tams/flows/{flow}", headers=h["autre"]).status_code == 404
    obj = client.get(f"/tams/objects/{proxy['object_id']}", headers=h["lecteur"])
    check("object.json", obj.json())
    assert client.get(f"/tams/objects/{proxy['object_id']}", headers=h["autre"]).status_code == 404
    # déconnexion : les adresses signées cessent de fonctionner
    client.post("/auth/logout", headers=h["admin"])
    assert client.get(urls["theia-presigned"]).status_code == 401


def test_live_recording_grows_and_ends(world):
    client, Session, storage, ids, h = world
    rid, aid = add_live(Session, storage, ids["folder"])
    flow = tams.flow_uuid(aid, "live")
    doc = client.get(f"/tams/flows/{flow}", headers=h["lecteur"]).json()
    check("flow-get.json", doc)
    assert doc["status"] == "ingesting" and doc["timerange"] == "[0:0_5:520000000)" and doc["essence_parameters"]["init_segments"] is True
    page = client.get(f"/tams/flows/{flow}/segments?limit=2", headers=h["lecteur"])
    for s in page.json():
        check("flow-segment.json", s)
    with Session() as s:                                                      # un segment de plus entre deux pages
        r = s.get(IngestRecording, rid)
        r.live_segments = [*r.live_segments, 2.0]
        s.commit()
        storage.objects[live.segment_key(rid, 3)] = (b"seg3", "video/mp4")
    rest = client.get(page.links["next"]["url"], headers=h["lecteur"]).json()
    assert [x["timerange"] for x in rest] == ["[4:0_5:520000000)", "[5:520000000_7:520000000)"]
    init = rest[0]["init_object"]
    assert client.get(init["get_urls"][0]["url"], headers=h["lecteur"]).headers["content-type"].startswith("video/mp4")
    assert client.get(rest[1]["get_urls"][0]["url"], headers=h["lecteur"]).content == b"seg3"
    check("object.json", client.get(f"/tams/objects/{init['object_id']}", headers=h["lecteur"]).json())
    assert client.get("/tams/sources", headers=h["lecteur"]).json()[0]["id"] == str(aid)          # direct en tête
    assert str(aid) not in client.get("/tams/sources", headers=h["autre"]).text


def test_live_segments_kept_then_removed(world):
    client, Session, storage, ids, h = world
    now = datetime.now(timezone.utc)
    rid, _ = add_live(Session, storage, ids["folder"], status="complete", asset_id=ids["video"])
    gone, _ = add_live(Session, storage, ids["folder"], status="complete")
    with Session() as s:
        tams.release_live(s, storage, s.get(IngestRecording, gone))                               # réglage à 0 : supprimés tout de suite
        assert s.get(IngestRecording, gone).live_status == "replaced"
        s.get(AppSetting, tams.SETTING_KEY).value = {"enabled": True, "live_days": 7}
        s.commit()
        r = s.get(IngestRecording, rid)
        r.ended_at = now - timedelta(days=3)
        tams.release_live(s, storage, r)
        s.commit()
        assert r.live_status == tams.KEPT and live.segment_key(rid, 0) in storage.objects
    assert client.get(f"/tams/flows/{tams.flow_uuid(ids['video'], 'live')}", headers=h["admin"]).json()["status"] == "closed_complete"
    assert tams.sweep_live(Session, storage, now) == 0
    assert tams.sweep_live(Session, storage, now + timedelta(days=5)) == 1
    assert not [k for k in storage.objects if k.startswith(f"live/{rid}")]
    assert client.get(f"/tams/flows/{tams.flow_uuid(ids['video'], 'live')}", headers=h["admin"]).status_code == 404


def test_retention_settings(world):
    client, Session, storage, ids, h = world
    assert client.get("/settings/retention", headers=h["admin"]).json() == {"jobs_days": 30, "workflow_days": 30}
    assert client.get("/settings/retention", headers=h["lecteur"]).status_code == 403
    assert client.get("/settings/retention/preview?jobs_days=1&workflow_days=1", headers=h["admin"]).json() == {"jobs": 0, "workflows": 0}
    assert client.put("/settings/retention", headers=h["admin"], json={"jobs_days": 15}).status_code == 422
    assert client.put("/settings/retention", headers=h["admin"], json={"jobs_days": 15, "workflow_days": 0}).status_code == 200
    assert client.get("/settings/retention", headers=h["admin"]).json() == {"jobs_days": 15, "workflow_days": 0}
