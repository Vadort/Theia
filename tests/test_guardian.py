"""Guetteur (mam.guardian) et intégrité des médias (mam.fixity)."""
import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.exc import OperationalError

from mam import alerts, fixity, guardian
from mam.models import AppSetting, Asset, AssetStatus, FileCheck, Folder, Storage, User
from mam.storage import ObjectNotFound, StorageError, StoredObject


# --- Guetteur -------------------------------------------------------------------------------------------------------

@pytest.fixture
def watch(ctx, tmp_path):
    _c, _s, Session, _q = ctx
    with Session() as s:
        s.add_all([User(username="chef", email="chef@x.org", password_hash="x", is_admin=True),
                   AppSetting(key="notify_channels", value={"items": [{"id": "c", "name": "C", "kind": "smtp", "secret": "fernet1:abc"}]}),
                   AppSetting(key="alerts", value={"enabled": True, "channel": "c"})])
        s.commit()
    env = {"problem": None, "sent": [], "db": True, "mail": True, "now": 1_800_000_000.0}

    def session():
        if not env["db"]:
            raise OperationalError("x", {}, Exception("base arrêtée"))
        return Session()

    def deliver(channel, to, subject, body):
        if not env["mail"]:
            raise alerts.NotSent("injoignable")
        env["sent"].append((to, subject, body))

    def start():
        return guardian.Guardian(session, str(tmp_path), "x", probe=lambda _u: env["problem"], deliver=deliver, clock=lambda: env["now"])

    def run(g, n):
        for _ in range(n):
            env["now"] += guardian.INTERVAL
            g.poll()
        out, env["sent"] = env["sent"], []
        return out
    return env, start, run, tmp_path, Session


def test_one_message_when_down_one_when_back(watch):
    env, start, run, tmp, _S = watch
    g = start()
    assert run(g, 5) == []
    env.update(problem="Theia ne répond plus", db=False)
    assert run(g, 9) == []                                          # mise à jour ou coupure courte : rien
    (msg,) = run(g, 1)
    assert msg[0] == ["chef@x.org"] and "ne répond plus" in msg[2]
    assert run(g, 500) == []                                        # aucun rappel
    g = start()                                                     # guetteur redémarré pendant la panne
    assert run(g, 50) == []
    env.update(problem=None, db=True)
    (back,) = run(g, 10)
    assert "de nouveau" in back[1] and run(g, 50) == []
    assert "fernet1:abc" in (tmp / "guardian.json").read_text() and (tmp / "guardian.json").stat().st_mode & 0o077 == 0


def test_unsent_message_is_retried_and_disabled_alerts_stay_silent(watch):
    env, start, run, _t, Session = watch
    g = start()
    run(g, 5)
    env.update(problem="panne", mail=False)
    assert run(g, 20) == []
    env["mail"] = True
    assert len(run(g, 3)) == 1
    env["problem"] = None
    run(g, 10)
    with Session() as s:
        s.get(AppSetting, "alerts").value = {"enabled": False, "channel": "c"}
        s.commit()
    run(g, 5)
    env["problem"] = "panne"
    assert run(g, 40) == []


def test_probe_reads_the_ready_page():
    import http.server
    import threading

    class Ready(http.server.BaseHTTPRequestHandler):
        reply = (200, {})

        def do_GET(self):
            code, body = self.reply
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass
    server = http.server.HTTPServer(("127.0.0.1", 0), Ready)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/ready"
    assert guardian.probe(url) is None
    Ready.reply = (503, {"checks": {"postgres": "ok", "redis": "error", "storage": "error"}})
    assert "Redis" in guardian.probe(url) and "MinIO" in guardian.probe(url) and "données" not in guardian.probe(url)
    server.shutdown()
    server.server_close()
    assert "ne répond plus" in guardian.probe(url)


# --- Intégrité ------------------------------------------------------------------------------------------------------

class Files:
    def __init__(self):
        self.data, self.down, self.broken, self.reads, self.mtime = {}, False, set(), 0, {}

    def ping(self):
        if self.down:
            raise StorageError("arrêté")

    def size(self, key):
        self.ping()
        if key not in self.data:
            raise ObjectNotFound(key)
        return len(self.data[key])

    def version(self, key):
        return f"{self.mtime.get(key, 0)}-{self.size(key)}", self.size(key)

    def open(self, key, byte_range=None):
        self.size(key)
        self.reads += 1
        data = self.data[key]

        def chunks():
            for i in range(0, len(data), 1000):
                if key in self.broken:
                    raise OSError("erreur d'entrée/sortie")
                yield data[i:i + 1000]
        return StoredObject(chunks(), len(data), None, lambda: None)


