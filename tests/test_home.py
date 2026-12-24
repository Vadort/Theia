"""Accueil : « Reprendre » (médias ouverts, position), traitements en cours, compteurs et dépôts, selon les droits."""
from datetime import timedelta

from sqlalchemy import select

from mam.api import home_routes
from mam.auth import utcnow
from mam.models import (Asset, AssetView, Derivative, DerivativeKind, DerivativeStatus, FolderGrant, SendJob, Storage, User,
                        WorkflowMediaJob)
from tests.test_workflows import add_asset, world  # noqa: F401  (fixture)


def home(client, head, **params):
    r = client.get("/home", headers=head, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def duration(Session, asset_id, seconds):
    with Session() as s:
        s.get(Asset, asset_id).duration_seconds = seconds
        s.commit()


def test_resume_keeps_the_position_of_each_person(world):
    client, Session, heads, ids = world
    a, b = add_asset(Session, ids["rushes"], "a"), add_asset(Session, ids["rushes"], "b")
    for x in (a, b):
        duration(Session, x, 100)
    assert home(client, heads["alice"])["resume"] == []
    assert client.put(f"/assets/{a}/view", headers=heads["alice"], json={"position_seconds": 42.5}).status_code == 204
    assert client.put(f"/assets/{b}/view", headers=heads["alice"], json={}).status_code == 204
    assert client.put(f"/assets/{a}/view", headers=heads["alice"], json={}).status_code == 204     # rouvert : position gardée
    assert [(r["title"], r["position_seconds"]) for r in home(client, heads["alice"])["resume"]] == [("a", 42.5), ("b", None)]
    assert home(client, heads["bob"])["resume"] == []                                            # personnel
    client.put(f"/assets/{a}/view", headers=heads["alice"], json={"position_seconds": 97})       # presque fini : vu
    assert home(client, heads["alice"])["resume"][0]["position_seconds"] is None
    assert client.put(f"/assets/{a}/view", headers=heads["alice"], json={"position_seconds": -1}).status_code == 422


def test_view_needs_read_access_and_disappears_with_it(world):
    client, Session, heads, ids = world
    a = add_asset(Session, ids["rushes"])
    assert client.put(f"/assets/{a}/view", headers=heads["carol"], json={}).status_code == 404
    assert client.put(f"/assets/{a}/view", json={}).status_code == 401
    client.put(f"/assets/{a}/view", headers=heads["bob"], json={})
    assert len(home(client, heads["bob"])["resume"]) == 1
    from mam.models import RightsVersion
    with Session() as s:
        s.delete(s.scalars(select(FolderGrant).where(FolderGrant.user_id == ids["bob"])).one())
        s.get(RightsVersion, 1).version += 1
        s.commit()
    assert home(client, heads["bob"])["resume"] == []


def test_old_views_are_forgotten(world, monkeypatch):
    client, Session, heads, ids = world
    monkeypatch.setattr(home_routes, "KEEP", 2)
    for i in range(4):
        client.put(f"/assets/{add_asset(Session, ids['rushes'], f'm{i}')}/view", headers=heads["alice"], json={})
    with Session() as s:
        assert s.query(AssetView).count() == 2
    assert [r["title"] for r in home(client, heads["alice"])["resume"]] == ["m3", "m2"]


def test_deleted_account_leaves_no_view(world):
    client, Session, heads, ids = world
    client.put(f"/assets/{add_asset(Session, ids['rushes'])}/view", headers=heads["bob"], json={})
    with Session() as s:
        s.get(User, ids["alice"]).is_admin = True
        s.commit()
    assert client.delete(f"/users/{ids['bob']}", headers=heads["alice"]).status_code == 204
    with Session() as s:
        assert s.query(AssetView).count() == 0


def test_running_counts_and_deposits_follow_the_rights(world):
    client, Session, heads, ids = world
    a, hidden = add_asset(Session, ids["rushes"], "vu"), add_asset(Session, ids["secret"], "caché")
    with Session() as s:
        st = Storage(name="Playout", protocol="smb", host="h", share="s", options={}, folder_id=ids["prets"])
        s.add(st)
        s.flush()
        for i, x in enumerate((a, hidden)):
            s.add_all([
                Derivative(asset_id=x, kind=DerivativeKind.PROXY, status=DerivativeStatus.PROCESSING, format="mp4", storage_key=f"p{i}", progress=40),
                Derivative(asset_id=x, kind=DerivativeKind.WAVEFORM, status=DerivativeStatus.PROCESSING, format="json", storage_key=f"w{i}", waiting=True),
                Derivative(asset_id=x, kind=DerivativeKind.THUMBNAIL, status=DerivativeStatus.READY, format="jpeg", storage_key=f"t{i}"),
                SendJob(asset_id=x, storage_id=st.id, filename="f.mxf", status="processing", progress=70),
                SendJob(asset_id=x, storage_id=st.id, filename="g.mxf", status="failed"),
                WorkflowMediaJob(asset_id=x, kind="transcode", params={}, status="processing")])
        s.get(Asset, a).size_bytes = 1000
        old = Asset(title="vieux", filename="v.mp4", mime_type="video/mp4", size_bytes=5, storage_key="o/v", folder_id=ids["rushes"],
                    created_at=utcnow() - timedelta(days=30))
        s.add(old)
        s.commit()
    d = home(client, heads["bob"])
    assert [(r["kind"], r["label"], r["title"], r["progress"], r["waiting"]) for r in d["running"]] == [
        ("send", "Playout", "vu", 70, False), ("proxy", None, "vu", 40, False), ("workflow", None, "vu", None, False),
        ("waveform", None, "vu", None, True)]
    assert (d["failed"], d["processing"], d["pending"], d["done_today"]) == (1, 4, 0, 1)
    assert [x["count"] for x in d["deposits"]] == [0, 0, 0, 0, 0, 0, 1] and d["deposits"][-1]["size_bytes"] == 1000
    empty = home(client, heads["carol"])
    assert empty["running"] == [] and empty["processing"] == 0 and sum(x["count"] for x in empty["deposits"]) == 0


def test_days_are_those_of_the_browser(world, monkeypatch):
    from datetime import datetime, timezone
    client, Session, heads, ids = world
    monkeypatch.setattr(home_routes, "utcnow", lambda: datetime(2026, 12, 24, 23, 30, tzinfo=timezone.utc))
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        s.get(Asset, a).created_at = datetime(2026, 12, 24, 22, 30, tzinfo=timezone.utc)
        s.commit()
    assert [x["count"] for x in home(client, heads["bob"])["deposits"]][-2:] == [0, 1]
    # À Paris, il est 0 h 30 le 25 : ce dépôt date d'hier, 23 h 30.
    assert [x["count"] for x in home(client, heads["bob"], tz=-60)["deposits"]][-2:] == [1, 0]
    assert client.get("/home", headers=heads["bob"], params={"tz": 5000}).status_code == 422


def test_runs_of_one_media_and_of_its_subclip(world):
    """Onglet « Workflows » de la fiche : les jobs du média ; pour un subclip, aussi ceux lancés depuis son média d'origine."""
    from mam.models import Subclip, Workflow, WorkflowRun
    client, Session, heads, ids = world
    parent, other, child = (add_asset(Session, ids["rushes"], t) for t in ("parent", "autre", "extrait"))
    hidden = add_asset(Session, ids["secret"], "caché")
    with Session() as s:
        clip = Subclip(asset_id=parent, title="extrait", tc_in=1, tc_out=2)
        wf = Workflow(name="W", trigger={}, graph={"nodes": [], "edges": []}, owner_id=ids["alice"])
        s.add_all([clip, wf])
        s.flush()
        s.get(Asset, child).subclip_id = clip.id
        for key, asset, sub in (("p", parent, None), ("s", parent, clip.id), ("c", child, None), ("o", other, None), ("h", hidden, None)):
            s.add(WorkflowRun(workflow_id=wf.id, workflow_version=1, asset_id=asset, subclip_id=sub, trigger_key=key, graph=wf.graph,
                              triggered_by="manual", status="succeeded"))
        s.commit()

    def runs(asset):
        d = client.get("/workflow-runs", headers=heads["bob"], params={"asset_id": str(asset)}).json()
        assert d["total"] == len(d["items"]) == d["counts"]["succeeded"]
        return sorted((r["asset_title"], bool(r["subclip_id"])) for r in d["items"])
    assert runs(parent) == [("parent", False), ("parent", True)]
    assert runs(child) == [("extrait", False), ("parent", True)]
    assert runs(other) == [("autre", False)] and runs(hidden) == []
