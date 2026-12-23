"""Alertes envoyées (mam.alerts) : groupées, jamais répétées ; échec d'un workflow ou d'un proxy → l'utilisateur concerné."""
import json
import uuid
from datetime import datetime, timedelta, timezone

import fakeredis
import pytest
from sqlalchemy import select

from mam import alerts
from mam.models import AppSetting, Asset, AuditEvent, Derivative, DerivativeKind, DerivativeStatus, User, Workflow, WorkflowRun


def alert(name, severity="critical"):
    return {"fingerprint": name, "labels": {"alertname": name, "severity": severity}, "annotations": {"summary": f"résumé {name}"}}


@pytest.fixture
def box(ctx):
    _client, _storage, Session, _queue = ctx
    state = {"now": 1_800_000_000.0, "firing": [], "sent": [], "down": False}

    def sender(db, cfg, to, subject, body):
        if state["down"]:
            raise alerts.NotSent("canal injoignable")
        state["sent"].append((tuple(to), subject, body))
    with Session() as s:
        admin = User(username="chef", email="chef@x.org", password_hash="x", is_admin=True)
        bob = User(username="bob", email="bob@x.org", password_hash="x")
        muet = User(username="muet", password_hash="x")
        s.add_all([admin, bob, muet, User(username="parti", email="parti@x.org", password_hash="x", is_admin=True, is_active=False),
                   AppSetting(key="notify_channels", value={"items": [{"id": "c", "name": "C", "kind": "smtp"}]}),
                   AppSetting(key="alerts", value={"enabled": True, "channel": "c", "failures": True})])
        s.commit()
        state["ids"] = {"bob": bob.id, "muet": muet.id}
    r = fakeredis.FakeRedis(decode_responses=True)
    worker = alerts.Alerts(Session, r, source=lambda: state["firing"], clock=lambda: state["now"], sender=sender)

    def tick(minutes=1):
        state["now"] += minutes * 60
        worker.poll()
        out, state["sent"] = state["sent"], []
        return out
    worker.poll()
    return Session, r, state, tick


def test_supervision_is_grouped_and_never_repeated(box):
    _S, _r, state, tick = box
    state["firing"] = [alert("A"), alert("B"), alert("petit", "warning")]
    (one,) = tick()
    assert one[0] == ("chef@x.org",) and "2 alertes" in one[1] and "résumé A" in one[2] and "petit" not in one[2]
    assert [tick(30) for _ in range(20)] == [[]] * 20                       # dix heures : aucun rappel
    state["firing"] = [alert("A")]
    assert tick() == [] and tick(10) == []                                  # une encore active : pas de « tout est rentré »
    state["firing"] = []
    assert tick() == [] and "rentré dans l'ordre" in tick(6)[0][1] and tick(30) == []


def test_flapping_alert_and_silent_monitoring(box):
    _S, _r, state, tick = box
    for _ in range(10):
        state["firing"] = [alert("A")]
        tick(2)
        state["firing"] = []
        tick(2)
    state["firing"] = [alert("A")]
    assert tick() == []
    state["firing"] = None                                                  # Alertmanager injoignable : aucune conclusion
    assert tick(20) == []


def _fail(Session, state, title, user, *, started_by=None, proxy=False):
    at = datetime.fromtimestamp(state["now"] + 60, timezone.utc)
    with Session() as s:
        a = Asset(title=title, filename="f.mp4", mime_type="video/mp4", size_bytes=1, storage_key=uuid.uuid4().hex)
        s.add(a)
        s.flush()
        if user:
            s.add(AuditEvent(action="asset_uploaded", outcome="success", actor_user_id=user, target_type="asset", target_id=str(a.id)))
        if proxy:
            s.add(Derivative(asset_id=a.id, kind=DerivativeKind.PROXY, status=DerivativeStatus.FAILED, format="mp4", storage_key=uuid.uuid4().hex, error="illisible", updated_at=at))
        else:
            w = Workflow(name=f"Livraison {title}", graph={}, trigger={})
            s.add(w)
            s.flush()
            s.add(WorkflowRun(workflow_id=w.id, workflow_version=1, asset_id=a.id, trigger_key=uuid.uuid4().hex, graph={}, triggered_by="manual",
                              started_by=started_by, status="failed", error="disque\nplein", finished_at=at))
        s.commit()


