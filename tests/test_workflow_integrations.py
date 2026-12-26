"""Briques « Intégrations » (lot 4) : appel d'API vers des hôtes autorisés (secrets jamais affichés) et script
Python réservé aux administrateurs, exécuté dans un conteneur jetable (ici : exécuteur local de test)."""
import json
import uuid

import pytest
from sqlalchemy import select

from mam.models import Asset, User, WorkflowRun, WorkflowStep
from mam.workflows import integrations, media
from tests.test_workflow_media import media_world, one_run, work  # noqa: F401
from tests.test_workflows import add_asset, drain, grant, graph_body, index, link, node, world  # noqa: F401

KEY = "k" * 40


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    class S:
        secret_key = KEY
    monkeypatch.setattr("mam.secretbox.get_settings", lambda: S())


def admin(Session, ids, name="alice"):
    with Session() as s:
        s.get(User, ids[name]).is_admin = True
        s.commit()


def endpoints(client, h, items):
    return client.put("/settings/api-endpoints", headers=h, json={"items": items})


# --- Paramètres : hôtes autorisés, secrets en écriture seule ---------------------------------------------------------

def test_api_endpoints_settings_secret_is_write_only(world):
    client, Session, h, ids = world
    assert endpoints(client, h["alice"], []).status_code == 403                 # droit « Paramètres → Gérer »
    admin(Session, ids)
    r = endpoints(client, h["alice"], [{"id": "dam", "name": "DAM", "base_url": "https://dam.example.org/api/", "auth": "bearer",
                                        "secret": "tok-SECRET-123"}])
    assert r.status_code == 200, r.text
    assert "tok-SECRET-123" not in r.text and r.json()["items"][0] == {
        "id": "dam", "name": "DAM", "base_url": "https://dam.example.org/api", "auth": "bearer", "header_name": None,
        "username": None, "secret_set": True, "verify_tls": True}
    assert "tok-SECRET-123" not in client.get("/settings/api-endpoints", headers=h["alice"]).text
    from mam.api.settings_routes import get_api_endpoints
    with Session() as s:
        stored = get_api_endpoints(s)[0]["secret"]
        assert stored.startswith("fernet1:") and "SECRET" not in stored
    # Secret absent : conservé ; vide : retiré (refusé si l'authentification en demande un).
    r = endpoints(client, h["alice"], [{"id": "dam", "name": "DAM 2", "base_url": "https://dam.example.org/api", "auth": "bearer"}])
    assert r.json()["items"][0]["secret_set"] is True
    with Session() as s:
        assert get_api_endpoints(s)[0]["secret"] == stored
    r = endpoints(client, h["alice"], [{"id": "dam", "name": "DAM", "base_url": "https://dam.example.org/api", "auth": "bearer", "secret": ""}])
    assert r.status_code == 422 and "secret requis" in r.text
    for bad in ("ftp://x.org", "https://user:pw@x.org", "https://x.org/a?b=1", "x.org"):
        r = endpoints(client, h["alice"], [{"id": "a", "name": "A", "base_url": bad}])
        assert r.status_code == 422, bad
    opts = client.get("/workflows/options", headers=h["alice"]).json()
    assert opts["api_endpoints"] == [{"id": "dam", "name": "DAM 2", "base_url": "https://dam.example.org/api"}]
    assert "fernet" not in json.dumps(opts)


def test_build_url_stays_under_the_allowed_base():
    b = "https://api.example.org/v1"
    assert integrations.build_url(b, "items/42") == "https://api.example.org/v1/items/42"
    assert integrations.build_url(b, "") == b
    for bad in ("https://evil.org/x", "//evil.org", "../admin", "a/%2e%2e/%2e%2e/x", "a b", "a\nb"):
        with pytest.raises(ValueError):
            integrations.build_url(b, bad)
    with pytest.raises(ValueError):                                              # autre chemin sur le même hôte
        integrations.build_url("https://api.example.org/v1", "/../v2/x")
    assert integrations.json_pick({"data": [{"id": 7}]}, "data.0.id") == 7 and integrations.json_pick({}, "a.b") is None


# --- Appel d'API ----------------------------------------------------------------------------------------------------

@pytest.fixture
def http(world, monkeypatch):
    client, Session, h, ids = world
    admin(Session, ids)
    assert endpoints(client, h["alice"], [{"id": "dam", "name": "DAM", "base_url": "https://dam.example.org/api", "auth": "header",
                                           "header_name": "X-Api-Key", "secret": "s3cr3t"}]).status_code == 200
    calls, replies = [], []

    def send(method, url, headers, body, timeout, verify):
        calls.append({"method": method, "url": url, "headers": headers, "body": body, "timeout": timeout})
        r = replies.pop(0) if replies else (200, b'{"data": {"id": "EXT-9"}}', "application/json")
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(integrations, "http_send", send)
    return client, Session, h, ids, calls, replies


