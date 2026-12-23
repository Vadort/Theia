"""Anti-boucle (mam.workflows.loops) : un média qui repasse plus de N fois dans le même workflow en M minutes est arrêté."""
import os
import uuid
from datetime import timedelta

from sqlalchemy import select, update

from mam.models import AppSetting, Asset, AssetStatus, WorkflowRun, WorkflowWatchFile
from mam.workflows import engine, loops
from tests.test_workflow_media import add_storage, media_world, work  # noqa: F401
from tests.test_workflow_triggers import Clock, _path, _watch, _webhook, _write, secret_key  # noqa: F401
from tests.test_workflows import add_asset, body, drain, node, world  # noqa: F401


def _settings(Session, **values):
    with Session() as s:
        s.merge(AppSetting(key=loops.SETTING_KEY, value={**loops.DEFAULTS, **values}))
        s.commit()


def _runs(Session, wf_id):
    with Session() as s:
        return list(s.scalars(select(WorkflowRun).where(WorkflowRun.workflow_id == uuid.UUID(wf_id)).order_by(WorkflowRun.created_at)))


def _age(Session, minutes):
    with Session() as s:
        s.execute(update(WorkflowRun).values(created_at=engine.utcnow() - timedelta(minutes=minutes)))
        s.commit()


def test_webhook_loop_is_stopped_once_then_resumes(world):
    client, Session, h, ids = world
    wf = _webhook(client, h, ids, per_minute=100)
    path, asset, other = _path(wf["webhook_url"]), str(add_asset(Session, ids["rushes"])), str(add_asset(Session, ids["rushes"], "autre"))
    call = lambda a: client.post(path, json={"asset_id": a}).status_code
    assert [call(asset) for _ in range(8)] == [202] * 5 + [429] * 3
    assert call(other) == 202                                              # seul le média qui boucle est arrêté
    assert [client.post(path, json={}).status_code for _ in range(7)] == [202] * 7       # sans média : rien à compter
    failed = [r for r in _runs(Session, wf["id"]) if r.status == "failed"]
    assert len(failed) == 1 and failed[0].error == "boucle détectée : déjà 5 passages dans ce workflow en 5 min"   # signalé une fois
    drain(Session)
    r = client.post(f"/workflow-runs/{failed[0].id}/retry", headers=h["alice"])          # une personne peut le relancer
    assert r.status_code == 200, r.text
    drain(Session)
    assert next(x for x in _runs(Session, wf["id"]) if x.id == failed[0].id).status == "succeeded"
    _age(Session, 6)
    assert call(asset) == 202


def test_limits_come_from_settings(world):
    client, Session, h, ids = world
    wf = _webhook(client, h, ids, per_minute=100)
    path, asset = _path(wf["webhook_url"]), str(add_asset(Session, ids["rushes"]))
    call = lambda: client.post(path, json={"asset_id": asset}).status_code
    _settings(Session, max_runs=2, minutes=60)
    assert [call() for _ in range(3)] == [202, 202, 429]
    _age(Session, 30)
    assert call() == 429
    _settings(Session, enabled=False, max_runs=2)
    assert [call() for _ in range(10)] == [202] * 10


def test_settings_api(world):
    client, Session, h, ids = world
    assert client.get("/settings/workflow-loops", headers=h["alice"]).status_code == 403
    with Session() as s:
        from mam.models import User
        s.get(User, ids["alice"]).is_admin = True
        s.commit()
    assert client.get("/settings/workflow-loops", headers=h["alice"]).json() == {"enabled": True, "max_runs": 5, "minutes": 5}
    new = {"enabled": True, "max_runs": 10, "minutes": 30}
    assert client.put("/settings/workflow-loops", headers=h["alice"], json=new).json() == new
    assert client.get("/settings/workflow-loops", headers=h["alice"]).json() == new
    for bad in ({"max_runs": 0}, {"minutes": 0}, {"minutes": 1441}):
        assert client.put("/settings/workflow-loops", headers=h["alice"], json={**new, **bad}).status_code == 422


def test_manual_runs_are_not_counted(world):
    client, Session, h, ids = world
    wf, asset = _webhook(client, h, ids), str(add_asset(Session, ids["rushes"]))
    assert [client.post(f"/workflows/{wf['id']}/runs", headers=h["alice"], json={"asset_id": asset}).status_code for _ in range(8)] == [201] * 8
    assert client.post(_path(wf["webhook_url"]), json={"asset_id": asset}).status_code == 202


def _ready(Session, asset_id):
    with Session() as s:
        a = s.get(Asset, asset_id)
        a.status = AssetStatus.INDEXED
        engine.on_asset_ready(s, a)
        s.commit()


def test_workflow_creating_media_that_restart_it(media_world):
    """« Média prêt » + copie dans le même dossier : chaque copie relance le workflow, sur un média toujours nouveau."""
    client, Session, h, ids, _storage, _base, runner, _queued, _tmp = media_world
    r = client.post("/workflows", headers=h["alice"], json=body(ids, [{"brick": "asset.link", "params": {"target": "media"}}]))
    assert r.status_code == 201, r.text
    done, current = set(), add_asset(Session, ids["rushes"])
    for n in range(20):
        _ready(Session, current)
        done.add(current)
        _age(Session, 60)                                                  # même très lente, cette boucle est reconnue
        work(Session, runner())
        with Session() as s:
            new = s.scalar(select(Asset.id).where(Asset.origin_id == current))
        if new is None:
            break
        current = new
    runs = _runs(Session, r.json()["id"])
    assert n == 5 and [x.status for x in runs].count("succeeded") == 5, [(x.status, x.error) for x in runs]
    assert "crée des médias qui le relancent" in next(x for x in runs if x.status == "failed").error


def test_many_media_from_one_original_are_not_a_loop(world):
    client, Session, h, ids = world
    r = client.post("/workflows", headers=h["alice"], json=body(ids, [{"brick": "log", "params": {"message": "ok"}}]))
    assert r.status_code == 201, r.text
    original = add_asset(Session, ids["rushes"])
    _ready(Session, original)
    for n in range(12):
        clip = add_asset(Session, ids["rushes"], f"extrait {n}")
        with Session() as s:
            s.get(Asset, clip).origin_id = original
            s.commit()
        _ready(Session, clip)
    drain(Session)
    assert [x.status for x in _runs(Session, r.json()["id"])] == ["succeeded"] * 13


def test_watch_folder_file_rewritten_forever(media_world):
    from mam.workflows.triggers import WatchFolders
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    nas = add_storage(Session, ids, tmp_path, folder="rushes")
    r = _watch(client, h, ids, nas, target="object", folder_id=str(ids["prets"]), extensions="mp4")
    assert r.status_code == 201, r.text
    wf_id, clock, imported = uuid.UUID(r.json()["id"]), Clock(), []
    watch = WatchFolders(runner(), clock=clock)
    for n in range(7):
        path = _write(tmp_path, nas, "entrees/sujet.mp4", b"X" * (100 + n))
        os.utime(path, (1000 + n, 1000 + n))
        watch.poll_workflow(wf_id)
        clock.advance(31)
        imported.append(watch.poll_workflow(wf_id))
    assert imported == [1] * 5 + [0] * 2
    clock.advance(3600)
    assert watch.poll_workflow(wf_id) == 0                                 # pas réessayé tant que le fichier ne change pas
    with Session() as s:
        row = s.scalars(select(WorkflowWatchFile)).one()
        assert row.state == "failed" and row.error.startswith("boucle détectée")
