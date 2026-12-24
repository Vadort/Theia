"""Briques « Envoyer vers TAMS » et « Importer depuis TAMS » face à un serveur TAMS d'essai (HTTP réel) : documents conformes aux schémas
officiels, reprise sans doublon, aller-retour avec un vrai FFmpeg (aucun réencodage), adresses internes refusées."""
import json
import shutil
import subprocess
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select

from mam import tams
from mam.models import Asset
from mam.workflows import media, transfer
from mam.workflows import tams as exchange
from tests.test_tams_api import check
from tests.test_workflow_advanced import secret_key  # noqa: F401
from tests.test_workflow_media import media_world, one_run, steps_of, work  # noqa: F401
from tests.test_workflows import add_asset, grant, graph_body, index, link, node, world  # noqa: F401

pytestmark = pytest.mark.usefixtures("secret_key")
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg absent")


class Store:
    """Serveur TAMS minimal : Flows, objets, segments ; chaque document reçu est vérifié avec le schéma officiel."""

    def __init__(self):
        self.flows, self.segments, self.objects, self.calls, self.fail, self.errors = {}, {}, {}, [], [], []
        store = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def answer(self, status, doc=None, raw=None, headers=()):
                body = raw if raw is not None else (json.dumps(doc).encode() if doc is not None else b"")
                self.send_response(status)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def handle_any(self):
                url = urlsplit(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                store.calls.append((self.command, url.path))
                if store.fail and store.fail[0](self.command, url.path):
                    store.fail.pop(0)
                    return self.answer(503)
                if url.path.startswith("/files/"):
                    if self.command == "PUT":
                        store.objects[url.path[7:]] = body
                        return self.answer(200)
                    return self.answer(200, raw=store.objects[url.path[7:]])
                if self.headers.get("Authorization") != "Bearer jeton":
                    return self.answer(401)
                try:
                    return self.api(url, body)
                except AssertionError as exc:
                    store.errors.append(str(exc))
                    return self.answer(400, {"error": str(exc)[:300]})

            do_GET = do_PUT = do_POST = handle_any

            def api(self, url, body):
                doc, parts, q = json.loads(body) if body else None, url.path.strip("/").split("/"), parse_qs(url.query)
                if parts == ["service"]:
                    return self.answer(200, {"name": "Essai", "type": "urn:x:essai", "api_version": "8.2"})
                if parts[0] == "sources":
                    found = [f for f in store.flows.values() if f["source_id"] == parts[1]]
                    return self.answer(200, {"id": parts[1], "format": found[0]["format"], "label": "Titre de la source"}) if found else self.answer(404)
                if parts == ["flows"]:
                    return self.answer(200, [f for f in store.flows.values() if f["source_id"] == q["source_id"][0]])
                fid = parts[1]
                if len(parts) == 2 and self.command == "PUT":
                    check("flow-put.json", doc)
                    for c in doc.get("flow_collection") or []:
                        assert c["id"] in store.flows, "piste inconnue"
                    store.flows[fid] = doc
                    return self.answer(201, doc)
                if len(parts) == 2:
                    return self.answer(200, store.flows[fid]) if fid in store.flows else self.answer(404)
                if parts[2] == "storage":
                    check("flow-storage-post.json", doc)
                    ids = [uuid.uuid4().hex for _ in range(doc["limit"])]
                    out = {"media_objects": [{"object_id": i, "put_url": {"url": f"{store.base}/files/{i}", "content-type": store.flows[fid]["container"]}} for i in ids]}
                    check("flow-storage.json", out)
                    return self.answer(201, out)
                rows = store.segments.setdefault(fid, [])
                if self.command == "POST":
                    for s in doc if isinstance(doc, list) else [doc]:
                        check("flow-segment-post.json", s)
                        assert s["object_id"] in store.objects, "objet non envoyé"
                        rows.append(s)
                    return self.answer(201)
                start, size = int((q.get("page") or ["0"])[0]), 3                    # petites pages : pagination toujours suivie
                page = [{**s, "get_urls": [{"url": f"{store.base}/files/{s['object_id']}", "presigned": True}]} for s in rows[start:start + size]]
                return self.answer(200, page, headers=[("X-Paging-NextKey", str(start + size))] if len(rows) > start + size else [])

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def store():
    s = Store()
    yield s
    s.server.shutdown()
    assert not s.errors, s.errors


@pytest.fixture
def tams_world(media_world, store):  # noqa: F811
    client, Session, h, ids, *_ = media_world
    with Session() as s:
        grant(s, ids["alice"], "settings.manage")
        s.commit()
    r = client.put("/settings/delivery-targets", headers=h["alice"], json={"items": [
        {"id": "srv", "name": "Serveur TAMS", "kind": "tams", "endpoint_url": store.base, "secret": "jeton"},
        {"id": "ftp", "name": "Client", "kind": "ftp", "host": "ftp.client.test"}]})
    assert r.status_code == 200, r.text
    return (*media_world, store)


def save(client, h, ids, brick, **params):
    return client.post("/workflows", headers=h["alice"], json=graph_body(ids, [node("d", brick, **params)], [link("t", "d")], name=brick))


def test_target_check_and_scope(tams_world):
    client, Session, h, ids, *_ = tams_world
    r = client.post("/settings/delivery-targets/srv/test", headers=h["alice"]).json()
    assert r["ok"] is True and "API 8.2" in r["message"], r
    # une destination TAMS n'est pas un dépôt de fichiers, et inversement
    assert "target_id" in save(client, h, ids, "delivery.send", target_id="srv").text
    assert "target_id" in save(client, h, ids, "tams.send", target_id="ftp").text
    assert "ref" in save(client, h, ids, "tams.import", target_id="srv", ref="pas-un-uuid", folder_id=str(ids["rushes"])).text
    bad = client.put("/settings/delivery-targets", headers=h["alice"], json={"items": [{"id": "x", "name": "X", "kind": "tams"}]})
    assert bad.status_code == 422 and "endpoint_url" in bad.text


def _video(path, seconds=6):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=25:duration={seconds}", "-f", "lavfi", "-i", f"sine=duration={seconds}",
                    "-c:v", "mpeg2video", "-g", "25", "-bf", "0", "-c:a", "mp2", "-ar", "48000", str(path)], check=True)


