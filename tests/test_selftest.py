"""Test d'installation (mam.selftest) : parcours complet, échec clair, nettoyage dans tous les cas, aucun workflow."""
import uuid
from types import SimpleNamespace

import pytest

from mam import selftest
from mam.models import Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, Folder, User
from mam.projects import SELFTEST_FILE


class Http:
    """L'API de test vue comme le client du module ; joue aussi l'indexer et le transcoder après le dépôt."""

    def __init__(self, ctx, proxy=DerivativeStatus.READY):
        self.client, self.storage, self.sessions, _ = ctx
        self.headers, self.proxy, self.calls = {}, proxy, []

    def request(self, method, url, **kw):
        path = url.removeprefix("http://api")
        self.calls.append((method, path))
        if path == "/assets" and method == "GET" and "q" in (kw.get("params") or {}):
            with self.sessions() as s:
                items = [{"id": str(a.id)} for a in s.query(Asset).filter_by(title=kw["params"]["q"])]
            return SimpleNamespace(status_code=200, content=b"", json=lambda: {"items": items, "degraded": False, "backend": "elasticsearch"})
        r = self.client.request(method, path, headers={**self.headers, **kw.pop("headers", {})}, **kw)
        if (method, path) == ("POST", "/assets"):
            self.process(uuid.UUID(r.json()["id"]))
        return r

    def process(self, asset_id):
        with self.sessions() as s:
            a = s.get(Asset, asset_id)
            a.status, a.duration_seconds = AssetStatus.INDEXED, 2.0
            for kind, status, mime in ((DerivativeKind.THUMBNAIL, DerivativeStatus.READY, "image/jpeg"), (DerivativeKind.PROXY, self.proxy, "video/mp4")):
                d = s.query(Derivative).filter_by(asset_id=a.id, kind=kind).one_or_none() or Derivative(asset_id=a.id, kind=kind, format=mime.split("/")[1])
                data = b"\0\0\0\x20ftypisom" + b"x" * 200
                d.status, d.storage_key, d.size_bytes, d.mime_type = status, f"derives/{kind.value}", len(data), mime
                d.error = "encodage impossible" if status is DerivativeStatus.FAILED else None
                self.storage.objects[d.storage_key] = (data, mime)
                s.add(d)
            s.commit()


@pytest.fixture(autouse=True)
def schema(monkeypatch):
    monkeypatch.setattr(selftest, "schema_revisions", lambda db: ("0059", "0059"))


def run(http, sessions):
    lines = []
    return selftest.run(sessions, "http://api", timeout=1, http=http, out=lines.append), "\n".join(lines)


def left(sessions):
    with sessions() as s:
        return s.query(User).filter_by(username=selftest.USERNAME).count(), s.query(Asset).count(), s.query(Folder).filter_by(name=selftest.FOLDER).count()


def test_full_path_leaves_nothing(ctx):
    http = Http(ctx)
    ok, out = run(http, ctx[2])
    assert ok, out
    assert out.count("OK  ") == len(selftest.STEPS) and "KO" not in out
    assert left(ctx[2]) == (0, 0, 0)


def test_failed_proxy_is_reported_and_cleaned(ctx):
    ok, out = run(Http(ctx, proxy=DerivativeStatus.FAILED), ctx[2])
    assert not ok and "KO  Proxy : proxy en échec : encodage impossible" in out
    assert left(ctx[2]) == (0, 0, 0)


def test_schema_behind_stops_before_creating_anything(ctx, monkeypatch):
    monkeypatch.setattr(selftest, "schema_revisions", lambda db: ("0058", "0059"))
    http = Http(ctx)
    ok, out = run(http, ctx[2])
    assert not ok and "le code attend 0059" in out
    assert [c for c in http.calls if c[0] == "POST"] == []


def test_leftovers_of_an_interrupted_run_are_removed_but_not_foreign_files(ctx):
    http = Http(ctx)
    test = selftest._Run(ctx[2], "http://api", 1, http)
    test.login()
    test.upload()                                       # interrompu ici : rien n'est nettoyé
    assert left(ctx[2]) == (1, 1, 1)
    ok, out = run(Http(ctx), ctx[2])
    assert ok, out
    assert left(ctx[2]) == (0, 0, 0)
    test = selftest._Run(ctx[2], "http://api", 1, Http(ctx))
    test.login()
    test.upload()
    with ctx[2]() as s:                                 # un vrai média rangé dans ce dossier n'est jamais supprimé
        s.query(Asset).one().filename = "reportage.mxf"
        s.commit()
    ok, _ = run(Http(ctx), ctx[2])
    assert not ok and left(ctx[2]) == (0, 1, 1)


def test_sample_never_starts_a_workflow():
    from mam.workflows.bricks import trigger_matches
    folder = uuid.uuid4()
    trigger = {"brick": "asset.ready", "params": {"folder_id": str(folder)}}
    asset = SimpleNamespace(filename=SELFTEST_FILE, folder_id=folder)
    assert not trigger_matches(None, trigger, asset)
    asset.filename = "reportage.mxf"
    assert trigger_matches(None, trigger, asset)


def test_sample_is_complete_yuv4mpeg():
    data = selftest.sample_video()
    head, rest = data.split(b"\n", 1)
    assert head.startswith(b"YUV4MPEG2 W320 H180 F25:1")
    assert len(rest) == selftest.FRAMES * (6 + 320 * 180 * 3 // 2)


def test_http_client_sends_multipart_and_reads_errors():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    seen = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            seen["type"], seen["body"] = self.headers["Content-Type"], self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(413)
            self.end_headers()
            self.wfile.write(b"trop gros")

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.handle_request, daemon=True).start()
    r = selftest.Http().request("POST", f"http://127.0.0.1:{server.server_port}/x", data={"title": "é"},
                                files={"file": ("a.y4m", b"abc", "video/x-yuv4mpeg")})
    server.server_close()
    assert (r.status_code, r.content) == (413, b"trop gros")
    assert seen["type"].startswith("multipart/form-data; boundary=") and b'filename="a.y4m"' in seen["body"] and "é".encode() in seen["body"]
