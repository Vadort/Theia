"""Déclencheurs « Webhook » et « Watch folder » des workflows.

Webhook : adresse signée propre au workflow (et renouvelable), secret de signature du corps jamais renvoyé, variables
{var.webhook.*}, asset facultatif (refusé s'il manque et qu'une brique agit sur un média), Idempotency-Key, cadence.
Watch folder : fichier pris seulement quand il est stable, importé (stockage objet ou stockage SMB/NFS en écriture),
workflow lancé sur le nouvel asset, jamais relancé sauf s'il change, original gardé ou supprimé, dossier retiré de
l'indexation du stockage (aucune double prise)."""
import hashlib
import hmac
import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from mam.models import Asset, Workflow, WorkflowRun, WorkflowWatchFile
from tests.test_workflow_media import H264, add_storage, media_world, steps_of  # noqa: F401
from tests.test_workflows import add_asset, drain, graph_body, link, node, world  # noqa: F401

SECRET = "cle-de-test-des-declencheurs-0123456789"


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("MAM_SECRET_KEY", SECRET)
    monkeypatch.setenv("MAM_PUBLIC_URL", "https://theia.test")
    from mam import config
    if hasattr(config.get_settings, "cache_clear"):
        config.get_settings.cache_clear()
    yield
    if hasattr(config.get_settings, "cache_clear"):
        config.get_settings.cache_clear()


def _webhook(client, h, ids, steps=None, name="Appels", **params):
    nodes = [{"id": "t", "brick": "webhook.receive", "params": params, "x": 0, "y": 0}]
    steps = steps or [node("n", "log", message="client {var.webhook.client}")]
    r = client.post("/workflows", headers=h["alice"], json={"name": name, "graph": {
        "nodes": nodes + steps, "edges": [link("t", steps[0]["id"])] + [link(a["id"], b["id"]) for a, b in zip(steps, steps[1:])]}})
    assert r.status_code == 201, r.text
    return r.json()


def _path(url):
    return url.split("https://theia.test", 1)[1]


# --- Webhook --------------------------------------------------------------------------------------------------------

def test_webhook_url_runs_workflow_with_payload_variables(world):
    client, Session, h, ids = world
    wf = _webhook(client, h, ids)
    url = wf["webhook_url"]
    assert url.startswith(f"https://theia.test/workflow-triggers/{wf['id']}/webhook?sig=")
    bob = client.get(f"/workflows/{wf['id']}", headers=h["bob"]).json()
    assert bob["webhook_url"] is None                                        # lecture seule : pas d'adresse secrète
    assert url.endswith("&workflow=appels")                                   # nom lisible dans l'adresse
    assert client.post(re.sub(r"sig=....", "sig=0000", _path(url)), json={}).status_code == 403
    r = client.post(_path(url), json={"client": "ACME"})
    assert r.status_code == 202, r.text
    drain(Session)
    with Session() as s:
        run = s.get(WorkflowRun, uuid.UUID(r.json()["run_id"]))
        assert run.status == "succeeded" and run.triggered_by == "webhook.receive" and run.asset_id is None
    assert steps_of(Session, run.id)["n"].output["message"] == "client ACME"


def test_webhook_idempotency_rate_limit_disabled_and_new_address(world):
    client, Session, h, ids = world
    wf = _webhook(client, h, ids, per_minute=2)
    path = _path(wf["webhook_url"])
    first = client.post(path, json={}, headers={"Idempotency-Key": "commande-42"})
    again = client.post(path, json={}, headers={"Idempotency-Key": "commande-42"})
    assert first.status_code == 202 and again.status_code == 200
    assert again.json()["duplicate"] is True and again.json()["run_id"] == first.json()["run_id"]
    assert client.post(path, json={}).status_code == 202
    assert client.post(path, json={}).status_code == 429                     # 2 par minute
    graph = wf["graph"]
    graph["nodes"][0]["params"]["regenerate"] = True
    r = client.patch(f"/workflows/{wf['id']}", headers=h["alice"], json={"graph": graph, "enabled": False})
    assert r.status_code == 200, r.text
    assert r.json()["webhook_url"] != wf["webhook_url"]
    assert client.post(path, json={}).status_code == 403                     # ancienne adresse : refusée
    assert client.post(_path(r.json()["webhook_url"]), json={}).status_code == 409   # désactivé


