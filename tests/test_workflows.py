"""Moteur de workflows : briques validées à l'enregistrement avec les droits de l'auteur, exécutions créées dans la
transaction de l'indexation (ni perdues ni en double), étapes exécutées une fois avec les droits du propriétaire
revérifiés, échec sans trace, relance, annulation, purge, et API (droits workflows.view / workflows.manage)."""
import logging
import uuid
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from mam import retention
from mam.auth import hash_password
from mam.models import (Asset, AssetStatus, Folder, FolderGrant, FolderRole, UserCapability, User, Workflow,
                        WorkflowRun, WorkflowStep)
from mam.permissions import create_folder
from mam.workflows import bricks, engine

PASSWORD = "mot de passe solide 42"


@pytest.fixture
def world(ctx):
    """alice : workflows.manage, Modification sur Rushes et Prêts ; bob : workflows.view seulement, Lecture sur Rushes."""
    client, _, Session, _ = ctx
    with Session() as s:
        alice = User(email="alice@example.org", password_hash=hash_password(PASSWORD), is_active=True)
        bob = User(email="bob@example.org", password_hash=hash_password(PASSWORD), is_active=True)
        carol = User(email="carol@example.org", password_hash=hash_password(PASSWORD), is_active=True)
        s.add_all([alice, bob, carol])
        s.flush()
        rushes = create_folder(s, "Rushes", None)
        jour = create_folder(s, "Jour 1", rushes)
        prets = create_folder(s, "Prêts", None)
        secret = create_folder(s, "Secret", None)
        s.add_all([FolderGrant(folder_id=rushes.id, user_id=alice.id, role=FolderRole.EDITOR),
                   FolderGrant(folder_id=prets.id, user_id=alice.id, role=FolderRole.EDITOR),
                   FolderGrant(folder_id=rushes.id, user_id=bob.id, role=FolderRole.READER),
                   UserCapability(user_id=alice.id, capability="workflows.view"),
                   UserCapability(user_id=alice.id, capability="workflows.manage"),
                   UserCapability(user_id=bob.id, capability="workflows.view")])
        s.commit()
        ids = {"alice": alice.id, "bob": bob.id, "rushes": rushes.id, "jour": jour.id, "prets": prets.id, "secret": secret.id}
    heads = {}
    for name in ("alice", "bob", "carol"):
        r = client.post("/auth/login", json={"email": f"{name}@example.org", "password": PASSWORD})
        heads[name] = {"Authorization": f"Bearer {r.json()['access_token']}"}
    return client, Session, heads, ids


def add_asset(Session, folder_id, title="rush", mime="video/mp4", status=AssetStatus.PROCESSING):
    with Session() as s:
        a = Asset(title=title, filename=f"{title}.mp4", mime_type=mime, size_bytes=1, storage_key=f"o/{uuid.uuid4()}",
                  folder_id=folder_id, status=status)
        s.add(a)
        s.commit()
        return a.id


def body(ids, steps=None, trigger=None, name="Rushes prêts"):
    """Workflow en ligne : déclencheur → briques (graphe « t → s0 → s1… »)."""
    trigger = trigger or {"brick": "asset.ready", "params": {"folder_id": str(ids["rushes"])}}
    steps = steps if steps is not None else [
        {"brick": "metadata.set", "params": {"fields": {"programme": "Journal", "tags": ["rush"]}}},
        {"brick": "asset.move", "params": {"folder_id": str(ids["prets"])}}]
    return {"name": name, "graph": bricks.linear_graph(trigger, steps)}


def node(nid, brick, x=0, **params):
    return {"id": nid, "brick": brick, "params": params, "x": x, "y": 0}


def link(a, b, port="out"):
    return {"from": a, "port": port, "to": b}


def index(Session, asset_id):
    """Fin d'indexation, comme mam.indexer : statut et déclenchement dans la même transaction."""
    with Session() as s:
        a = s.get(Asset, asset_id)
        a.status = AssetStatus.INDEXED
        engine.on_asset_ready(s, a)
        s.commit()


def drain(Session, now=None, limit=50):
    n = 0
    while n < limit and engine.process_one(Session, max_attempts=3, now=now):
        n += 1
    return n


def runs(Session):
    with Session() as s:
        return list(s.scalars(select(WorkflowRun).order_by(WorkflowRun.created_at)))


# --- Catalogue et enregistrement -----------------------------------------------------------------------------------

def test_catalog_lists_triggers_and_actions_with_params(world):
    client, _, h, _ = world
    r = client.get("/workflows/bricks", headers=h["bob"])
    assert r.status_code == 200
    keys = {b["key"]: b for b in r.json()["bricks"]}
    assert {"asset.ready", "manual", "metadata.set", "asset.move", "send.to", "wait"} <= set(keys)
    assert keys["asset.ready"]["kind"] == "trigger" and keys["asset.move"]["kind"] == "action"
    assert [p["key"] for p in keys["asset.ready"]["params"]] == ["folder_id", "include_subfolders", "media_kind"]


def test_view_and_manage_capabilities(world):
    client, _, h, ids = world
    assert client.get("/workflows", headers=h["carol"]).status_code == 403
    assert client.get("/workflows", headers=h["bob"]).status_code == 200
    assert client.post("/workflows", headers=h["bob"], json=body(ids)).status_code == 403
    r = client.post("/workflows", headers=h["alice"], json=body(ids))
    assert r.status_code == 201, r.text
    wf = r.json()
    assert wf["owner"] == "alice@example.org" and wf["version"] == 1 and len(wf["graph"]["nodes"]) == 3
    assert wf["graph"]["nodes"][1]["params"]["fields"] == {"programme": "Journal", "tags": ["rush"]}
    assert wf["trigger"]["brick"] == "asset.ready" and len(wf["graph"]["edges"]) == 2


def test_bricks_validated_with_author_rights(world):
    client, _, h, ids = world
    bad = body(ids, steps=[{"brick": "asset.move", "params": {"folder_id": str(ids["secret"])}},
                           {"brick": "metadata.set", "params": {"fields": {"inconnu": "x"}}},
                           {"brick": "wait", "params": {"seconds": 0}},
                           {"brick": "nope", "params": {}}],
               trigger={"brick": "asset.ready", "params": {"folder_id": str(uuid.uuid4())}})
    r = client.post("/workflows", headers=h["alice"], json=bad)
    assert r.status_code == 422
    locs = {tuple(d["loc"]) for d in r.json()["detail"]}
    assert ("body", "graph", "nodes", 0, "folder_id") in locs
    assert ("body", "graph", "nodes", 1, "folder_id") in locs
    assert ("body", "graph", "nodes", 2, "fields") in locs
    assert ("body", "graph", "nodes", 3, "seconds") in locs
    assert ("body", "graph", "nodes", 4, "brick") in locs
    r = client.post("/workflows", headers=h["alice"], json=body(ids, steps=[]))
    assert r.status_code == 422 and r.json()["detail"][0]["loc"] == ["body", "graph", "graph"]
    # Send to : droit « Send to » et stockage de playout autorisé requis
    send = body(ids, steps=[{"brick": "send.to", "params": {"storage_id": str(uuid.uuid4())}}])
    r = client.post("/workflows", headers=h["alice"], json=send)
    assert r.status_code == 422 and r.json()["detail"][0]["loc"] == ["body", "graph", "nodes", 1, "storage_id"]


def test_duplicate_name_conflict_and_update_bumps_version(world):
    client, _, h, ids = world
    wf = client.post("/workflows", headers=h["alice"], json=body(ids)).json()
    assert client.post("/workflows", headers=h["alice"], json=body(ids)).status_code == 409
    r = client.patch(f"/workflows/{wf['id']}", headers=h["alice"], json={"enabled": False})
    assert r.json()["enabled"] is False and r.json()["version"] == 1
    moved = wf["graph"]
    moved["nodes"][1]["x"] = 999                          # déplacer une brique : pas une nouvelle version
    r = client.patch(f"/workflows/{wf['id']}", headers=h["alice"], json={"graph": moved})
    assert r.json()["version"] == 1 and r.json()["graph"]["nodes"][1]["x"] == 999
    new = body(ids, steps=[{"brick": "wait", "params": {"seconds": 5}}])["graph"]
    r = client.patch(f"/workflows/{wf['id']}", headers=h["alice"], json={"graph": new})
    assert r.status_code == 200 and r.json()["version"] == 2 and r.json()["graph"]["nodes"][1]["params"] == {"seconds": 5}


# --- Déclenchement -------------------------------------------------------------------------------------------------

def test_indexed_asset_triggers_once_per_file_version(world):
    client, Session, h, ids = world
    client.post("/workflows", headers=h["alice"], json=body(ids))
    a = add_asset(Session, ids["jour"])                   # sous-dossier de Rushes
    index(Session, a)
    index(Session, a)                                     # indexation rejouée : pas de doublon
    assert len(runs(Session)) == 1
    with Session() as s:
        s.get(Asset, a).file_version = 2
        s.commit()
    index(Session, a)                                     # nouvelle version du fichier : nouvelle exécution
    assert len(runs(Session)) == 2


