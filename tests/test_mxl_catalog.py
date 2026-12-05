"""MXL sous Swarm : l'api n'a pas accès au domaine (ingest et applications MXL sur un autre nœud). Elle lit le catalogue
des domaines et des flux publié par le service d'ingest (Redis, MXL_CATALOG=1) ; un catalogue absent ou périmé n'est
jamais présenté comme à jour."""
import json
import os
import time

import pytest

from mam.ingest import mxl
from tests.test_mxl_domains import admin, make_flow, recorder, root  # noqa: F401  (fixtures)


@pytest.fixture
def remote(ctx, root, monkeypatch):  # noqa: F811
    """Ingest : publie le catalogue (accès local au domaine). Puis api en mode catalogue, domaine invisible pour elle."""
    _, _, _, queue = ctx
    monkeypatch.setattr(mxl, "_REDIS", [queue.r])
    mxl._CATALOG_CACHE.clear()
    recorder(ctx).sync_workers()                              # boucle du service d'ingest : catalogue publié
    assert queue.r.get(mxl.CATALOG_KEY)
    monkeypatch.setenv("MXL_CATALOG", "1")
    hidden = root.parent / "invisible-pour-l-api"
    os.rename(root, hidden)                                   # l'api ne voit plus le domaine (autre nœud)
    yield queue
    mxl._CATALOG_CACHE.clear()
    os.rename(hidden, root)


def refresh():
    mxl._CATALOG_CACHE.clear()


def test_catalog_lists_domains_and_flows_without_disk_access(ctx, remote, admin):  # noqa: F811
    client = ctx[0]
    st = client.get("/mxl", headers=admin).json()
    assert st["configured"] and st["root_state"] == "ok"
    assert {d["domain"] for d in st["domains"]} == {"domain_1", "domain_2"}
    api = next(s for s in st["services"] if s["name"] == "api")
    assert api["state"] == "ok" and "catalogue publié par le service d'ingest" in api["role"]
    flows = client.get("/mxl/flows", headers=admin, params={"domain": "domain_2"}).json()
    assert flows["readable"] and sorted(f["label"] for f in flows["flows"]) == ["Cam 2", "Son 2"]
    assert all(f["state"] == "stopped" for f in flows["flows"])          # aucun écrivain
    assert client.get("/mxl/flows", headers=admin, params={"domain": "/"}).json()["readable"]   # racine publiée


def test_catalog_validates_domain_changes_and_flows(ctx, remote, admin):  # noqa: F811
    client = ctx[0]
    assert client.put("/mxl/domain", headers=admin, json={"domain": "domain_1"}).status_code == 200
    r = client.put("/mxl/domain", headers=admin, json={"domain": "vide"})     # ni flux ni définition : non publié
    assert r.status_code == 422 and "introuvable" in r.json()["detail"][0]["msg"]
    r = client.put("/mxl/domain", headers=admin, json={"domain": "../etc"})
    assert r.status_code == 422 and "1 ou 2 niveaux" in r.json()["detail"][0]["msg"]
    flows = client.get("/mxl/flows", headers=admin, params={"domain": "domain_1"}).json()["flows"]
    fid = flows[0]["id"]
    r = client.post(f"/mxl/flows/{fid}/live", headers=admin, params={"domain": "domain_1"})
    assert r.status_code == 409 and "aucun écrivain" in r.json()["detail"]   # flux connu par le catalogue, arrêté
    r = client.post("/mxl/flows/00000000-0000-4000-8000-000000000000/live", headers=admin, params={"domain": "domain_1"})
    assert r.status_code == 404


def test_stale_or_missing_catalog_is_reported_never_shown_as_current(ctx, remote, admin):  # noqa: F811
    client, queue = ctx[0], remote
    snap = json.loads(queue.r.get(mxl.CATALOG_KEY))
    snap["ts"] = time.time() - mxl.CATALOG_MAX_AGE - 5                     # ingest arrêté depuis plus de 20 s
    queue.r.set(mxl.CATALOG_KEY, json.dumps(snap))
    refresh()
    st = client.get("/mxl", headers=admin).json()
    assert st["root_state"] == "unavailable" and "non mis à jour depuis" in st["root_message"] and st["domains"] == []
    flows = client.get("/mxl/flows", headers=admin, params={"domain": "domain_2"}).json()
    assert not flows["readable"] and flows["flows"] == [] and "hors ligne" in flows["error"]
    r = client.put("/mxl/domain", headers=admin, json={"domain": "domain_2"})
    assert r.status_code == 422 and "hors ligne" in r.json()["detail"][0]["msg"]
    queue.r.delete(mxl.CATALOG_KEY)
    refresh()
    st = client.get("/mxl", headers=admin).json()
    assert st["root_state"] == "unavailable" and "aucun catalogue" in st["root_message"]


def test_catalog_follows_new_flows_published_by_ingest(ctx, root, admin, monkeypatch):  # noqa: F811
    """Nouveau flux sur le nœud de l'ingest : visible par l'api au catalogue suivant (quelques secondes)."""
    client, _, _, queue = ctx
    monkeypatch.setattr(mxl, "_REDIS", [queue.r])
    rec = recorder(ctx)
    rec.sync_workers()
    make_flow(str(root / "domain_1"), "Cam 1 bis")
    rec._mxl_catalog_at = 0                                   # intervalle écoulé
    rec.sync_workers()
    monkeypatch.setenv("MXL_CATALOG", "1")
    refresh()
    labels = [f["label"] for f in client.get("/mxl/flows", headers=admin, params={"domain": "domain_1"}).json()["flows"]]
    assert sorted(labels) == ["Cam 1", "Cam 1 bis"]
    refresh()


def test_metrics_use_the_catalog(ctx, remote):
    from mam import mxl_metrics
    families = {f.name: f for f in mxl_metrics.collect(remote.r, time.time())}
    assert families["mam_mxl_configured"].samples[0].value == 1
    counts = {tuple(s.labels.values()): s.value for s in families["mam_mxl_flows"].samples}
    assert sum(counts.values()) == 3                           # 3 flux des deux domaines, lus dans le catalogue