def test_failures_go_to_the_user_once(box):
    Session, _r, state, tick = box
    ids = state["ids"]
    _fail(Session, state, "Sujet 1", ids["bob"])                            # déclenché par son dépôt
    _fail(Session, state, "Sujet 2", ids["muet"], started_by=ids["bob"])    # lancé par bob
    _fail(Session, state, "Sujet 3", ids["bob"], proxy=True)
    _fail(Session, state, "Sujet 4", ids["muet"], proxy=True)               # sans adresse : administrateurs
    _fail(Session, state, "Sujet 5", None)                                  # automatique
    assert tick(5) == []
    sent = {to: (subject, body) for to, subject, body in tick(15)}
    assert set(sent) == {("bob@x.org",), ("chef@x.org",)}
    subject, body = sent[("bob@x.org",)]
    assert "3 traitements" in subject and all(f"Sujet {n}" in body for n in (1, 2, 3)) and "disque plein" in body and "Sujet 4" not in body
    assert "Sujet 5" in sent[("chef@x.org",)][1] and "demandé par muet" in sent[("chef@x.org",)][1]
    assert tick(16) == [] and tick(16) == []


def test_channel_down_retries_without_loss_or_duplicate(box):
    Session, r, state, tick = box
    _fail(Session, state, "Sujet", state["ids"]["bob"])
    state["down"] = True
    for _ in range(3):
        with pytest.raises(alerts.NotSent):
            tick(20)
    state["down"] = False
    assert len(tick(1)) == 1 and tick(20) == []
    assert not r.exists(alerts.LOCK)


def test_disabled_forgets_the_past(box):
    Session, r, state, tick = box
    with Session() as s:
        s.get(AppSetting, "alerts").value = {"enabled": False, "channel": "c"}
        s.commit()
    _fail(Session, state, "Sujet", state["ids"]["bob"])
    state["firing"] = [alert("A")]
    assert tick(30) == [] and not r.exists(alerts.KEY)
    with Session() as s:
        s.get(AppSetting, "alerts").value = {"enabled": True, "channel": "c", "failures": True}
        s.commit()
    assert [x[1] for x in tick()] == ["Theia : résumé A"] and tick(20) == []
    assert json.loads(r.get(alerts.KEY))["open"] == ["A"]


def test_settings_routes(ctx, auth_headers, monkeypatch):
    client, _storage, Session, _queue = ctx
    assert client.get("/settings/alerts", headers=auth_headers).status_code == 403
    with Session() as s:
        for u in s.query(User):
            u.is_admin = True
        s.add(AppSetting(key="notify_channels", value={"items": [{"id": "c", "name": "C", "kind": "smtp"}]}))
        s.commit()
    assert client.get("/settings/alerts", headers=auth_headers).json()["enabled"] is False
    assert client.put("/settings/alerts", headers=auth_headers, json={"enabled": True, "channel": "absent"}).status_code == 422
    assert client.put("/settings/alerts", headers=auth_headers, json={"enabled": True, "channel": "c", "to": "pas une adresse"}).status_code == 422
    ok = client.put("/settings/alerts", headers=auth_headers, json={"enabled": True, "channel": "c", "to": "a@x.org; b@x.org"})
    assert ok.status_code == 200 and ok.json()["to"] == "a@x.org, b@x.org" and ok.json()["level"] == "critical"
    seen = []
    monkeypatch.setattr(alerts, "send", lambda db, cfg, to, subject, body: seen.append(to))
    assert client.post("/settings/alerts/test", headers=auth_headers, json={"channel": "c", "to": "z@x.org"}).status_code == 204 and seen == [["z@x.org"]]

    def down(*_):
        raise alerts.NotSent("canal injoignable")
    monkeypatch.setattr(alerts, "send", down)
    assert client.post("/settings/alerts/test", headers=auth_headers, json={"channel": "c", "to": "z@x.org"}).status_code == 502