@pytest.fixture
def media(ctx):
    _c, _s, Session, _q = ctx
    files, env = Files(), {"now": datetime(2027, 1, 1, tzinfo=timezone.utc)}
    checker = fixity.Checker(Session, files, clock=lambda: env["now"], sleep=lambda _s: None)

    def add(key, data=b"x" * 5000, **kw):
        files.data[key] = data
        with Session() as s:
            a = Asset(title=f"titre {key[-6:]}", filename="f.mp4", mime_type="video/mp4", size_bytes=len(data), storage_key=key, status=AssetStatus.INDEXED, **kw)
            s.add(a)
            s.commit()
            return a.id

    def run(**later):
        env["now"] += timedelta(**later)
        n = 0
        while checker.poll():
            n += 1
            assert n < 50, "boucle sans fin"
        return n

    def state(key):
        with Session() as s:
            row = s.get(FileCheck, key)
            return row and row.state
    return Session, files, add, run, state


def test_damaged_and_missing_files_are_found(media):
    Session, files, add, run, state = media
    for k in ("a", "b", "c"):
        add(k, k.encode() * 5000)
    assert run() == 3 and run() == 0 and run(days=30) == 0
    with Session() as s:
        assert s.get(FileCheck, "a").sha256 == hashlib.sha256(b"a" * 5000).hexdigest()
    files.data["a"] = b"a" * 4999 + b"Z"                             # même taille, un octet changé
    del files.data["b"]
    assert run(days=61) == 3
    assert (state("a"), state("b"), state("c")) == ("changed", "ok", "ok")      # introuvable : confirmé une heure plus tard
    assert run(hours=1, minutes=1) == 1 and state("b") == "missing"
    with Session() as s:
        found = fixity.alerts(s)
        assert len(found) == 2 and {f["labels"]["severity"] for f in found} == {"critical"} and fixity.summary(s)["problems"] == 2
    files.data["a"] = b"a" * 5000                                    # bon fichier remis en place
    assert run(days=1, minutes=1) == 2 and state("a") == "ok" and state("b") == "missing"


def test_truncated_on_first_read(media):
    _S, files, add, run, state = media
    add("a")
    files.data["a"] = b"x" * 100
    run()
    assert state("a") == "changed"


def test_storage_down_is_never_a_damaged_file(media):
    Session, files, add, run, state = media
    add("a")
    run()
    files.down = True
    env_runs = fixity.Checker(Session, files, clock=lambda: datetime(2028, 1, 1, tzinfo=timezone.utc), sleep=lambda _s: None)
    for _ in range(10):
        env_runs.poll()
    assert state("a") == "ok"


def test_unreadable_after_three_tries_an_hour_apart(media):
    _S, files, add, run, state = media
    add("a")
    run()
    files.broken.add("a")
    assert run(days=91) == 1 and state("a") == "ok" and run() == 0
    assert run(hours=1, minutes=1) == 1 and state("a") == "ok"
    assert run(hours=1, minutes=1) == 1 and state("a") == "unreadable"
    files.broken.clear()
    assert run(days=1, minutes=1) == 1 and state("a") == "ok"


def test_network_file_replaced_by_its_owner_is_not_damage(media):
    Session, files, add, run, state = media
    sid = uuid.uuid4()
    with Session() as s:
        folder = Folder(name="f", path="/f/")
        s.add(folder)
        s.flush()
        s.add(Storage(id=sid, name="NAS", protocol="nfs", host="s", share="/x", options={}, folder_id=folder.id))
        s.commit()
    key = f"storages/{sid}/v.mxf"
    add(key, storage_id=sid, location_path="v.mxf")
    run()
    files.data[key], files.mtime[key] = b"y" * 7000, 5
    assert run(days=91) == 1 and state(key) == "ok"
    files.data[key] = b"y" * 6999 + b"Z"                             # contenu changé sans changement de date : défaut du disque
    assert run(days=91) == 1 and state(key) == "changed"
    del files.data[key]
    run(days=2)
    assert state(key) == "changed"                                    # disparu : signalé par le scan du stockage


def test_deleted_media_is_forgotten_and_disabled_reads_nothing(media):
    Session, files, add, run, state = media
    aid = add("a")
    run()
    with Session() as s:
        s.delete(s.get(Asset, aid))
        s.commit()
    checker = fixity.Checker(Session, files, sleep=lambda _s: None)
    assert checker.poll() is False and state("a") is None
    add("b")
    with Session() as s:
        s.add(AppSetting(key="fixity", value={"enabled": False}))
        s.commit()
    reads = files.reads
    assert run() == 0 and files.reads == reads