def test_trigger_filters_folder_subfolders_kind_and_disabled(world):
    client, Session, h, ids = world
    trig = {"brick": "asset.ready", "params": {"folder_id": str(ids["rushes"]), "include_subfolders": False, "media_kind": "audio"}}
    wf = client.post("/workflows", headers=h["alice"], json=body(ids, trigger=trig)).json()
    index(Session, add_asset(Session, ids["jour"], mime="audio/wav"))     # sous-dossier exclu
    index(Session, add_asset(Session, ids["rushes"], mime="video/mp4"))   # pas un son
    index(Session, add_asset(Session, ids["prets"], mime="audio/wav"))    # autre dossier
    assert runs(Session) == []
    index(Session, add_asset(Session, ids["rushes"], mime="audio/wav"))
    assert len(runs(Session)) == 1
    client.patch(f"/workflows/{wf['id']}", headers=h["alice"], json={"enabled": False})
    index(Session, add_asset(Session, ids["rushes"], mime="audio/wav"))
    assert len(runs(Session)) == 1


def test_indexer_finish_creates_runs_in_same_transaction(world):
    client, Session, h, ids = world
    from mam.indexer.worker import Indexer
    client.post("/workflows", headers=h["alice"], json=body(ids))
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        Indexer._finish(s, s.get(Asset, a), AssetStatus.INDEXED, {}, 10.0, None)
    assert len(runs(Session)) == 1
    b = add_asset(Session, ids["rushes"])
    with Session() as s:
        Indexer._finish(s, s.get(Asset, b), AssetStatus.FAILED, {}, None, "probe")
    assert len(runs(Session)) == 1                        # échec d'indexation : pas de déclenchement


# --- Exécution -----------------------------------------------------------------------------------------------------

def test_steps_run_in_order_with_owner_rights(world, caplog):
    client, Session, h, ids = world
    client.post("/workflows", headers=h["alice"], json=body(ids))
    a = add_asset(Session, ids["rushes"])
    index(Session, a)
    with caplog.at_level(logging.INFO, logger="mam.audit"):
        assert drain(Session) == 2
    with Session() as s:
        asset = s.get(Asset, a)
        assert asset.folder_id == ids["prets"]
        assert asset.fields["programme"] == "Journal" and asset.fields["tags"] == ["rush"]
        run = s.scalars(select(WorkflowRun)).one()
        assert run.status == "succeeded" and run.finished_at is not None
        steps = s.scalars(select(WorkflowStep).order_by(WorkflowStep.position)).all()
        assert [st.status for st in steps] == ["succeeded", "succeeded"]
        assert steps[1].output["to_folder"] == str(ids["prets"])
    actions = {r.action for r in caplog.records if getattr(r, "event", None) == "audit"}
    assert {"asset_fields_updated", "asset_moved"} <= actions
    moved = next(r for r in caplog.records if getattr(r, "action", None) == "asset_moved")
    assert moved.workflow_id and moved.user_id == str(ids["alice"])
    assert drain(Session) == 0                            # rien n'est refait


def test_metadata_brick_keeps_other_fields(world):
    client, Session, h, ids = world
    client.post("/workflows", headers=h["alice"], json=body(ids, steps=[
        {"brick": "metadata.set", "params": {"fields": {"programme": "Journal"}}}]))
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        s.get(Asset, a).fields = {"author": "Léa", "description": "plan large"}
        s.commit()
    index(Session, a)
    drain(Session)
    with Session() as s:
        assert s.get(Asset, a).fields == {"author": "Léa", "description": "plan large", "programme": "Journal"}


def test_lost_right_fails_step_without_trace_then_retry(world):
    client, Session, h, ids = world
    client.post("/workflows", headers=h["alice"], json=body(ids))
    a = add_asset(Session, ids["rushes"])
    index(Session, a)
    with Session() as s:                                  # droit retiré sur la cible après l'enregistrement
        s.query(FolderGrant).filter_by(folder_id=ids["prets"], user_id=ids["alice"]).delete()
        s.commit()
    drain(Session)
    with Session() as s:
        run = s.scalars(select(WorkflowRun)).one()
        assert run.status == "failed" and "« Déplacer le média »" in run.error and "droit" in run.error
        assert s.get(Asset, a).folder_id == ids["rushes"]          # rien de fait par l'étape en échec
        assert s.get(Asset, a).fields["programme"] == "Journal"    # l'étape 1 reste faite
        s.add(FolderGrant(folder_id=ids["prets"], user_id=ids["alice"], role=FolderRole.EDITOR))
        s.commit()
        run_id = run.id
    r = client.post(f"/workflow-runs/{run_id}/retry", headers=h["alice"])
    assert r.status_code == 200 and r.json()["status"] == "running"
    drain(Session)
    with Session() as s:
        assert s.get(WorkflowRun, run_id).status == "succeeded" and s.get(Asset, a).folder_id == ids["prets"]
        assert [st.attempts for st in s.scalars(select(WorkflowStep).order_by(WorkflowStep.position))] == [1, 1]


def test_transient_error_retried_with_backoff_then_failed(world, monkeypatch):
    client, Session, h, ids = world
    client.post("/workflows", headers=h["alice"], json=body(ids, steps=[{"brick": "wait", "params": {"seconds": 1}}]))
    index(Session, add_asset(Session, ids["rushes"]))
    monkeypatch.setattr(bricks, "_run_wait", lambda ctx: (_ for _ in ()).throw(ConnectionError("PostgreSQL coupé")))
    monkeypatch.setitem(bricks.ACTIONS, "wait", (*bricks.ACTIONS["wait"][:2], bricks._run_wait))
    now = datetime.now(timezone.utc)
    assert drain(Session, now=now) == 1                   # 1er essai, puis délai
    with Session() as s:
        st = s.scalars(select(WorkflowStep)).one()
        assert st.status == "ready" and st.attempts == 1 and "PostgreSQL" in st.error
    assert drain(Session, now=now) == 0                   # pas avant le délai
    drain(Session, now=now + timedelta(minutes=5))
    drain(Session, now=now + timedelta(minutes=10))
    with Session() as s:
        assert s.scalars(select(WorkflowStep)).one().status == "failed"
        assert s.scalars(select(WorkflowRun)).one().status == "failed"


def test_wait_brick_postpones_without_failing(world):
    client, Session, h, ids = world
    client.post("/workflows", headers=h["alice"], json=body(ids, steps=[
        {"brick": "wait", "params": {"seconds": 60}}, {"brick": "asset.move", "params": {"folder_id": str(ids["prets"])}}]))
    a = add_asset(Session, ids["rushes"])
    index(Session, a)
    now = datetime.now(timezone.utc)
    drain(Session, now=now)
    assert drain(Session, now=now + timedelta(seconds=30)) == 0
    with Session() as s:
        assert s.scalars(select(WorkflowRun)).one().status == "running" and s.get(Asset, a).folder_id == ids["rushes"]
    drain(Session, now=now + timedelta(seconds=61))
    with Session() as s:
        assert s.scalars(select(WorkflowRun)).one().status == "succeeded" and s.get(Asset, a).folder_id == ids["prets"]


def test_disabled_owner_fails_run(world):
    client, Session, h, ids = world
    client.post("/workflows", headers=h["alice"], json=body(ids))
    index(Session, add_asset(Session, ids["rushes"]))
    with Session() as s:
        s.get(User, ids["alice"]).is_active = False
        s.commit()
    drain(Session)
    with Session() as s:
        run = s.scalars(select(WorkflowRun)).one()
        assert run.status == "failed" and "désactivé" in run.error


def test_cancel_stops_remaining_steps(world):
    client, Session, h, ids = world
    client.post("/workflows", headers=h["alice"], json=body(ids, steps=[
        {"brick": "wait", "params": {"seconds": 600}}, {"brick": "asset.move", "params": {"folder_id": str(ids["prets"])}}]))
    a = add_asset(Session, ids["rushes"])
    index(Session, a)
    drain(Session)
    run_id = runs(Session)[0].id
    assert client.post(f"/workflow-runs/{run_id}/cancel", headers=h["bob"]).status_code == 403
    r = client.post(f"/workflow-runs/{run_id}/cancel", headers=h["alice"])
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert drain(Session, now=datetime.now(timezone.utc) + timedelta(hours=1)) == 0
    with Session() as s:
        assert s.get(Asset, a).folder_id == ids["rushes"]
    assert client.post(f"/workflow-runs/{run_id}/cancel", headers=h["alice"]).status_code == 409


# --- API des exécutions --------------------------------------------------------------------------------------------