def _frames(path):
    out = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v", "-f", "framemd5", "-"], check=True, capture_output=True, text=True).stdout
    return [line.rsplit(",", 1)[1].strip() for line in out.splitlines() if not line.startswith("#")]


def _real_runner(Session, storage, tmp_path):
    return media.MediaRunner(Session, storage, str(tmp_path), require_mount=False)


@needs_ffmpeg
def test_round_trip_keeps_every_frame(tams_world):
    client, Session, h, ids, storage, base, runner, queued, tmp_path, store = tams_world
    src = tmp_path / "source.ts"
    _video(src)
    assert save(client, h, ids, "tams.send", target_id="srv", seconds=2).status_code == 201
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        asset = s.get(Asset, a)
        asset.filename = "source.ts"
        base.objects[asset.storage_key] = (src.read_bytes(), "video/mp2t")
        s.commit()
    index(Session, a)
    # une coupure pendant l'envoi : le nouvel essai ne renvoie pas ce qui est déjà déclaré et ne crée pas un second Flow
    store.fail.append(lambda m, p: m == "POST" and p.endswith("/segments"))
    real = _real_runner(Session, storage, tmp_path)
    work(Session, real)
    from mam.models import WorkflowMediaJob
    with Session() as s:
        for j in s.scalars(select(WorkflowMediaJob).where(WorkflowMediaJob.status == "pending")):
            j.retry_at = None
        s.commit()
    work(Session, real)
    step = steps_of(Session, one_run(Session).id)["d"]
    assert step.status == "succeeded", (step.status, step.error, step.output)
    flow = step.output["flow_id"]
    assert step.output["segments"] >= 3 and len(store.segments[flow]) == step.output["segments"] and len(store.segments) == 1
    assert store.flows[flow]["container"] == "video/mp2t" and len(store.flows) == 3 and store.flows[flow]["source_id"] == str(a)
    ranges = [tams.parse_range(x["timerange"]) for x in store.segments[flow]]
    assert ranges[0][0] == 0 and all(x[2] == y[0] for x, y in zip(ranges, ranges[1:]))        # sans trou ni recouvrement

    # retour : par la Source, assemblé sans perte
    with Session() as s:
        from mam.models import Workflow
        for w in s.scalars(select(Workflow)):
            w.enabled = False
        s.commit()
    r = save(client, h, ids, "tams.import", target_id="srv", ref=f"https://autre.example/sources/{a}", folder_id=str(ids["rushes"]))
    assert r.status_code == 201, r.text
    b = add_asset(Session, ids["rushes"])
    index(Session, b)
    work(Session, real)
    with Session() as s:
        new = s.scalars(select(Asset).where(Asset.title == "Titre de la source")).one()
        data = base.objects[new.storage_key][0]
        assert new.size_bytes == len(data) and new.folder_id == ids["rushes"]
    assert any(q[2] == str(new.id) for q in queued)
    (tmp_path / "back.bin").write_bytes(data)
    assert _frames(tmp_path / "back.bin") == _frames(src)