def test_reading_speed_is_limited(media):
    Session, files, add, _run, _state = media
    add("a", b"x" * 3_000_000)
    slept = []
    checker = fixity.Checker(Session, files, sleep=slept.append)
    checker._hash("a", 1)
    assert sum(slept) > 1                                             # 3 Mo à 1 Mo/s : des pauses, sans attendre vraiment ici


def test_damaged_media_reaches_the_admins_without_monitoring(media):
    import fakeredis
    Session, files, add, run, _state = media
    add("a")
    run()
    del files.data["a"]
    run(days=91)
    run(hours=1, minutes=1)                                          # introuvable : confirmé une heure plus tard
    with Session() as s:
        s.add_all([User(username="chef", email="chef@x.org", password_hash="x", is_admin=True), AppSetting(key="alerts", value={"enabled": True, "channel": "c"})])
        s.commit()
    sent, now = [], [1_800_000_000.0]
    worker = alerts.Alerts(Session, fakeredis.FakeRedis(decode_responses=True), source=lambda: None, clock=lambda: now[0], sender=lambda _d, _c, to, subject, body: sent.append(subject))
    for _ in range(30):
        now[0] += 3600
        worker.poll()
    assert len(sent) == 1 and "fichier disparu" in sent[0]


def test_routes(media, ctx, auth_headers):
    client = ctx[0]
    Session, files, add, run, state = media
    add("a")
    run()
    files.data["a"] = b"autre contenu"
    run(days=91)
    assert client.get("/settings/fixity", headers=auth_headers).status_code == 403
    with Session() as s:
        for u in s.query(User):
            u.is_admin = True
        s.commit()
    out = client.get("/settings/fixity", headers=auth_headers).json()
    assert (out["enabled"], out["days"], out["total"], out["problems"]) == (True, 90, 1, 1) and out["damaged"][0]["state"] == "changed" and out["damaged"][0]["title"] == "titre a"
    assert client.post("/settings/fixity/files", headers=auth_headers, json={"key": "z", "action": "recheck"}).status_code == 404
    client.post("/settings/fixity/files", headers=auth_headers, json={"key": "a", "action": "recheck"})
    assert run() == 1 and state("a") == "changed"
    assert client.post("/settings/fixity/files", headers=auth_headers, json={"key": "a", "action": "accept"}).status_code == 200
    assert run() == 1 and state("a") == "ok" and run() == 0
    assert client.post("/settings/fixity/files", headers=auth_headers, json={"key": "a", "action": "accept"}).status_code == 409
    assert client.put("/settings/fixity", headers=auth_headers, json={"enabled": True, "days": 0}).status_code == 422
    assert client.put("/settings/fixity", headers=auth_headers, json={"enabled": False, "days": 30, "mbps": 5}).json()["days"] == 30


def test_media_deleted_while_being_read_is_never_reported(media):
    Session, files, add, run, state = media
    add("a")
    gone = add("b")
    normal = files.open

    def opened(key, byte_range=None):
        if key == "b":                                               # supprimé dans Theia pendant le contrôle
            with Session() as s:
                s.delete(s.get(Asset, gone))
                s.commit()
            files.data.pop("b", None)
        return normal(key, byte_range)
    files.open = opened
    run()
    assert state("a") == "ok" and state("b") is None
    with Session() as s:
        assert fixity.alerts(s) == []


@pytest.mark.parametrize("how", ["supprimé dans Theia", "absent d'après l'indexation"])
def test_removed_media_leaves_the_problem_list_at_once(media, how):
    """Fichier en défaut puis média supprimé (interface, workflow) ou vu absent par l'indexation : plus rien n'est signalé."""
    Session, files, add, run, state = media
    aid = add("a")
    run()
    files.data["a"] = b"y" * 5000
    run(days=91)
    with Session() as s:
        assert len(fixity.alerts(s)) == 1
        if how == "supprimé dans Theia":
            s.delete(s.get(Asset, aid))
        else:
            s.get(Asset, aid).missing_since = datetime.now(timezone.utc)
        s.commit()
        assert fixity.alerts(s) == [] and fixity.problems(s) == []
        assert fixity.summary(s) == {"total": 0, "ok": 0, "problems": 0, "oldest": None}


def test_file_purged_before_its_record_is_not_a_problem(media):
    """Brique « Supprimer » : les fichiers partent d'abord, la fiche ensuite ; une lecture entre les deux ne signale rien."""
    Session, files, add, run, state = media
    aid = add("a")
    run()
    del files.data["a"]
    assert run(days=91) == 1 and state("a") == "ok"
    with Session() as s:
        assert fixity.alerts(s) == []
        s.delete(s.get(Asset, aid))
        s.commit()
    assert run(hours=2) == 0