def test_webhook_body_signature_and_secret_never_returned(world):
    client, Session, h, ids = world
    secret = "secret-partage-de-signature"
    wf = _webhook(client, h, ids, secret=secret)
    assert wf["graph"]["nodes"][0]["params"]["secret"] == "••••••••" and wf["trigger"]["params"]["secret"] == "••••••••"
    path = _path(wf["webhook_url"])
    body = json.dumps({"client": "B"}).encode()
    assert client.post(path, content=body, headers={"Content-Type": "application/json"}).status_code == 403
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    r = client.post(path, content=body, headers={"Content-Type": "application/json", "X-Theia-Signature": sig})
    assert r.status_code == 202, r.text
    # Enregistrer de nouveau avec le secret masqué garde le secret (l'éditeur renvoie le masque).
    r = client.patch(f"/workflows/{wf['id']}", headers=h["alice"], json={"graph": wf["graph"]})
    assert r.status_code == 200, r.text
    with Session() as s:
        assert s.get(Workflow, uuid.UUID(wf["id"])).trigger["params"]["secret"] == secret


def test_webhook_asset_optional_but_required_by_media_bricks(world):
    client, Session, h, ids = world
    wf = _webhook(client, h, ids, steps=[node("m", "metadata.set", fields={"programme": "Journal"})], name="Avec média")
    path = _path(wf["webhook_url"])
    assert client.post(path, json={}).status_code == 422
    secret = add_asset(Session, ids["secret"], "caché")
    assert client.post(path, json={"asset_id": str(secret)}).status_code == 404   # illisible par le propriétaire
    a = add_asset(Session, ids["rushes"], "rush")
    with Session() as s:
        code = s.get(Asset, a).code
    r = client.post(path, json={"asset_code": code.lower()})
    assert r.status_code == 202, r.text
    with Session() as s:
        assert s.get(WorkflowRun, uuid.UUID(r.json()["run_id"])).asset_id == a


def test_webhook_export_strips_secret_and_key():
    """L'export JSON (interface) retire la clé et le secret ; testé côté UI (tests/ui) — ici : import sans clé ⇒ nouvelle."""
    from mam.workflows.triggers import _validate_webhook
    out = _validate_webhook(None, None, {"secret": "", "per_minute": 10})
    assert len(out["key"]) == 32 and out["per_minute"] == 10
    assert _validate_webhook(None, None, {"key": out["key"]})["key"] == out["key"]          # gardée à l'enregistrement


# --- Watch folder ---------------------------------------------------------------------------------------------------

class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


def _watch(client, h, ids, storage_id, name="Entrées", steps=None, **params):
    trigger = {"id": "t", "brick": "folder.watch", "x": 0, "y": 0,
               "params": {"storage_id": str(storage_id), "path": "entrees", "stable_seconds": 30, **params}}
    steps = steps or [node("n", "log", message="reçu {var.watch.name} ({var.watch.size} octets)")]
    return client.post("/workflows", headers=h["alice"], json={"name": name, "graph": {
        "nodes": [trigger] + steps, "edges": [link("t", steps[0]["id"])]}})