@needs_ffmpeg
def test_import_init_segments_and_partial_objects(tams_world):
    """Segments fMP4 (init à part) d'un direct, puis montage par référence : une partie d'un fichier seulement."""
    client, Session, h, ids, storage, base, runner, queued, tmp_path, store = tams_world
    whole = tmp_path / "w.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=duration=6", "-c:a", "aac", "-f", "hls", "-hls_time", "2", "-hls_segment_type", "fmp4",
                    "-hls_fmp4_init_filename", "init.mp4", "-hls_playlist_type", "vod", "-hls_segment_filename", str(tmp_path / "s%d.m4s"), str(tmp_path / "o.m3u8")], check=True)
    parts = sorted(tmp_path.glob("s*.m4s"))
    store.objects["init"] = (tmp_path / "init.mp4").read_bytes()
    flow = str(uuid.uuid4())
    store.flows[flow] = {"id": flow, "source_id": str(uuid.uuid4()), "format": tams.AUDIO, "container": "video/iso.segment", "label": "Direct"}
    for i, p in enumerate(parts):
        store.objects[p.name] = p.read_bytes()
        store.segments.setdefault(flow, []).append({"object_id": p.name, "timerange": f"[{2 * i}:0_{2 * i + 2}:0)", "init_object": {
            "object_id": "init", "get_urls": [{"url": f"{store.base}/files/init", "presigned": True}]}})
    real = _real_runner(Session, storage, tmp_path)
    r = exchange.run_import(_job(real), uuid.uuid4(), {"target_id": "srv", "ref": flow, "dest_key": "originals/x"})
    whole.write_bytes(base.objects["originals/x"][0])
    assert r["segments"] == len(parts) and abs(float(real._probe(str(whole))["format"]["duration"]) - 6) < .15

    _video(tmp_path / "long.ts")
    store.objects["long"] = (tmp_path / "long.ts").read_bytes()
    cut = str(uuid.uuid4())
    store.flows[cut] = {"id": cut, "source_id": str(uuid.uuid4()), "format": tams.MULTI, "container": "video/mp2t", "label": "Montage"}
    start = tams.nanos(float(real._probe(str(tmp_path / "long.ts"))["format"]["start_time"]))
    store.segments[cut] = [{"object_id": "long", "timerange": "[0:0_2:0)", "object_timerange": tams.timerange(start, start + 6 * tams.NS),
                            "ts_offset": tams.ts(-start - 2 * tams.NS)}]
    exchange.run_import(_job(real), uuid.uuid4(), {"target_id": "srv", "ref": cut, "dest_key": "originals/y"})
    whole.write_bytes(base.objects["originals/y"][0])
    assert abs(float(real._probe(str(whole))["format"]["duration"]) - 2) < .2


def _job(runner):
    """Exécution directe, sans ligne de travail en base."""
    runner._step = lambda *a, **k: None
    runner._beat = lambda *a, **k: lambda *b: None
    return runner


def test_unsuitable_format_goes_whole(tams_world):
    """Codec sans MPEG-TS (ici PCM) : fichier entier, un segment, jamais de réencodage."""
    client, Session, h, ids, storage, base, runner, queued, tmp_path, store = tams_world
    assert save(client, h, ids, "tams.send", target_id="srv").status_code == 201
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        base.objects[s.get(Asset, a).storage_key] = (b"ORIGINAL", "video/mp4")
    index(Session, a)
    work(Session, runner([{"codec_type": "video", "codec_name": "prores", "width": 1920, "height": 1080, "r_frame_rate": "25/1"},
                          {"codec_type": "audio", "codec_name": "pcm_s24le", "sample_rate": "48000", "channels": 2}]))
    step = steps_of(Session, one_run(Session).id)["d"]
    assert step.status == "succeeded", step.error
    rows = store.segments[step.output["flow_id"]]
    assert [store.objects[x["object_id"]] for x in rows] == [b"ORIGINAL"] and rows[0]["timerange"] == "[0:0_12:0)"


def test_internal_addresses_and_foreign_hosts(secret_key, monkeypatch):  # noqa: F811
    from mam.secretbox import encrypt
    client = exchange.TamsClient({"name": "T", "endpoint_url": "https://tams.example/v8", "secret": encrypt("jeton")})
    assert client._file_headers("https://tams.example/f/1", False) == {"Authorization": "Bearer jeton"}
    for url in ("http://minio:9000/mam/x", "http://127.0.0.1/x", "http://169.254.169.254/latest", "http://[::1]/", "file:///etc/passwd", "http://tasks.api.x/"):
        with pytest.raises(transfer.TransferError):
            client._file_headers(url, True)
    monkeypatch.setattr(exchange.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("203.0.113.5", 443))])
    assert client._file_headers("https://seau.example/x", False) == {}                        # jamais le jeton à un autre hôte
    monkeypatch.setattr(exchange.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("127.0.0.1", 443))])
    with pytest.raises(transfer.TransferError):
        client._file_headers("https://piege.example/x", True)