def test_http_call_sends_secret_escapes_values_and_saves_response(http):
    client, Session, h, ids, calls, replies = http
    g = graph_body(ids, [node("c", "http.request", endpoint="dam", method="POST", path="assets/{asset.code}?t={asset.title}",
                              body='{"title": "{asset.title}", "id": "{asset.id}"}', save_field="programme", json_key="data.id"),
                         node("ok", "log", message="ok")], [link("t", "c"), link("c", "ok", "ok")])
    r = client.post("/workflows", headers=h["alice"], json=g)
    assert r.status_code == 201, r.text
    a = add_asset(Session, ids["rushes"], title='Plateau "JT" & co/1')
    index(Session, a)
    drain(Session)
    call = calls[0]
    with Session() as s:
        asset = s.get(Asset, a)
        assert call["url"] == f"https://dam.example.org/api/assets/{asset.code}?t=Plateau%20%22JT%22%20%26%20co%2F1"
        assert json.loads(call["body"]) == {"title": 'Plateau "JT" & co/1', "id": str(a)}
        assert call["headers"]["X-Api-Key"] == "s3cr3t" and call["headers"]["Content-Type"] == "application/json"
        assert asset.fields["programme"] == "EXT-9"
        run = s.scalars(select(WorkflowRun)).one()
        assert run.status == "succeeded"
        step = s.scalar(select(WorkflowStep).where(WorkflowStep.node_id == "c"))
        assert step.output["status"] == 200 and step.output["saved"] == ["programme"]
        dump = json.dumps([st.output for st in s.scalars(select(WorkflowStep))]) + (run.error or "")
        assert "s3cr3t" not in dump and "?t=" not in step.output["url"]               # ni secret, ni paramètres