def _write(root, storage_id, rel, data=b"MEDIA" * 100):
    path = os.path.join(root, str(storage_id), rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


def test_watch_folder_imports_stable_file_once_and_runs_workflow(media_world):
    from mam.workflows.triggers import WatchFolders
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    nas = add_storage(Session, ids, tmp_path, folder="rushes")
    r = _watch(client, h, ids, nas, target="object", folder_id=str(ids["prets"]), extensions="mp4 mxf")
    assert r.status_code == 201, r.text
    wf_id = uuid.UUID(r.json()["id"])
    _write(tmp_path, nas, "entrees/sujet.mp4")
    _write(tmp_path, nas, "entrees/notes.txt")                              # extension non retenue
    _write(tmp_path, nas, "entrees/.cache.mp4")                             # caché
    _write(tmp_path, nas, "entrees/copie.mp4.part")                         # temporaire
    clock = Clock()
    watch = WatchFolders(runner(), clock=clock)
    assert watch.poll_workflow(wf_id) == 0                                  # vu : attente de stabilité
    clock.advance(10)
    assert watch.poll_workflow(wf_id) == 0
    clock.advance(25)
    assert watch.poll_workflow(wf_id) == 1                                  # stable depuis 35 s : importé
    with Session() as s:
        run = s.scalars(select(WorkflowRun).where(WorkflowRun.workflow_id == wf_id)).one()
        asset = s.get(Asset, run.asset_id)
        assert run.triggered_by == "folder.watch" and asset.folder_id == ids["prets"]
        assert asset.storage_key == f"originals/{asset.id}" and asset.filename == "sujet.mp4"
        assert s.scalars(select(WorkflowWatchFile)).one().state == "done"
    assert base.objects[f"originals/{asset.id}"][0] == b"MEDIA" * 100
    assert ("index", "index", str(asset.id)) in queued
    assert os.path.exists(os.path.join(tmp_path, str(nas), "entrees/sujet.mp4"))   # original laissé en place
    drain(Session)
    assert steps_of(Session, run.id)["n"].output["message"] == "reçu sujet.mp4 (500 octets)"
    clock.advance(120)
    assert watch.poll_workflow(wf_id) == 0                                  # déjà importé : jamais relancé
    _write(tmp_path, nas, "entrees/sujet.mp4", b"NOUVEAU" * 50)            # modifié : nouvelle prise après stabilité
    os.utime(os.path.join(tmp_path, str(nas), "entrees/sujet.mp4"), (1, 1))
    assert watch.poll_workflow(wf_id) == 0
    clock.advance(31)
    assert watch.poll_workflow(wf_id) == 1


def test_watch_folder_imports_an_editing_project_without_running(media_world):
    from mam.workflows.triggers import WatchFolders
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    nas = add_storage(Session, ids, tmp_path, folder="rushes")
    wf_id = uuid.UUID(_watch(client, h, ids, nas, target="object", folder_id=str(ids["prets"]), extensions="drp").json()["id"])
    _write(tmp_path, nas, "entrees/film.drp")
    clock = Clock()
    watch = WatchFolders(runner(), clock=clock)
    watch.poll_workflow(wf_id)
    clock.advance(35)
    assert watch.poll_workflow(wf_id) == 1
    with Session() as s:
        row = s.scalars(select(WorkflowWatchFile)).one()
        assert row.state == "done" and row.run_id is None and s.get(Asset, row.asset_id).filename == "film.drp"
        assert s.scalars(select(WorkflowRun)).all() == []


def test_watch_folder_excluded_from_storage_indexing(media_world):
    from mam.storages.scanner import excluded, theia_dirs
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    nas = add_storage(Session, ids, tmp_path, folder="rushes")
    assert _watch(client, h, ids, nas, target="object", folder_id=str(ids["prets"])).status_code == 201
    with Session() as s:
        dirs = theia_dirs(s, nas)
    assert "entrees" in dirs and excluded("entrees/sujet.mp4", dirs) and not excluded("autres/sujet.mp4", dirs)


def test_watch_folder_to_storage_and_source_deleted(media_world):
    from mam.workflows.triggers import WatchFolders
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    nas = add_storage(Session, ids, tmp_path, folder="rushes")
    dest = add_storage(Session, ids, tmp_path, folder="prets")
    r = _watch(client, h, ids, nas, target="storage", dest_storage_id=str(dest), dest_subdir="arrivees", source="delete")
    assert r.status_code == 201, r.text
    wf_id = uuid.UUID(r.json()["id"])
    src = _write(tmp_path, nas, "entrees/jour/plan 1.mov")
    clock = Clock()
    watch = WatchFolders(runner(), clock=clock)
    watch.poll_workflow(wf_id)
    clock.advance(40)
    assert watch.poll_workflow(wf_id) == 1
    with Session() as s:
        asset = s.scalars(select(Asset).where(Asset.storage_id == dest)).one()
        assert asset.folder_id == ids["prets"] and asset.location_path == "arrivees/plan 1.mov"
    assert os.path.exists(os.path.join(tmp_path, str(dest), "arrivees/plan 1.mov"))
    assert not os.path.exists(src)                                           # original supprimé après l'import


def test_watch_folder_validation(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    ro = add_storage(Session, ids, tmp_path, read_only=True, folder="rushes")
    r = _watch(client, h, ids, ro, path="", target="object", folder_id=str(ids["prets"]))
    assert r.status_code == 422 and "racine" in r.text
    r = _watch(client, h, ids, ro, target="object", folder_id=str(ids["prets"]), source="delete")
    assert r.status_code == 422 and "lecture seule" in r.text
    r = _watch(client, h, ids, ro, target="storage", dest_storage_id=str(ro))
    assert r.status_code == 422
    r = _watch(client, h, ids, ro, target="object", folder_id=str(ids["secret"]))
    assert r.status_code == 422                                              # pas le droit de dépôt


# --- Fichier XML ou JSON d'accompagnement --------------------------------------------------------------------------------

XML = """<?xml version="1.0" encoding="ISO-8859-1"?>
<Sujet ref="A12"><Titre>Marché de Noël</Titre><Émission>JT 20h</Émission><Date_de_tournage>20/12/2026</Date_de_tournage>
<Mots-clés>marché; hiver</Mots-clés><Inconnu>x</Inconnu></Sujet>"""


def _import(media_world, files, steps=None, wait=0, passes=3, **params):
    """Dépose des fichiers, fait passer le temps, renvoie (assets, étapes, dossier, client)."""
    from mam.workflows.triggers import WatchFolders
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    nas = add_storage(Session, ids, tmp_path, folder="rushes", read_only=False)
    r = _watch(client, h, ids, nas, target="object", folder_id=str(ids["prets"]), sidecar_wait=wait, steps=steps, **params)
    assert r.status_code == 201, r.text
    for name, data in files.items():
        _write(tmp_path, nas, f"entrees/{name}", data)
    clock = Clock()
    watch = WatchFolders(runner(), clock=clock)
    for _ in range(passes):
        watch.poll()
        clock.advance(61)
    with Session() as db:
        assets = {a.filename: (a.title, a.fields) for a in db.scalars(select(Asset).where(Asset.folder_id == ids["prets"]))}
    return assets, watch, clock, nas


def test_watch_sidecar_xml_fills_metadata_automatically(media_world):
    assets, *_ = _import(media_world, {"sujet.mxf": b"MEDIA", "SUJET.XML": XML.encode("latin-1"), "autre.json": b"{}"}, sidecar="auto")
    assert set(assets) == {"sujet.mxf"}                                          # XML et JSON jamais importés
    title, fields = assets["sujet.mxf"]
    assert title == "Marché de Noël"
    assert fields == {"programme": "JT 20h", "shot_date": "2026-12-20", "tags": ["marché", "hiver"]}


def test_watch_sidecar_json_mapping_and_bad_value_reported(media_world):
    import json
    data = json.dumps({"prod": {"nom": "Magazine"}, "tournage": "hier", "t": "Titre choisi"}).encode()
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    steps = [node("n", "log", message="{var.watch.sidecar} / {var.watch.sidecar_fields} / {var.watch.sidecar_note}")]
    assets, *_ = _import(media_world, {"b.mov": b"MEDIA", "b.mov.json": data}, steps=steps, sidecar="required",
                         sidecar_mapping="programme = prod.nom\nshot_date = tournage\ntitle = t")
    assert assets == {"b.mov": ("Titre choisi", {"programme": "Magazine"})}
    with Session() as db:
        from mam.models import WorkflowStep
        got = db.scalar(select(WorkflowStep).where(WorkflowStep.node_id == "_input")).output["vars"]["watch"]
    assert got["sidecar"] == "b.mov.json" and got["sidecar_fields"] == "programme" and "Date de tournage" in got["sidecar_note"]


def test_watch_sidecar_written_by_theia_is_read_back(media_world):
    from types import SimpleNamespace

    from mam.workflows.bricks import sidecar_content
    asset = SimpleNamespace(id=uuid.uuid4(), code="A1", title="Titre d'origine", filename="x.mov", mime_type="video/mp4", duration_seconds=1,
                            size_bytes=2, fields={"programme": "JT & météo", "tags": ["a", "b"], "rights": "<libre>"})
    ctx = SimpleNamespace(workflow_name="w", run_id="r", now=datetime.now(timezone.utc))
    labels = {"programme": "Émission", "tags": "Mots-clés", "rights": "Droits / copyright"}
    files = {}
    for fmt in ("xml", "json"):
        files |= {f"{fmt}.mov": b"MEDIA", f"{fmt}.{fmt}": sidecar_content(asset, fmt, "x.mov", ctx, labels)}
    assets, *_ = _import(media_world, files, sidecar="auto")
    assert assets == {f"{fmt}.mov": ("Titre d'origine", asset.fields) for fmt in ("xml", "json")}


def test_watch_sidecar_waits_requires_and_survives_bad_files(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    # Exigé : pas d'import sans lui, puis import dès qu'il est là et stable.
    assets, watch, clock, nas = _import(media_world, {"c.mxf": b"MEDIA"}, sidecar="required", source="delete")
    assert assets == {}
    side = _write(tmp_path, nas, "entrees/c.xml", b"<a><programme>JT</programme></a>")
    assert watch.poll() == 0                                                     # vu, pas encore stable
    clock.advance(61)
    assert watch.poll() == 1
    with Session() as db:
        assert db.scalar(select(Asset).where(Asset.filename == "c.mxf")).fields == {"programme": "JT"}
    assert not os.path.exists(side) and not os.path.exists(side.replace(".xml", ".mxf"))      # supprimés ensemble


def test_watch_sidecar_auto_waits_then_imports_without_and_unreadable_is_kept(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    assets, watch, clock, nas = _import(media_world, {"seul.mxf": b"MEDIA", "casse.mxf": b"MEDIA", "casse.xml": b"<a><b></a>"},
                                        sidecar="auto", wait=200, source="delete")
    assert assets == {"casse.mxf": ("casse", None)}                              # illisible : importé quand même
    assert os.path.exists(os.path.join(tmp_path, str(nas), "entrees/casse.xml"))    # et gardé pour être corrigé
    clock.advance(200)
    assert watch.poll() == 1                                                     # délai passé : importé sans fichier


def test_watch_sidecar_validation_and_old_workflows_unchanged(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    nas = add_storage(Session, ids, tmp_path, folder="rushes")
    r = _watch(client, h, ids, nas, folder_id=str(ids["prets"]), sidecar="auto", sidecar_mapping="nimporte = A/B")
    assert r.status_code == 422 and "champs inconnus" in r.text
    assets, *_ = _import(media_world, {"d.xml": b"<a/>"})                        # réglage absent : comme avant
    assert set(assets) == {"d.xml"}


# --- Relecture de sécurité ------------------------------------------------------------------------------------------

def test_non_ascii_signature_is_refused_not_an_error(world):
    client, Session, h, ids = world
    wf = _webhook(client, h, ids, secret="secret-partage-de-signature")
    assert client.post(f"/workflow-triggers/{wf['id']}/webhook?sig=%C3%A9", json={}).status_code == 403
    assert client.post(f"/workflow-hooks/{uuid.uuid4()}/n?sig=%C3%A9", json={}).status_code == 403
    r = client.post(_path(wf["webhook_url"]), content=b"{}", headers={"X-Theia-Signature": b"\xe9"})
    assert r.status_code == 403


def test_deeply_nested_json_is_refused(world):
    client, Session, h, ids = world
    path = _path(_webhook(client, h, ids)["webhook_url"])
    for depth, code in ((30000, 422), (2000, 422), (51, 422), (50, 202), (3, 202)):
        r = client.post(path, content=b"[" * depth + b"]" * depth)
        assert r.status_code == code, (depth, r.text)
    with Session() as s:
        assert len(s.scalars(select(WorkflowRun)).all()) == 2


def _backup_setting(Session, nas, folder):
    from mam.models import AppSetting
    with Session() as s:
        s.merge(AppSetting(key="db_backup", value={"enabled": True, "destination": "storage", "storage_id": str(nas), "folder": folder}))
        s.commit()


def test_watch_folder_never_takes_database_backups(media_world):
    from mam.workflows.triggers import WatchFolders
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    nas = add_storage(Session, ids, tmp_path, folder="rushes")
    to = {"target": "object", "folder_id": str(ids["prets"])}
    _backup_setting(Session, nas, "Archives/Base")
    for path in ("Archives/Base", "archives/base", "Archives", "Archives/Base/2026"):
        r = _watch(client, h, ids, nas, path=path, **to)
        assert r.status_code == 422 and "sauvegardes de la base" in r.text, path
    r = _watch(client, h, ids, nas, path="entrees", **to)
    assert r.status_code == 201, r.text
    # Dossier de sauvegarde choisi après le workflow, et sauvegarde déposée ailleurs dans le dossier surveillé.
    _backup_setting(Session, nas, "Entrees/base")
    name = "theia-base-20261222T023000Z-0a1b2c3d.dump"
    for rel in (f"entrees/base/{name}", "entrees/base/autre.mp4", f"entrees/{name.upper()}", "entrees/basement.mp4"):
        _write(tmp_path, nas, rel)
    clock = Clock()
    watch, wf_id = WatchFolders(runner(), clock=clock), uuid.UUID(r.json()["id"])
    watch.poll_workflow(wf_id)
    clock.advance(60)
    assert watch.poll_workflow(wf_id) == 1
    with Session() as s:
        assert [a.filename for a in s.scalars(select(Asset))] == ["basement.mp4"]


def test_runs_of_a_deleted_asset_stay_restricted(world):
    client, Session, h, ids = world
    from mam.models import FolderGrant, FolderRole, User
    with Session() as s:                                                     # droit de supprimer dans ses deux dossiers
        s.execute(FolderGrant.__table__.update().where(FolderGrant.user_id == ids["alice"]).values(role=FolderRole.MANAGER))
        s.commit()
    wf = client.post("/workflows", headers=h["alice"], json=graph_body(ids, [node("n", "log", message="titre {asset.title}")],
                                                                    [link("t", "n")])).json()
    runs = {}
    for folder in ("prets", "rushes"):                                       # bob lit Rushes, pas Prêts
        a = add_asset(Session, ids[folder], title=f"Sujet {folder}")
        runs[folder] = client.post(f"/workflows/{wf['id']}/runs", headers=h["alice"], json={"asset_id": str(a)}).json()["id"]
        drain(Session)
        r = client.delete(f"/assets/{a}", headers=h["alice"])
        assert r.status_code == 204, r.text
    with Session() as s:                                                     # SQLite des tests : SET NULL fait à la main
        s.execute(WorkflowRun.__table__.update().values(asset_id=None))
        s.commit()
    def get(who, folder):
        return client.get(f"/workflow-runs/{runs[folder]}", headers=h[who]).status_code
    assert (get("bob", "prets"), get("bob", "rushes")) == (404, 200)
    assert (get("alice", "prets"), get("alice", "rushes")) == (200, 200)
    assert [x["id"] for x in client.get("/workflow-runs", headers=h["bob"]).json()["items"]] == [runs["rushes"]]
    with Session() as s:                                                     # dossier inconnu : administrateurs seulement
        s.execute(WorkflowRun.__table__.update().values(folder_id=uuid.UUID(int=0)))
        s.commit()
    assert get("alice", "prets") == 404
    with Session() as s:
        s.get(User, ids["alice"]).is_admin = True
        s.commit()
    assert get("alice", "prets") == 200


def test_callback_address_reserved_to_managers(world):
    client, Session, h, ids = world
    wf = client.post("/workflows", headers=h["alice"], json=graph_body(
        ids, [node("w", "event.wait", mode="webhook", timeout_hours=1)], [link("t", "w")])).json()
    a = add_asset(Session, ids["rushes"])
    run = client.post(f"/workflows/{wf['id']}/runs", headers=h["alice"], json={"asset_id": str(a)}).json()
    drain(Session)
    seen = {who: client.get(f"/workflow-runs/{run['id']}", headers=h[who]).json()["steps"][0]["output"] for who in ("alice", "bob")}
    assert "/workflow-hooks/" in seen["alice"]["hook"]
    assert "hook" not in seen["bob"] and seen["bob"]["awaiting"] == "hook"