def test_manual_run_by_code_and_run_list_filtered_by_readable_assets(world):
    client, Session, h, ids = world
    wf = client.post("/workflows", headers=h["alice"], json=body(ids, trigger={"brick": "manual", "params": {}},
                                                                  steps=[{"brick": "metadata.set", "params": {"fields": {"programme": "Mag"}}}])).json()
    a = add_asset(Session, ids["prets"], status=AssetStatus.INDEXED)
    with Session() as s:
        code = s.get(Asset, a).code
    assert client.post(f"/workflows/{wf['id']}/runs", headers=h["alice"], json={}).status_code == 422
    assert client.post(f"/workflows/{wf['id']}/runs", headers=h["alice"], json={"asset_code": "ZZZZZZ"}).status_code == 404
    r = client.post(f"/workflows/{wf['id']}/runs", headers=h["alice"], json={"asset_code": code.lower()})
    assert r.status_code == 201 and r.json()["asset_code"] == code and r.json()["triggered_by"] == "manual"
    # Pastille du menu : mêmes limites que la liste, et rien sans le droit « Workflows : voir » (carol).
    badge = {who: client.get("/jobs/active", headers=h[who]).json().get("workflows") for who in ("alice", "bob", "carol")}
    none = {"failed": 0, "processing": 0, "pending": 0}
    assert badge == {"alice": {**none, "pending": 1}, "bob": none, "carol": None}
    drain(Session)
    assert client.get("/jobs/active", headers=h["alice"]).json()["workflows"] == none      # terminé : plus compté
    lst = client.get("/workflow-runs", headers=h["alice"]).json()
    assert lst["total"] == 1 and lst["counts"]["succeeded"] == 1 and lst["items"][0]["workflow_name"] == "Rushes prêts"
    assert client.get("/workflow-runs", headers=h["bob"]).json()["total"] == 0        # bob ne lit pas Prêts
    assert client.get(f"/workflow-runs/{r.json()['id']}", headers=h["bob"]).status_code == 404
    detail = client.get(f"/workflow-runs/{r.json()['id']}", headers=h["alice"]).json()
    assert detail["steps"][0]["label"] == "Écrire des métadonnées" and detail["steps"][0]["status"] == "succeeded"
    assert client.get("/workflow-runs?status=failed", headers=h["alice"]).json()["total"] == 0


def test_delete_refused_while_running_then_removes_history(world):
    client, Session, h, ids = world
    wf = client.post("/workflows", headers=h["alice"], json=body(ids)).json()
    index(Session, add_asset(Session, ids["rushes"]))
    assert client.delete(f"/workflows/{wf['id']}", headers=h["alice"]).status_code == 409
    drain(Session)
    assert client.delete(f"/workflows/{wf['id']}", headers=h["alice"]).status_code == 204
    with Session() as s:
        assert s.scalars(select(WorkflowRun)).all() == [] and s.scalars(select(WorkflowStep)).all() == []
        assert s.scalars(select(Workflow)).all() == []


def test_retention_purges_finished_runs_only(world):
    client, Session, h, ids = world
    client.post("/workflows", headers=h["alice"], json=body(ids))
    index(Session, add_asset(Session, ids["rushes"]))
    drain(Session)                                         # 1re exécution terminée
    index(Session, add_asset(Session, ids["rushes"], title="b"))   # 2e en attente
    old = datetime.now(timezone.utc) - timedelta(days=60)
    with Session() as s:
        for r in s.scalars(select(WorkflowRun)):
            r.created_at = old
            if r.finished_at:
                r.finished_at = old
        s.commit()
        assert retention.purge(s, 30)["workflow_runs"] == 1
        left = s.scalars(select(WorkflowRun)).all()
        assert len(left) == 1 and left[0].status in ("pending", "running")


def test_asset_kind_uses_detected_kind():
    a = Asset(mime_type="application/mxf", media_metadata={"detected_kind": "video"})
    assert bricks.asset_kind(a) == "video"
    assert bricks.asset_kind(Asset(mime_type="image/png")) == "image"
    assert bricks.asset_kind(Asset(mime_type="application/pdf")) == "other"
    assert isinstance(Folder, type)


# --- Graphe : branches, jonctions, Fin, Logs, vue en direct --------------------------------------------------------

def graph_body(ids, nodes, edges, name="Graphe"):
    trig = node("t", "asset.ready", folder_id=str(ids["rushes"]))
    return {"name": name, "graph": {"nodes": [trig, *nodes], "edges": edges}}


def test_graph_validation_cycles_ports_and_links(world):
    client, _, h, ids = world
    a, b = node("a", "wait", seconds=5), node("b", "wait", seconds=5)
    cyc = graph_body(ids, [a, b], [link("t", "a"), link("a", "b"), link("b", "a")])
    r = client.post("/workflows", headers=h["alice"], json=cyc)
    assert r.status_code == 422 and "boucle" in r.json()["detail"][0]["msg"]
    bad = graph_body(ids, [a, node("e", "end")], [link("t", "a"), link("a", "e", port="non"), link("e", "a"), link("a", "t")])
    locs = {tuple(d["loc"]): d["msg"] for d in client.post("/workflows", headers=h["alice"], json=bad).json()["detail"]}
    assert locs[("body", "graph", "edges", 1)] == "sortie inconnue"
    assert "Fin" not in str(locs) and ("body", "graph", "edges", 3) in locs          # lien vers le déclencheur
    two = graph_body(ids, [a, node("t2", "manual")], [link("t", "a")])
    assert "un seul" in client.post("/workflows", headers=h["alice"], json=two).json()["detail"][0]["msg"]
    tpl = graph_body(ids, [node("l", "log", message="{asset.nope}")], [link("t", "l")])
    assert "variable inconnue" in client.post("/workflows", headers=h["alice"], json=tpl).json()["detail"][0]["msg"]