def test_http_error_routes_to_error_port(http):
    client, Session, h, ids, calls, replies = http
    g = graph_body(ids, [node("c", "http.request", endpoint="dam", method="GET", path="x"),
                         node("ko", "end", outcome="failure", message="API KO")],
                   [link("t", "c"), link("c", "ko", "error")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    replies.append((404, b"not found", "text/plain"))
    index(Session, add_asset(Session, ids["rushes"]))
    drain(Session)
    run = one_run(Session)
    assert run.status == "failed" and run.error == "API KO"


def test_http_unreachable_without_error_port_retries_then_fails(http):
    from datetime import datetime, timedelta, timezone
    client, Session, h, ids, calls, replies = http
    g = graph_body(ids, [node("c", "http.request", endpoint="dam", method="GET")], [link("t", "c")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    replies.extend([OSError("connexion refusée")] * 5)
    index(Session, add_asset(Session, ids["rushes"]))
    later = datetime.now(timezone.utc)
    for _ in range(4):
        drain(Session, now=later)
        later += timedelta(minutes=10)
    run = one_run(Session)
    assert run.status == "failed" and "injoignable" in run.error and "s3cr3t" not in run.error
    assert len(calls) == 3                                                       # WORKFLOW_MAX_ATTEMPTS


def test_http_brick_refuses_unknown_endpoint(http):
    client, Session, h, ids, calls, replies = http
    g = graph_body(ids, [node("c", "http.request", endpoint="autre", method="GET")], [link("t", "c")])
    r = client.post("/workflows", headers=h["alice"], json=g)
    assert r.status_code == 422 and "hôte autorisé" in r.text


# --- Script ---------------------------------------------------------------------------------------------------------

def test_script_reserved_to_admins(world):
    client, Session, h, ids = world
    g = graph_body(ids, [node("s", "script.run", code="result['message'] = 'x'")], [link("t", "s")])
    r = client.post("/workflows", headers=h["alice"], json=g)
    assert r.status_code == 422 and "administrateurs" in r.text
    admin(Session, ids)
    bad = graph_body(ids, [node("s", "script.run", code="def (:")], [link("t", "s")])
    assert "syntaxe" in client.post("/workflows", headers=h["alice"], json=bad).text
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    with Session() as s:                                                          # n'est plus administrateur
        s.get(User, ids["alice"]).is_admin = False
        s.commit()
    index(Session, add_asset(Session, ids["rushes"]))
    drain(Session)
    assert "plus administrateur" in one_run(Session).error


def _script_world(media_world, code, file="none", timeout=20):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    admin(Session, ids)
    g = graph_body(ids, [node("s", "script.run", code=code, file=file, timeout=timeout)], [link("t", "s")])
    r = client.post("/workflows", headers=h["alice"], json=g)
    assert r.status_code == 201, r.text
    a = add_asset(Session, ids["rushes"], title="Rush 12")
    with Session() as s:
        base.objects[s.get(Asset, a).storage_key] = (b"MEDIA-BYTES", "video/mp4")
    index(Session, a)
    r = runner()
    r.script_runner = media.local_script_runner
    work(Session, r)
    return Session, a


def test_script_reads_context_and_file_and_writes_fields(media_world):
    code = ("import os\n"
            "data = open(context['file'], 'rb').read()\n"
            "print('taille', len(data))\n"
            "result['fields'] = {'programme': context['asset']['title'].upper()}\n"
            "result['message'] = f\"{len(data)} octets\"\n"
            "result['data'] = {'steps': sorted(context['steps'])}\n")
    Session, a = _script_world(media_world, code, file="original")
    run = one_run(Session)
    assert run.status == "succeeded", run.error
    with Session() as s:
        assert s.get(Asset, a).fields["programme"] == "RUSH 12"
        st = s.scalar(select(WorkflowStep).where(WorkflowStep.node_id == "s"))
        assert st.output["message"] == "11 octets" and "taille 11" in st.output["log"] and st.output["saved"] == ["programme"]


def test_script_error_and_timeout_fail_with_reason(media_world):
    Session, _ = _script_world(media_world, "raise ValueError('valeur attendue absente')")
    run = one_run(Session)
    assert run.status == "failed" and "valeur attendue absente" in run.error


def test_script_timeout(media_world):
    Session, _ = _script_world(media_world, "import time\ntime.sleep(5)", timeout=1)
    run = one_run(Session)
    assert run.status == "failed" and "durée maximale dépassée" in run.error


def test_script_can_be_tried_before_saving(media_world):
    """Éditeur de la brique « Script » : même exécution qu'en production, résultat montré, rien d'écrit."""
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    url = "/workflows/script-tests"
    assert client.post(url, headers=h["alice"], json={"code": "x = 1"}).status_code == 403
    admin(Session, ids)
    a = add_asset(Session, ids["rushes"], title="Rush 12")
    with Session() as s:
        asset = s.get(Asset, a)
        code, before = asset.code, dict(asset.fields or {})
        base.objects[asset.storage_key] = (b"MEDIA-BYTES", "video/mp4")
    r = runner()
    r.script_runner = media.local_script_runner

    def trial(source, **body):
        started = client.post(url, headers=h["alice"], json={"code": source, **body})
        assert started.status_code == 201 and started.json()["status"] == "pending", started.text
        assert r.run_once()
        return client.get(f"{url}/{started.json()['id']}", headers=h["alice"]).json()
    out = trial("print('bonjour')\nresult['message'] = context['asset']['title']\nresult['data'] = {'n': len(open(context['file'], 'rb').read())}\n"
                "result['fields'] = {'inconnu': 'x'}", asset_code=code.lower(), file="last")
    assert (out["status"], out["ok"], out["message"], out["data"]) == ("done", True, "Rush 12", {"n": 11}), out
    assert "bonjour" in out["log"] and out["fields"] == {"inconnu": "x"} and "inconnu" in out["fields_error"]
    with Session() as s:
        assert dict(s.get(Asset, a).fields or {}) == before
    out = trial("raise ValueError('valeur attendue absente')")
    assert out["ok"] is False and "valeur attendue absente" in out["error"]
    refused = lambda **body: client.post(url, headers=h["alice"], json={"code": "x = 1", **body}).json()["detail"][0]["loc"][-1]   # noqa: E731
    assert [refused(code="def (:"), refused(asset_code="ZZZZZZ"), refused(file="original"), refused(network="x")] == ["code", "asset_code", "asset_code", "network"]
    # arrêté avant d'être pris : jamais exécuté ; invisible pour les autres
    test_id = client.post(url, headers=h["alice"], json={"code": "x = 1"}).json()["id"]
    assert client.get(f"{url}/{test_id}", headers=h["bob"]).status_code in (403, 404)
    assert client.delete(f"{url}/{test_id}", headers=h["alice"]).status_code == 204
    assert not r.run_once() and client.get(f"{url}/{test_id}", headers=h["alice"]).json()["status"] == "cancelled"


def test_script_refused_without_isolated_runner(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    admin(Session, ids)
    g = graph_body(ids, [node("s", "script.run", code="result['message'] = 'x'")], [link("t", "s")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    index(Session, add_asset(Session, ids["rushes"]))
    work(Session, runner())                                                       # script_runner absent (mode local)
    assert "conteneurs dédiés" in one_run(Session).error