def test_send_uses_the_saved_channel(ctx):
    """Vrai envoi SMTP vers un petit serveur local ; canal arrêté : erreur lisible, jamais d'exception brute."""
    import socketserver
    import threading
    _client, _storage, Session, _queue = ctx
    received = []

    class Smtp(socketserver.StreamRequestHandler):
        def handle(self):
            self.wfile.write(b"220 essai\r\n")
            data = False
            for line in self.rfile:
                received.append(line)
                if data and line != b".\r\n":
                    continue
                verb = line[:4].upper()
                self.wfile.write(b"354 ok\r\n" if not data and verb == b"DATA" else b"221 bye\r\n" if verb == b"QUIT" else b"250 ok\r\n")
                data = not data and verb == b"DATA"
                if verb == b"QUIT":
                    return
    server = socketserver.TCPServer(("127.0.0.1", 0), Smtp)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    channel = {"id": "c", "name": "C", "kind": "smtp", "host": "127.0.0.1", "port": server.server_address[1], "security": "none", "from_addr": "theia@x.org"}
    with Session() as s:
        s.add(AppSetting(key="notify_channels", value={"items": [channel]}))
        s.commit()
        alerts.send(s, {"channel": "c"}, ["a@x.org", "b@x.org"], "Theia : essai", "bonjour")
        text = b"".join(received)
        assert b"rcpt to:<a@x.org>" in text.lower() and b"rcpt to:<b@x.org>" in text.lower() and b"bonjour" in text
        server.shutdown()
        server.server_close()
        for cfg, to, reason in (({"channel": "c"}, ["a@x.org"], "injoignable"), ({"channel": "c"}, [], "aucune adresse"), ({"channel": "z"}, ["a@x.org"], "retiré")):
            with pytest.raises(alerts.NotSent, match=reason):
                alerts.send(s, cfg, to, "x", "y")


def test_lost_gpu_is_reported_only_where_there_was_one(box):
    _S, r, state, tick = box
    state["firing"] = None                                                  # sans supervision installée
    lost = json.dumps({"available": False, "reason": "aucun GPU CUDA visible dans le conteneur", "checked_at": 20})
    r.hset("mam:accel", "cuda", lost)
    assert tick() == []                                                     # serveur sans carte : normal
    r.hset("mam:accel", "nvenc", json.dumps({"available": True, "reason": "ok", "checked_at": 30}))
    assert tick() == []
    r.hset("mam:accel", "cuda", lost.replace("20", "40"))
    assert "carte graphique" in tick()[0][1] and tick(30) == [] and tick(300) == []
    r.hset("mam:accel", "opencl", json.dumps({"available": True, "reason": "ok", "checked_at": 50}))
    tick()
    assert "rentré dans l'ordre" in tick(6)[0][1]


def test_popup_lists_only_my_failures(ctx, auth_headers):
    client, _storage, Session, _queue = ctx
    first = client.get("/jobs/failures", headers=auth_headers).json()
    assert first["items"] == []                                              # rien d'antérieur à l'ouverture de la page
    with Session() as s:
        me = s.scalar(select(User).where(User.email == "tester@example.org"))
        bob = User(username="bob", password_hash="x")
        s.add(bob)
        s.commit()
        me_id, bob_id = me.id, bob.id
    state = {"now": datetime.now(timezone.utc).timestamp() - 120}
    _fail(Session, state, "À moi", me_id)
    _fail(Session, state, "Mon proxy", me_id, proxy=True)
    _fail(Session, state, "À bob", bob_id)
    _fail(Session, state, "Automatique", None)                               # sans auteur : seulement un administrateur
    ago = {"since": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()}
    out = client.get("/jobs/failures", headers=auth_headers, params=ago).json()
    assert {(x["kind"], x["title"]) for x in out["items"]} == {("workflow", "À moi"), ("proxy", "Mon proxy")}
    assert all(len(x["code"]) == 6 for x in out["items"])
    assert client.get("/jobs/failures", headers=auth_headers, params={"since": out["until"]}).json()["items"] == []
    with Session() as s:
        assert [x["title"] for x in alerts.failures_for(s, s.get(User, bob_id), datetime.now(timezone.utc) - timedelta(minutes=5), datetime.now(timezone.utc))] == ["À bob"]
        s.get(User, me_id).is_admin = True
        s.commit()
    assert {x["title"] for x in client.get("/jobs/failures", headers=auth_headers, params=ago).json()["items"]} == {"À moi", "Mon proxy", "Automatique"}
    assert client.get("/jobs/failures").status_code == 401