def test_parallel_branches_join_once_and_log_template(world, caplog):
    client, Session, h, ids = world
    g = graph_body(ids, [node("m", "metadata.set", fields={"programme": "JT"}), node("w", "wait", seconds=30),
                         node("l", "log", message="prêt : {asset.code} {asset.fields.programme} ({workflow.name})"),
                         node("v", "asset.move", folder_id=str(ids["prets"]))],
                   [link("t", "m"), link("t", "w"), link("m", "l"), link("w", "l"), link("l", "v")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    index(Session, a)
    now = datetime.now(timezone.utc)
    with caplog.at_level(logging.INFO, logger="mam.workflows"):
        drain(Session, now=now)                            # m fait ; l attend la branche w (en pause)
    with Session() as s:
        code = s.get(Asset, a).code
        st = {x.node_id: x for x in s.scalars(select(WorkflowStep))}
        assert st["w"].status == "on_hold" and st["l"].status == "joining" and "v" not in st
        assert s.scalars(select(WorkflowRun)).one().status == "running"
    run_id = runs(Session)[0].id
    detail = client.get(f"/workflow-runs/{run_id}", headers=h["alice"]).json()
    assert detail["state"] == "on_hold" and detail["steps_left"] == 3 and set(detail["current"]) == {"Attendre", "Logs"}
    drain(Session, now=now + timedelta(seconds=31))        # w terminé : jonction franchie, l puis v, une fois
    with Session() as s:
        st = {x.node_id: x for x in s.scalars(select(WorkflowStep))}
        assert len(s.scalars(select(WorkflowStep).where(WorkflowStep.node_id == "l")).all()) == 1
        assert st["l"].output["message"] == f"prêt : {code} JT (Graphe)" and st["v"].status == "succeeded"
        assert s.scalars(select(WorkflowRun)).one().status == "succeeded"
    assert any(getattr(r, "event", None) == "workflow_log" for r in caplog.records)


def test_end_brick_aborts_other_branches_and_sets_outcome(world):
    client, Session, h, ids = world
    g = graph_body(ids, [node("w", "wait", seconds=600), node("e", "end", outcome="failure", message="rejet {asset.code}")],
                   [link("t", "w"), link("t", "e")])
    client.post("/workflows", headers=h["alice"], json=g)
    a = add_asset(Session, ids["rushes"])
    index(Session, a)
    drain(Session)
    with Session() as s:
        run = s.scalars(select(WorkflowRun)).one()
        code = s.get(Asset, a).code
        assert run.status == "failed" and run.error == f"rejet {code}"
        w = s.scalars(select(WorkflowStep).where(WorkflowStep.node_id == "w")).one()
        assert w.status == "cancelled" and "fin du workflow" in w.error


def test_failure_aborts_branches_and_retry_restores_them(world):
    client, Session, h, ids = world
    g = graph_body(ids, [node("w", "wait", seconds=600), node("v", "asset.move", folder_id=str(ids["prets"]))],
                   [link("t", "w"), link("t", "v")])
    client.post("/workflows", headers=h["alice"], json=g)
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        s.query(FolderGrant).filter_by(folder_id=ids["prets"], user_id=ids["alice"]).delete()
        s.commit()
    index(Session, a)
    drain(Session)
    with Session() as s:
        st = {x.node_id: x.status for x in s.scalars(select(WorkflowStep))}
        assert st == {"w": "cancelled", "v": "failed"}
        s.add(FolderGrant(folder_id=ids["prets"], user_id=ids["alice"], role=FolderRole.EDITOR))
        s.commit()
    run_id = runs(Session)[0].id
    assert client.post(f"/workflow-runs/{run_id}/retry", headers=h["alice"]).status_code == 200
    drain(Session)
    with Session() as s:
        st = {x.node_id: x.status for x in s.scalars(select(WorkflowStep))}
        assert st == {"w": "on_hold", "v": "succeeded"} and s.get(Asset, a).folder_id == ids["prets"]


def test_live_view_counts_jobs_per_brick_and_moves(world):
    client, Session, h, ids = world
    wf = client.post("/workflows", headers=h["alice"], json=body(ids, steps=[
        {"brick": "metadata.set", "params": {"fields": {"programme": "JT"}}}, {"brick": "wait", "params": {"seconds": 60}}])).json()
    for i in range(3):
        index(Session, add_asset(Session, ids["rushes"], title=f"r{i}"))
    live = client.get(f"/workflows/{wf['id']}/live", headers=h["bob"]).json()
    assert live["nodes"]["s0"]["ready"] == 3 and live["active_jobs"] == 3
    drain(Session)
    live = client.get(f"/workflows/{wf['id']}/live", headers=h["alice"]).json()
    assert live["nodes"]["s1"]["on_hold"] == 3 and "s0" not in live["nodes"]
    jobs = live["jobs"]["s1"]
    assert {j["asset_title"] for j in jobs} == {"r0", "r1", "r2"} and {j["status"] for j in jobs} == {"on_hold"}
    assert all(j["asset_id"] and j["run_id"] and j["since"] for j in jobs) and "s0" not in live["jobs"]
    assert {(m["from"], m["to"]) for m in live["moves"]} == {("t", "s0"), ("s0", "s1")}
    assert all(m["run"] for m in live["moves"])                   # une seule bille par job (planMoves)
    lst = client.get(f"/workflow-runs?workflow_id={wf['id']}", headers=h["alice"]).json()
    assert {r["steps_left"] for r in lst["items"]} == {1} and {r["state"] for r in lst["items"]} == {"on_hold"}


def test_node_history_lists_past_media_with_time_spent(world):
    client, Session, h, ids = world
    wf = client.post("/workflows", headers=h["alice"], json=body(ids, steps=[
        {"brick": "metadata.set", "params": {"fields": {"programme": "JT"}}}, {"brick": "wait", "params": {"seconds": 60}}])).json()
    for i in range(3):
        index(Session, add_asset(Session, ids["rushes"], title=f"r{i}"))
    drain(Session)
    with Session() as s:                                   # 90 s dans la première brique
        for st in s.scalars(select(WorkflowStep).where(WorkflowStep.node_id == "s0")):
            st.created_at = st.finished_at - timedelta(seconds=90)
        s.commit()
    url = f"/workflows/{wf['id']}/nodes"
    past = client.get(f"{url}/s0/history?limit=2", headers=h["alice"]).json()
    assert past["total"] == 3 and len(past["items"]) == 2
    assert all(p["seconds"] == 90 and p["status"] == "succeeded" and p["asset_code"] and p["previous"] is None for p in past["items"])
    assert client.get(f"{url}/s1/history", headers=h["alice"]).json() == {"total": 0, "items": []}      # encore dedans
    live = client.get(f"/workflows/{wf['id']}/live", headers=h["alice"]).json()["jobs"]["s1"]
    assert all(j["previous"] == {"label": "Écrire des métadonnées", "seconds": 90} for j in live)
    trig = client.get(f"{url}/t/history", headers=h["alice"]).json()
    assert trig["total"] == 3 and {p["asset_title"] for p in trig["items"]} == {"r0", "r1", "r2"}
    assert {p["status"] for p in trig["items"]} == {"running"}                        # déclencheur : état réel du job lancé
    assert client.get(f"{url}/inconnue/history", headers=h["alice"]).status_code == 404
    drain(Session, now=datetime.now(timezone.utc) + timedelta(seconds=120))
    done = client.get(f"{url}/s1/history", headers=h["alice"]).json()
    assert done["total"] == 3 and all(p["previous"]["seconds"] == 90 and p["seconds"] >= 60 for p in done["items"])


def test_retry_restarts_the_time_spent_in_the_brick(world):
    client, Session, h, ids = world
    client.post("/workflows", headers=h["alice"], json=body(ids, steps=[{"brick": "log", "params": {"message": "x"}}]))
    index(Session, add_asset(Session, ids["rushes"]))
    drain(Session)
    now = datetime.now(timezone.utc)
    with Session() as s:
        st = s.scalar(select(WorkflowStep))
        run = s.get(WorkflowRun, st.run_id)
        st.status, run.status, st.created_at = "failed", "failed", now - timedelta(hours=5)
        s.flush()
        engine.retry_run(s, run, now=now)
        assert st.status == "ready" and st.created_at == now


def test_steps_to_end_counts_longest_branch():
    g = {"nodes": [{"id": x, "brick": "wait"} for x in "tabcd"],
         "edges": [link("t", "a"), link("a", "b"), link("b", "c"), link("a", "d")]}
    assert bricks.steps_to_end(g, "a") == 3 and bricks.steps_to_end(g, "d") == 1 and bricks.has_cycle(g) is False


def test_join_does_not_wait_for_a_branch_that_can_no_longer_arrive(world):
    """Branche abandonnée (Fin d'une autre branche) ou jamais prise : la jonction ne l'attend pas indéfiniment."""
    from mam.workflows.engine import _release_joins
    client, Session, h, ids = world
    g = graph_body(ids, [node("a", "log", message="a"), node("b", "wait", seconds=600), node("j", "log", message="j")],
                   [link("t", "a"), link("t", "b"), link("a", "j"), link("b", "j")])
    client.post("/workflows", headers=h["alice"], json=g)
    index(Session, add_asset(Session, ids["rushes"]))
    drain(Session)
    with Session() as s:
        st = {x.node_id: x for x in s.scalars(select(WorkflowStep))}
        assert st["j"].status == "joining"
        st["b"].status = "cancelled"                       # la branche b ne viendra plus
        run = s.get(WorkflowRun, st["j"].run_id)
        _release_joins(s, run)
        s.commit()
    drain(Session)
    with Session() as s:
        assert {x.node_id: x.status for x in s.scalars(select(WorkflowStep))}["j"] == "succeeded"


# --- Lot 2 : recherche enregistrée, lecture / attente de métadonnée, validation, renommage, dossiers, suppression ---

def grant(s, user_id, cap):
    if s.get(UserCapability, (user_id, cap)) is None:
        s.add(UserCapability(user_id=user_id, capability=cap))


def _set_fields(Session, asset_id, **fields):
    with Session() as s:
        a = s.get(Asset, asset_id)
        a.fields = {**(a.fields or {}), **fields}
        s.commit()


def test_saved_search_crud_visibility_and_in_use_protection(world):
    client, _, h, ids = world
    r = client.post("/saved-searches", headers=h["alice"], json={"name": "JT", "params": {"programme": "Journal", "type": "video"}})
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    assert client.post("/saved-searches", headers=h["alice"], json={"name": "JT", "params": {"q": "x"}}).status_code == 409
    assert client.post("/saved-searches", headers=h["alice"], json={"name": "Vide", "params": {}}).status_code == 422
    assert client.post("/saved-searches", headers=h["alice"], json={"name": "X", "params": {"evil": "1"}}).status_code == 422
    assert client.get("/saved-searches", headers=h["bob"]).json() == []                  # personnelle
    client.patch(f"/saved-searches/{sid}", headers=h["alice"], json={"shared": True})
    seen = client.get("/saved-searches", headers=h["bob"]).json()
    assert [s["name"] for s in seen] == ["JT"] and seen[0]["mine"] is False
    assert client.patch(f"/saved-searches/{sid}", headers=h["bob"], json={"name": "pirate"}).status_code == 403
    g = {"name": "Par recherche", "graph": {"nodes": [node("t", "search.match", saved_search_id=sid, tag="jt-fait"),
                                                      node("a", "log", message="ok")], "edges": [link("t", "a")]}}
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    r = client.delete(f"/saved-searches/{sid}", headers=h["alice"])
    assert r.status_code == 409 and "Par recherche" in r.json()["detail"]


def test_search_trigger_tags_asset_and_never_loops(world):
    client, Session, h, ids = world
    sid = client.post("/saved-searches", headers=h["alice"], json={"name": "JT", "params": {"programme": "Journal"}}).json()["id"]
    g = {"name": "Par recherche", "graph": {"nodes": [node("t", "search.match", saved_search_id=sid, tag="JT-traite"),
                                                      node("a", "log", message="{asset.code}")], "edges": [link("t", "a")]}}
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    hit = add_asset(Session, ids["rushes"], "hit", status=AssetStatus.INDEXED)
    pending = add_asset(Session, ids["rushes"], "pas prêt")                       # pas indexé : pas candidat
    other = add_asset(Session, ids["rushes"], "autre", status=AssetStatus.INDEXED)
    hidden = add_asset(Session, ids["secret"], "caché", status=AssetStatus.INDEXED)  # alice ne le lit pas
    for a in (hit, pending, hidden):
        _set_fields(Session, a, programme="journal")                               # casse indifférente
    _set_fields(Session, other, programme="Météo")
    assert engine.poll_saved_searches(Session) == 1
    assert engine.poll_saved_searches(Session) == 0                                # mot-clé posé : plus candidat
    with Session() as s:
        assert s.get(Asset, hit).fields["tags"] == ["JT-traite"]
        assert [r.asset_id for r in s.scalars(select(WorkflowRun))] == [hit]
        assert s.scalars(select(WorkflowRun)).one().triggered_by == "search.match"
    _set_fields(Session, hit, tags=[])                                             # mot-clé retiré : de nouveau candidat
    assert engine.poll_saved_searches(Session) == 1


def test_search_trigger_validation_generates_stable_tag(world):
    client, _, h, ids = world
    sid = client.post("/saved-searches", headers=h["alice"], json={"name": "JT", "params": {"programme": "Journal"}}).json()["id"]
    g = {"name": "Auto", "graph": {"nodes": [node("t", "search.match", saved_search_id=sid), node("a", "log", message="x")],
                                   "edges": [link("t", "a")]}}
    wf = client.post("/workflows", headers=h["alice"], json=g).json()
    tag = wf["graph"]["nodes"][0]["params"]["tag"]
    assert tag.startswith("wf-")
    again = client.patch(f"/workflows/{wf['id']}", headers=h["alice"], json={"graph": wf["graph"]}).json()
    assert again["graph"]["nodes"][0]["params"]["tag"] == tag                       # réenregistrer ne le change pas
    bad = {"name": "Bad", "graph": {"nodes": [node("t", "search.match", saved_search_id=str(uuid.uuid4()), tag="a,b"),
                                              node("a", "log", message="x")], "edges": [link("t", "a")]}}
    locs = {tuple(d["loc"][-1:]) for d in client.post("/workflows", headers=h["alice"], json=bad).json()["detail"]}
    assert {("saved_search_id",), ("tag",)} <= locs


def test_metadata_read_branches_and_wait_resumes_when_written(world):
    client, Session, h, ids = world
    g = graph_body(ids, [node("r", "metadata.read", field="programme", condition="equals", value="journal"),
                         node("y", "log", message="oui"), node("n", "log", message="non"),
                         node("w", "metadata.wait", field="author", condition="not_empty", timeout_hours=0),
                         node("ok", "log", message="auteur {asset.fields.author}")],
                   [link("t", "r"), link("r", "y", "yes"), link("r", "n", "no"), link("y", "w"), link("w", "ok", "ok")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    _set_fields(Session, a, programme="Journal")
    index(Session, a)
    now = datetime.now(timezone.utc)
    drain(Session, now=now)
    with Session() as s:
        st = {x.node_id: x for x in s.scalars(select(WorkflowStep))}
        assert st["r"].output["match"] is True and "n" not in st and st["w"].status == "on_hold"
    drain(Session, now=now + timedelta(seconds=20))                               # toujours vide : reste en pause
    _set_fields(Session, a, author="Léa")
    drain(Session, now=now + timedelta(seconds=40))
    with Session() as s:
        st = {x.node_id: x for x in s.scalars(select(WorkflowStep))}
        assert st["w"].output["_port"] == "ok" and st["ok"].output["message"] == "auteur Léa"
        assert s.scalars(select(WorkflowRun)).one().status == "succeeded"


def test_metadata_wait_times_out(world):
    client, Session, h, ids = world
    g = graph_body(ids, [node("w", "metadata.wait", field="author", condition="not_empty", timeout_hours=1),
                         node("late", "log", message="trop tard")], [link("t", "w"), link("w", "late", "timeout")])
    client.post("/workflows", headers=h["alice"], json=g)
    index(Session, add_asset(Session, ids["rushes"]))
    now = datetime.now(timezone.utc)
    drain(Session, now=now)
    drain(Session, now=now + timedelta(hours=1, seconds=30))
    with Session() as s:
        assert {x.node_id: x.status for x in s.scalars(select(WorkflowStep))}["late"] == "succeeded"


def test_user_approval_lists_waits_and_follows_decision(world):
    client, Session, h, ids = world
    with Session() as s:
        s.add(UserCapability(user_id=ids["bob"], capability="workflows.approve"))
        s.commit()
    g = graph_body(ids, [node("v", "user.approve", message="Diffuser {asset.title} ?"),
                         node("ok", "log", message="validé"), node("ko", "log", message="refusé")],
                   [link("t", "v"), link("v", "ok", "approved"), link("v", "ko", "rejected")])
    client.post("/workflows", headers=h["alice"], json=g)
    index(Session, add_asset(Session, ids["rushes"], "sujet"))
    drain(Session)
    todo = client.get("/workflow-approvals", headers=h["bob"]).json()
    assert len(todo) == 1 and todo[0]["message"] == "Diffuser sujet ?"
    url = f"/workflow-runs/{todo[0]['run_id']}/steps/{todo[0]['step_id']}/decision"
    assert client.post(url, headers=h["alice"], json={"decision": "approved"}).status_code == 403   # pas le droit Valider
    r = client.post(url, headers=h["bob"], json={"decision": "rejected", "comment": "son saturé"})
    assert r.status_code == 200, r.text
    assert client.post(url, headers=h["bob"], json={"decision": "approved"}).status_code == 409     # une seule décision
    assert client.get("/workflow-approvals", headers=h["bob"]).json() == []
    drain(Session)
    with Session() as s:
        st = {x.node_id: x for x in s.scalars(select(WorkflowStep))}
        assert st["v"].output["decided_by"] == "bob@example.org" and st["v"].output["comment"] == "son saturé"
        assert "ok" not in st and st["ko"].status == "succeeded"


def test_rename_with_naming_convention_from_settings(world):
    client, Session, h, ids = world
    with Session() as s:
        grant(s, ids["alice"], "settings.manage")
        s.commit()
    bad = client.put("/settings/naming", headers=h["alice"], json={"items": [{"id": "jt", "name": "JT", "pattern": "{oops}"}]})
    assert bad.status_code == 422
    r = client.put("/settings/naming", headers=h["alice"], json={"items": [
        {"id": "jt", "name": "JT", "pattern": "{asset.fields.programme}_{asset.code}_{asset.ext}"}]})
    assert r.status_code == 200, r.text
    g = graph_body(ids, [node("r", "asset.rename", convention="jt")], [link("t", "r")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"], "brut")
    _set_fields(Session, a, programme="JT20")
    index(Session, a)
    drain(Session)
    with Session() as s:
        asset = s.get(Asset, a)
        assert asset.title == f"JT20_{asset.code}_mp4"
    nope = graph_body(ids, [node("r", "asset.rename", convention="absent")], [link("t", "r")], name="Nope")
    assert client.post("/workflows", headers=h["alice"], json=nope).status_code == 422


def test_folder_move_updates_subtree_and_refuses_into_itself(world):
    client, Session, h, ids = world
    with Session() as s:
        s.scalars(select(FolderGrant).filter_by(folder_id=ids["rushes"], user_id=ids["alice"])).one().role = FolderRole.MANAGER
        s.commit()
    g = graph_body(ids, [node("m", "folder.move", source="media", target_id=str(ids["prets"]))], [link("t", "m")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201, client.post("/workflows", headers=h["alice"], json=g).text
    a = add_asset(Session, ids["jour"])                                              # média dans Rushes/Jour 1
    index(Session, a)
    drain(Session)
    with Session() as s:
        jour, prets = s.get(Folder, ids["jour"]), s.get(Folder, ids["prets"])
        assert jour.parent_id == prets.id and jour.path == f"{prets.path}{jour.id}/"
        assert s.scalars(select(WorkflowRun)).one().status == "succeeded"
    into = graph_body(ids, [node("m", "folder.move", source="fixed", folder_id=str(ids["rushes"]), target_id=str(ids["rushes"]))],
                      [link("t", "m")], name="Soi")
    r = client.post("/workflows", headers=h["alice"], json=into)
    assert r.status_code == 422 and "lui-même" in r.text


def test_delete_brick_modes(world):
    client, Session, h, ids = world
    with Session() as s:
        grant(s, ids["alice"], "assets.delete")
        s.scalars(select(FolderGrant).filter_by(folder_id=ids["rushes"], user_id=ids["alice"])).one().role = FolderRole.MANAGER
        s.commit()
    g = graph_body(ids, [node("d", "asset.delete", mode="asset")], [link("t", "d")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])                                            # original dans le stockage de Theia
    index(Session, a)
    drain(Session)
    with Session() as s:
        run = s.scalars(select(WorkflowRun)).one()
        assert run.status == "failed" and "stockage de Theia" in run.error and s.get(Asset, a) is not None


def test_regenerate_marks_pending_and_enqueues_after_commit(world, monkeypatch):
    client, Session, h, ids = world
    from mam.models import Derivative, DerivativeKind, DerivativeStatus
    with Session() as s:
        grant(s, ids["alice"], "jobs.retry")
        s.commit()
    sent = []

    class Q:
        def enqueue(self, queue, kind, asset_id):
            sent.append((queue, kind, asset_id))
    monkeypatch.setattr("mam.queue.get_queue", lambda: Q())
    g = graph_body(ids, [node("g", "derivatives.regenerate", proxy=True, waveform=True, thumbnail=False)], [link("t", "g")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        s.get(Asset, a).media_metadata = {"detected_kind": "video"}
        s.commit()
    index(Session, a)
    drain(Session)
    assert sorted(k for _, k, _ in sent) == ["proxy", "waveform"]
    with Session() as s:
        d = s.scalar(select(Derivative).where(Derivative.asset_id == a, Derivative.kind == DerivativeKind.PROXY))
        assert d.status == DerivativeStatus.PENDING


# --- Retirer des mots-clés, champ Oui / non, statistiques et métriques ------------------------------------------

def test_tags_remove_brick_lets_search_trigger_fire_again(world):
    client, Session, h, ids = world
    sid = client.post("/saved-searches", headers=h["alice"], json={"name": "JT", "params": {"programme": "Journal"}}).json()["id"]
    g = {"name": "Par recherche", "graph": {"nodes": [node("t", "search.match", saved_search_id=sid, tag="JT-traite"),
                                                      node("a", "log", message="x")], "edges": [link("t", "a")]}}
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    bad = {"name": "Vide", "graph": {"nodes": [node("t", "manual"), node("r", "tags.remove")], "edges": [link("t", "r")]}}
    r = client.post("/workflows", headers=h["alice"], json=bad)
    assert r.status_code == 422 and "anti-boucle" in r.text
    reset = {"name": "Remise à zéro", "graph": {"nodes": [node("t", "manual"), node("r", "tags.remove", tags="À revoir", trigger_tags=True)],
                                                "edges": [link("t", "r")]}}
    wf = client.post("/workflows", headers=h["alice"], json=reset).json()
    hit = add_asset(Session, ids["rushes"], "hit", status=AssetStatus.INDEXED)
    _set_fields(Session, hit, programme="Journal", tags=["garder", "a revoir"])
    assert engine.poll_saved_searches(Session) == 1
    drain(Session)
    assert engine.poll_saved_searches(Session) == 0                                # anti-boucle posé
    assert client.post(f"/workflows/{wf['id']}/runs", headers=h["alice"], json={"asset_id": str(hit)}).status_code == 201
    drain(Session)
    with Session() as s:
        assert s.get(Asset, hit).fields["tags"] == ["garder"]                      # « a revoir » : casse et accents indifférents
        step = s.scalars(select(WorkflowStep).where(WorkflowStep.brick == "tags.remove")).one()
        assert step.status == "succeeded" and set(step.output["removed"]) == {"JT-traite", "a revoir"}
    assert engine.poll_saved_searches(Session) == 1                                # de nouveau candidat


def test_bool_field_values_filters_conditions_and_search_trigger(world):
    from mam.metadata_fields import FieldDef, clean_value
    from mam.models import MetadataField
    client, Session, h, ids = world
    f = FieldDef("pad", "PAD", "bool")
    assert clean_value(f, "oui") is True and clean_value(f, "Non") is False and clean_value(f, False) is False
    with pytest.raises(ValueError):
        clean_value(f, "peut-être")
    assert bricks.condition_holds(True, "equals", "oui") and not bricks.condition_holds(False, "equals", "oui")
    assert bricks.condition_holds(False, "not_empty", "")                         # « non » est une valeur renseignée
    with Session() as s:
        s.add(MetadataField(key="pad", label="PAD", type="bool", position=99))
        s.commit()
    yes = add_asset(Session, ids["rushes"], "prêt", status=AssetStatus.INDEXED)
    no = add_asset(Session, ids["rushes"], "pas prêt", status=AssetStatus.INDEXED)
    add_asset(Session, ids["rushes"], "sans valeur", status=AssetStatus.INDEXED)
    _set_fields(Session, yes, pad=True)
    _set_fields(Session, no, pad=False)
    found = client.get("/assets?field=pad%3Doui", headers=h["alice"]).json()["items"]
    assert [a["title"] for a in found] == ["prêt"]
    unchecked = sorted(a["title"] for a in client.get("/assets?field=pad%3Dnon", headers=h["alice"]).json()["items"])
    assert unchecked == ["pas prêt", "sans valeur"]                                # « non » = pas coché
    from mam.search.query import SearchParams, build_es_query
    es = build_es_query(SearchParams(fields=(("pad", "bool", "false"),)), None)
    assert {"bool": {"must_not": {"term": {"meta_kv": "pad=true"}}}} in es["query"]["bool"]["filter"]
    from mam.search.saved import to_search_params
    with Session() as s:
        assert to_search_params(s, {"field": "pad=Non"}).fields == (("pad", "bool", "false"),)
        both = to_search_params(s, {"field": "pad=oui", "bools": "pad=non"})       # filtres Oui / non dédiés
        assert both.fields == (("pad", "bool", "true"), ("pad", "bool", "false"))
    bad = client.post("/saved-searches", headers=h["alice"], json={"name": "X", "params": {"bools": "pad=peut-etre"}})
    assert bad.status_code == 422
    ok = client.post("/saved-searches", headers=h["alice"], json={"name": "PAD non", "params": {"bools": "pad=non"}})
    assert ok.status_code == 201 and ok.json()["params"]["bools"] == "pad=non"
    assert client.get("/assets?field=pad%3Dbof", headers=h["alice"]).status_code == 422
    sid = client.post("/saved-searches", headers=h["alice"], json={"name": "PAD", "params": {"field": "pad=oui"}}).json()["id"]
    g = {"name": "PAD prêt", "graph": {"nodes": [node("t", "search.match", saved_search_id=sid, tag="pad-fait"),
                                                 node("a", "metadata.read", field="pad", condition="equals", value="oui")],
                                       "edges": [link("t", "a")]}}
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    assert engine.poll_saved_searches(Session) == 1
    drain(Session)
    with Session() as s:
        run = s.scalars(select(WorkflowRun)).one()
        assert run.asset_id == yes and run.status == "succeeded"
        assert s.scalars(select(WorkflowStep).where(WorkflowStep.brick == "metadata.read")).one().output["_port"] == "yes"
    body_ok = client.put(f"/assets/{no}/fields", headers=h["alice"], json={"fields": {"pad": True}})
    assert body_ok.status_code == 200 and body_ok.json()["fields"]["pad"] is True


def test_workflow_stats_and_state_metrics(world):
    import fakeredis
    from prometheus_client import CollectorRegistry
    from mam import metrics
    client, Session, h, ids = world
    client.post("/workflows", headers=h["alice"], json=body(ids, steps=[{"brick": "wait", "params": {"seconds": 60}}]))
    for i in range(2):
        index(Session, add_asset(Session, ids["rushes"], title=f"r{i}"))
    drain(Session)
    st = client.get("/workflows/stats", headers=h["bob"]).json()
    assert st["runs"]["running"] == 2 and st["on_hold"] == 2 and st["workflows_enabled"] == 1
    assert st["busy_bricks"] == [{"brick": "wait", "label": "Attendre", "count": 2}] and st["media_jobs"] == {"pending": 0, "processing": 0}
    assert client.get("/workflows/stats", headers=h["carol"]).status_code == 403
    reg = CollectorRegistry()
    reg.register(metrics.StateCollector(Session, fakeredis.FakeRedis(decode_responses=True), ttl=0))
    samples = {(s.name, tuple(sorted(s.labels.items()))): s.value for fam in reg.collect() for s in fam.samples}
    assert samples[("mam_workflow_runs", (("status", "running"),))] == 2
    assert samples[("mam_workflow_steps_active", (("brick", "wait"), ("state", "on_hold")))] == 2
    assert samples[("mam_workflows", (("state", "enabled"),))] == 1
    assert ("mam_workflow_oldest_ready_seconds", ()) in samples


def test_failed_jobs_can_be_deleted_one_by_one_or_all_at_once(world):
    client, Session, h, ids = world
    wf = client.post("/workflows", headers=h["alice"], json=body(ids, steps=[
        {"brick": "metadata.set", "params": {"fields": {"programme": "JT"}}}, {"brick": "wait", "params": {"seconds": 600}}])).json()
    for i in range(3):
        index(Session, add_asset(Session, ids["rushes"], title=f"r{i}"))
    drain(Session)
    with Session() as s:                                     # deux exécutions en échec, une encore en cours
        rs = list(s.scalars(select(WorkflowRun).order_by(WorkflowRun.created_at)))
        for r in rs[:2]:
            r.status, r.error = "failed", "brique en échec"
        s.commit()
        failed, alive = [r.id for r in rs[:2]], rs[2].id
    assert client.delete(f"/workflow-runs/{alive}", headers=h["alice"]).status_code == 409   # seulement en échec
    assert client.delete(f"/workflow-runs/{failed[0]}", headers=h["bob"]).status_code == 403
    assert client.delete(f"/workflow-runs/{failed[0]}", headers=h["alice"]).status_code == 204
    with Session() as s:
        assert s.get(WorkflowRun, failed[0]) is None
        assert not s.scalars(select(WorkflowStep).where(WorkflowStep.run_id == failed[0])).all()
    assert client.delete(f"/workflow-runs/{failed[0]}", headers=h["alice"]).status_code == 404
    r = client.post("/workflow-runs/delete-failed", headers=h["alice"], json={"workflow_id": wf["id"]})
    assert r.status_code == 200 and r.json() == {"deleted": 1}
    with Session() as s:
        assert [x.id for x in s.scalars(select(WorkflowRun))] == [alive]
    assert client.post("/workflow-runs/delete-failed", headers=h["alice"], json={}).json() == {"deleted": 0}


def test_cancelled_jobs_can_be_deleted_without_touching_the_others(world):
    client, Session, h, ids = world
    client.post("/workflows", headers=h["alice"], json=body(ids, steps=[{"brick": "wait", "params": {"seconds": 600}}]))
    for i in range(4):
        index(Session, add_asset(Session, ids["rushes"], title=f"r{i}"))
    drain(Session)
    with Session() as s:
        rs = [r.id for r in s.scalars(select(WorkflowRun).order_by(WorkflowRun.created_at))]
        s.get(WorkflowRun, rs[3]).status = "failed"
        s.commit()
    for rid in rs[:2]:
        assert client.post(f"/workflow-runs/{rid}/cancel", headers=h["alice"]).status_code == 200
    assert client.delete(f"/workflow-runs/{rs[0]}", headers=h["bob"]).status_code == 403
    assert client.delete(f"/workflow-runs/{rs[0]}", headers=h["alice"]).status_code == 204
    url = "/workflow-runs/delete-failed"
    assert client.post(url, headers=h["alice"], json={"status": "running"}).status_code == 422
    assert client.post(url, headers=h["alice"], json={"status": "cancelled"}).json() == {"deleted": 1}
    with Session() as s:
        assert {r.id for r in s.scalars(select(WorkflowRun))} == set(rs[2:])
        assert not s.scalars(select(WorkflowStep).where(WorkflowStep.run_id.in_(rs[:2]))).all()


def test_regenerate_waits_for_the_indexing_instead_of_failing(world, monkeypatch):
    """Indexer en retard : « Relancer proxy » attend (« en attente ») que le média soit indexé, puis agit ; indexation
    en échec : échec clair."""
    client, Session, h, ids = world
    with Session() as s:
        grant(s, ids["alice"], "jobs.retry")
        s.commit()
    sent = []

    class Q:
        def enqueue(self, queue, kind, asset_id):
            sent.append(kind)
    monkeypatch.setattr("mam.queue.get_queue", lambda: Q())
    wf = client.post("/workflows", headers=h["alice"], json={"name": "Regen", "graph": {
        "nodes": [node("t", "manual"), node("g", "derivatives.regenerate", proxy=True)], "edges": [link("t", "g")]}}).json()
    a = add_asset(Session, ids["rushes"], "pas indexé", status=AssetStatus.PROCESSING)
    with Session() as s:
        s.get(Asset, a).media_metadata = {"detected_kind": "video"}
        s.commit()
    assert client.post(f"/workflows/{wf['id']}/runs", headers=h["alice"], json={"asset_id": str(a)}).status_code == 201
    drain(Session)
    run = runs(Session)[0]
    with Session() as s:
        st = s.scalars(select(WorkflowStep).where(WorkflowStep.run_id == run.id, WorkflowStep.node_id == "g")).one()
        assert st.status == "running" and st.output["waiting"] and "indexation" in st.output["detail"] and not sent
        s.get(Asset, a).status = AssetStatus.INDEXED
        s.commit()
    drain(Session, now=datetime.now(timezone.utc) + timedelta(minutes=1))
    assert runs(Session)[0].status == "succeeded" and sent == ["proxy"]
    b = add_asset(Session, ids["rushes"], "indexation ratée", status=AssetStatus.FAILED)
    client.post(f"/workflows/{wf['id']}/runs", headers=h["alice"], json={"asset_id": str(b)})
    drain(Session)
    with Session() as s:
        failed = s.scalars(select(WorkflowRun).where(WorkflowRun.asset_id == b)).one()
        assert failed.status == "failed" and "indexation du média a échoué" in failed.error


# --- Déclencheur « Planifié » -------------------------------------------------------------------------------------------

def _scheduled(client, h, ids, **params):
    g = {"name": f"Planifié {uuid.uuid4().hex[:6]}",
         "graph": {"nodes": [node("t", "schedule.interval", **params), node("a", "log", message="tic")],
                   "edges": [link("t", "a")]}}
    r = client.post("/workflows", headers=h["alice"], json=g)
    return r


def test_schedule_trigger_runs_once_per_slot_without_media(world):
    client, Session, h, ids = world
    r = _scheduled(client, h, ids, every=10, unit="minutes")
    assert r.status_code == 201, r.text
    wf_id = uuid.UUID(r.json()["id"])
    with Session() as s:                                  # enregistré à 9 h : échéances de 10 h dues
        s.get(Workflow, wf_id).updated_at = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
        s.commit()
    t0 = datetime(2026, 12, 21, 10, 3, tzinfo=timezone.utc)
    assert engine.poll_schedules(Session, now=t0) == 1
    assert engine.poll_schedules(Session, now=t0 + timedelta(minutes=5)) == 0      # même échéance (10 h 00)
    assert engine.poll_schedules(Session, now=t0 + timedelta(minutes=8)) == 1      # 10 h 10
    with Session() as s:
        made = s.scalars(select(WorkflowRun).where(WorkflowRun.workflow_id == wf_id)).all()
        assert len(made) == 2 and all(r.asset_id is None and r.triggered_by == "schedule.interval" for r in made)
    drain(Session)
    with Session() as s:
        assert {r.status for r in s.scalars(select(WorkflowRun).where(WorkflowRun.workflow_id == wf_id))} == {"succeeded"}


def test_schedule_trigger_waits_for_the_first_slot_after_saving(world):
    client, Session, h, ids = world
    wf_id = uuid.UUID(_scheduled(client, h, ids, every=1, unit="hours").json()["id"])
    with Session() as s:
        s.get(Workflow, wf_id).updated_at = datetime(2026, 12, 21, 10, 20, tzinfo=timezone.utc)
        s.commit()
    assert engine.poll_schedules(Session, now=datetime(2026, 12, 21, 10, 40, tzinfo=timezone.utc)) == 0
    assert engine.poll_schedules(Session, now=datetime(2026, 12, 21, 11, 0, 30, tzinfo=timezone.utc)) == 1


def test_schedule_trigger_on_folder_runs_on_each_ready_readable_media(world):
    client, Session, h, ids = world
    ready = add_asset(Session, ids["rushes"], "prêt", status=AssetStatus.INDEXED)
    add_asset(Session, ids["rushes"], "pas prêt")
    add_asset(Session, ids["rushes"], "son", mime="audio/wav", status=AssetStatus.INDEXED)
    r = _scheduled(client, h, ids, every=1, unit="days", target="folder", folder_id=str(ids["rushes"]), media_kind="video")
    assert r.status_code == 201, r.text
    wf_id = uuid.UUID(r.json()["id"])
    with Session() as s:
        s.get(Workflow, wf_id).updated_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
        s.commit()
    now = datetime(2026, 12, 21, 1, 0, tzinfo=timezone.utc)
    assert engine.poll_schedules(Session, now=now) == 1
    assert engine.poll_schedules(Session, now=now + timedelta(hours=2)) == 0
    with Session() as s:
        assert [r.asset_id for r in s.scalars(select(WorkflowRun).where(WorkflowRun.workflow_id == wf_id))] == [ready]


def test_schedule_trigger_validation(world):
    client, _, h, ids = world
    for params, loc in (({"every": 5, "unit": "minutes"}, "every"), ({"every": 31, "unit": "days"}, "every"),
                        ({"every": 1, "unit": "semaines"}, "unit"), ({"every": 1, "target": "folder"}, "folder_id")):
        r = _scheduled(client, h, ids, **params)
        assert r.status_code == 422 and loc in {d["loc"][-1] for d in r.json()["detail"]}, (params, r.text)
    # sans média : une brique qui agit sur un média est refusée
    g = {"name": "Sans média", "graph": {"nodes": [node("t", "schedule.interval", every=1, unit="hours"),
                                                   node("m", "metadata.set", fields={"programme": "x"})],
                                         "edges": [link("t", "m")]}}
    r = client.post("/workflows", headers=h["alice"], json=g)
    assert r.status_code == 422 and "sans média" in r.text


def test_run_list_query_count_does_not_grow(world):
    """Liste des exécutions : nombre de requêtes constant, quel que soit le nombre de lignes."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    client, Session, h, ids = world
    wf = client.post("/workflows", headers=h["alice"], json=body(ids)).json()
    queries = []
    listener = lambda conn, cur, statement, *rest: queries.append(statement)  # noqa: E731

    def cost(runs):
        for _ in range(runs):
            a = add_asset(Session, ids["rushes"], status=AssetStatus.INDEXED)
            assert client.post(f"/workflows/{wf['id']}/runs", headers=h["alice"], json={"asset_id": str(a)}).status_code < 300
        client.get("/workflow-runs", headers=h["alice"])
        queries.clear()
        event.listen(Engine, "before_cursor_execute", listener)
        try:
            r = client.get("/workflow-runs", headers=h["alice"]).json()
        finally:
            event.remove(Engine, "before_cursor_execute", listener)
        assert all(i["asset_code"] and i["current"] for i in r["items"])
        return len(r["items"]), len(queries)
    (few, before), (many, after) = cost(2), cost(12)
    assert many == few + 12 and after == before


def test_workflow_list_order_is_shared_and_changes_nothing_else(world):
    client, Session, h, ids = world
    made = {n: client.post("/workflows", headers=h["alice"], json=body(ids, name=n)).json() for n in ("Bravo", "alpha", "Charlie")}
    names = lambda who="alice": [w["name"] for w in client.get("/workflows", headers=h[who]).json()]
    assert names() == ["alpha", "Bravo", "Charlie"]                          # par nom tant que rien n'est choisi
    order = [made["Charlie"]["id"], str(uuid.uuid4()), made["alpha"]["id"], made["Bravo"]["id"]]
    assert client.put("/workflows/order", headers=h["bob"], json={"ids": order}).status_code == 403
    assert client.put("/workflows/order", headers=h["alice"], json={"ids": order}).status_code == 204
    assert names() == names("bob") == ["Charlie", "alpha", "Bravo"]
    now = {w["name"]: w for w in client.get("/workflows", headers=h["alice"]).json()}
    assert all(now[n]["version"] == made[n]["version"] and now[n]["updated_at"] == made[n]["updated_at"] for n in made)
    assert client.post("/workflows", headers=h["alice"], json=body(ids, name="Aaa")).status_code == 201
    assert names() == ["Charlie", "alpha", "Bravo", "Aaa"]                   # nouveau : à la fin
    assert client.put("/workflows/order", headers=h["alice"], json={"ids": [made["Bravo"]["id"]]}).status_code == 204
    assert names() == ["Bravo", "Charlie", "alpha", "Aaa"]                   # absents de la demande : gardés après


def test_every_brick_is_placed_in_a_palette_section():
    """Palette de l'éditeur : chaque brique rangée une seule fois (bricks.PALETTE), dans l'ordre des sections."""
    placed = [k for keys in bricks.PALETTE.values() for k in keys]
    known = set(bricks.TRIGGERS) | set(bricks.ACTIONS)
    assert len(placed) == len(set(placed)) and set(placed) == known
    assert [b["key"] for b in bricks.catalog()] == placed
    assert set(bricks.PALETTE["Déclencheurs"]) == set(bricks.TRIGGERS)
    assert set(bricks.ACTIONS) >= bricks.ADVANCED == {b["key"] for b in bricks.catalog() if b["advanced"]}
    css = (Path(__file__).resolve().parent.parent / "mam/ui/static/css/app.css").read_text()
    assert all(f".wf-tone-{i} " in css for i in range(len(bricks.CATEGORIES)))


def test_run_list_matches_the_run_page(world):
    """Liste des jobs : étapes finies comptées par la base, graphe lu pour les seuls jobs en cours ; mêmes valeurs que la fiche du job."""
    client, Session, h, ids = world
    wf = client.post("/workflows", headers=h["alice"], json=body(ids)).json()
    runs = [client.post(f"/workflows/{wf['id']}/runs", headers=h["alice"], json={"asset_id": str(add_asset(Session, ids["rushes"]))}).json()["id"] for _ in range(3)]
    with Session() as s:
        now = datetime.now(timezone.utc)
        for n, status in ((0, "running"), (1, "succeeded")):
            run = s.get(WorkflowRun, uuid.UUID(runs[n]))
            run.status = status
            first = s.scalars(select(WorkflowStep).where(WorkflowStep.run_id == run.id)).first()
            first.status, first.finished_at = "succeeded", now
        s.commit()
    listed = client.get("/workflow-runs", headers=h["alice"]).json()
    assert listed["total"] == 3 and {r["id"] for r in listed["items"]} == set(runs)
    for item in listed["items"]:
        assert item == {**client.get(f"/workflow-runs/{item['id']}", headers=h["alice"]).json(), "steps": None}
    assert [client.get(f"/workflow-runs?status={s}", headers=h["alice"]).json()["total"] for s in ("running", "succeeded", "failed")] == [2, 1, 0]


def test_run_only_capability(world):
    """« Lancer » sans « Gérer » : workflows actifs seulement, sur un média lisible ; ni modification, ni annulation."""
    client, Session, h, ids = world
    wf = client.post("/workflows", headers=h["alice"], json=body(ids)).json()
    a, hidden = add_asset(Session, ids["rushes"]), add_asset(Session, ids["secret"])
    url = f"/workflows/{wf['id']}"
    start = lambda who, asset: client.post(f"{url}/runs", headers=h[who], json={"asset_id": str(asset)}).status_code   # noqa: E731
    assert start("bob", a) == 403                                        # « Voir » ne suffit pas
    assert client.get("/workflows", headers=h["carol"]).status_code == 403
    with Session() as s:
        carol = s.scalar(select(User).where(User.email == "carol@example.org"))
        s.add_all([UserCapability(user_id=ids["bob"], capability="workflows.run"), UserCapability(user_id=carol.id, capability="workflows.run")])
        s.commit()
    assert client.get("/workflows", headers=h["carol"]).status_code == 200    # la liste, pour choisir
    assert start("carol", a) == 404                                      # média non lisible
    if not wf["enabled"]:
        assert start("bob", a) == 409
        assert client.patch(url, headers=h["alice"], json={"enabled": True}).status_code == 200
    assert start("bob", a) == 201 and start("bob", hidden) == 404
    run = client.get("/workflow-runs", headers=h["bob"]).json()["items"][0]
    assert client.post(f"/workflow-runs/{run['id']}/cancel", headers=h["bob"]).status_code == 403
    assert client.patch(url, headers=h["bob"], json={"enabled": False}).status_code == 403
    assert client.patch(url, headers=h["alice"], json={"enabled": False}).status_code == 200
    assert start("bob", a) == 409 and start("alice", a) == 201


def test_editing_projects_never_enter_a_workflow(world):
    """Projet de montage : refusé au lancement (API, sous-workflow), ignoré par « Média prêt », la recherche et le planifié."""
    from mam.workflows.bricks import BrickError
    client, Session, h, ids = world
    ready = client.post("/workflows", headers=h["alice"], json=body(ids)).json()["id"]
    sid = client.post("/saved-searches", headers=h["alice"], json={"name": "JT", "params": {"programme": "Journal"}}).json()["id"]
    g = {"name": "Par recherche", "graph": {"nodes": [node("t", "search.match", saved_search_id=sid, tag="vu"), node("a", "log", message="x")],
                                            "edges": [link("t", "a")]}}
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    daily = uuid.UUID(_scheduled(client, h, ids, every=1, unit="days", target="folder", folder_id=str(ids["rushes"])).json()["id"])
    projects = [add_asset(Session, ids["rushes"], t, status=AssetStatus.INDEXED) for t in ("a", "b", "c", "d")]
    with Session() as s:
        s.get(Workflow, daily).updated_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
        for pid, name in zip(projects, ("film.prproj", "titre.AEP", "titre.aepx", "film.drp")):
            s.get(Asset, pid).filename = name
        s.commit()
    for pid in projects:
        _set_fields(Session, pid, programme="Journal")
        r = client.post(f"/workflows/{ready}/runs", headers=h["alice"], json={"asset_id": str(pid)})
        assert r.status_code == 422 and "ni « Send to » ni workflow" in r.json()["detail"]
    with Session() as s:
        for pid in projects:
            assert engine.on_asset_ready(s, s.get(Asset, pid)) == 0
        with pytest.raises(BrickError):
            engine.create_run(s, s.get(Workflow, uuid.UUID(ready)), s.get(Asset, projects[0]), "x", "workflow.call")
    assert engine.poll_saved_searches(Session) == 0
    assert engine.poll_schedules(Session, now=datetime(2026, 12, 21, 1, 0, tzinfo=timezone.utc)) == 0
    with Session() as s:
        assert s.scalars(select(WorkflowRun)).all() == [] and "tags" not in s.get(Asset, projects[0]).fields
