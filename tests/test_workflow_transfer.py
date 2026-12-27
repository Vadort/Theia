"""Destinations distantes et brique « Livrer » : secrets chiffrés jamais renvoyés, validation par type, destination
employée non supprimable, chemins sûrs, règle de conflit, envoi depuis le worker (destination simulée), échec clair."""
import io
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from mam.models import AppSetting, Asset, AssetStatus, Workflow, WorkflowRun
from mam.workflows import transfer
from tests.test_workflow_advanced import SECRET, secret_key  # noqa: F401
from tests.test_workflow_media import media_world, one_run, steps_of, work  # noqa: F401
from tests.test_workflows import add_asset, grant, graph_body, index, link, node, world  # noqa: F401

SFTP = {"id": "client", "name": "Client", "kind": "sftp", "host": "sftp.client.test", "username": "theia",
        "secret": "mot-de-passe-sftp", "base_path": "/livraisons", "host_key": "SHA256:" + "A" * 43}


def _admin(world):
    client, Session, h, ids = world
    with Session() as s:
        grant(s, ids["alice"], "settings.manage")
        s.commit()
    return client, Session, h, ids


def test_targets_secret_encrypted_never_returned_and_validated(world):
    client, Session, h, ids = _admin(world)
    r = client.put("/settings/delivery-targets", headers=h["alice"], json={"items": [SFTP]})
    assert r.status_code == 200, r.text
    item = r.json()["items"][0]
    assert item["secret_set"] is True and "secret" not in item and "mot-de-passe" not in r.text
    with Session() as s:
        stored = s.get(AppSetting, transfer.SETTING_KEY).value["items"][0]
    assert stored["secret"] != SFTP["secret"] and stored["base_path"] == "/livraisons"
    kept = client.put("/settings/delivery-targets", headers=h["alice"], json={"items": [{**SFTP, "secret": None, "name": "Client B"}]})
    assert kept.json()["items"][0]["secret_set"] is True                        # secret absent : gardé
    for bad, field in (({**SFTP, "host": None}, "host"), ({**SFTP, "host_key": "md5:xx"}, "host_key"),
                       ({"id": "s3", "name": "S3", "kind": "s3"}, "bucket"), ({**SFTP, "base_path": "a/../b"}, "base_path")):
        r = client.put("/settings/delivery-targets", headers=h["alice"], json={"items": [bad]})
        assert r.status_code == 422 and field in r.text, (field, r.text)
    assert client.get("/settings/delivery-targets", headers=h["bob"]).status_code == 403


def test_secret_not_kept_for_another_server(world):
    client, Session, h, ids = _admin(world)
    put = lambda path, item: client.put(f"/settings/{path}", headers=h["alice"], json={"items": [item]})  # noqa: E731
    cases = [("delivery-targets", SFTP, [{"host": "pirate.example"}, {"port": 2222}, {"kind": "ftp"}], {"name": "Autre", "base_path": "/x"}),
             ("api-endpoints", {"id": "a", "name": "A", "base_url": "https://api.example/v1", "auth": "bearer", "secret": "jeton"},
              [{"base_url": "https://pirate.example/v1"}, {"base_url": "http://api.example/v1"}], {"base_url": "https://API.example:443/v2"}),
             ("notify-channels", {"id": "m", "name": "M", "kind": "smtp", "host": "smtp.example", "username": "u", "security": "tls",
                                  "from_addr": "a@example.org", "secret": "mdp"},
              [{"host": "pirate.example"}, {"security": "none"}], {"from_name": "Theia"})]
    for path, item, moved, same in cases:
        assert put(path, item).status_code == 200, path
        kept = {k: v for k, v in item.items() if k != "secret"}
        for change in moved:
            r = put(path, {**kept, **change})
            assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "secret", (path, change, r.text)
        r = put(path, {**kept, **same})
        assert r.status_code == 200 and r.json()["items"][0]["secret_set"] is True, (path, r.text)
        assert put(path, {**item, **moved[0], "secret": "ressaisi"}).status_code == 200, path


def test_remote_path_and_conflicts():
    t = {"kind": "sftp", "base_path": "/livraisons", "name": "X"}
    assert transfer.remote_path(t, "a/b/c.mxf") == "/livraisons/a/b/c.mxf"
    assert transfer.remote_path({"kind": "ftp", "base_path": "livr"}, "c.mxf") == "livr/c.mxf"    # relatif au compte
    assert transfer.remote_path({"kind": "s3", "base_path": "pre"}, "x.mp4") == "pre/x.mp4"
    with pytest.raises(transfer.TransferError):
        transfer.remote_path(t, "../etc/passwd")
    r = FakeRemote(t, {"/livraisons/c.mxf": b"x", "/livraisons/c_2.mxf": b"y"})
    assert r.free_name("/livraisons/c.mxf", "rename") == "/livraisons/c_3.mxf"
    assert r.free_name("/livraisons/c.mxf", "overwrite") == "/livraisons/c.mxf"
    with pytest.raises(transfer.TransferError) as e:
        r.free_name("/livraisons/c.mxf", "fail")
    assert "existe déjà" in str(e.value)


class FakeRemote(transfer.Remote):
    def __init__(self, t, files):
        super().__init__(t)
        self.files = files

    def exists(self, path):
        return path in self.files

    def _put(self, reader, path, size, overwrite):
        self.files[path] = reader.read()


def test_deliver_brick_sends_from_worker(media_world, monkeypatch):
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    with Session() as s:
        grant(s, ids["alice"], "settings.manage")
        s.commit()
    assert client.put("/settings/delivery-targets", headers=h["alice"], json={"items": [SFTP]}).status_code == 200
    remote_files: dict = {}
    seen = {}

    def fake_connect(t, trust_any=False):
        seen["secret"] = transfer._secret(t)
        return FakeRemote(t, remote_files)
    monkeypatch.setattr(transfer, "connect", fake_connect)
    d = node("d", "delivery.send", target_id="client", source="original", subdir="{asset.code}", filename="final")
    d["alias"] = "livraison"
    r = client.post("/workflows", headers=h["alice"], json=graph_body(ids, [
        d, node("l", "log", message="livré : {var.livraison.path}")], [link("t", "d"), link("d", "l")]))
    assert r.status_code == 201, r.text
    assert client.put("/settings/delivery-targets", headers=h["alice"], json={"items": []}).status_code == 409
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        asset = s.get(Asset, a)
        base.objects[asset.storage_key] = (b"VIDEO-DATA", "video/mp4")
        code = asset.code
    index(Session, a)
    work(Session, runner())
    run = one_run(Session)
    st = steps_of(Session, run.id)
    assert run.status == "succeeded", st["d"].error
    assert remote_files == {f"/livraisons/{code}/final.mp4": b"VIDEO-DATA"} and seen["secret"] == SFTP["secret"]
    assert st["l"].output["message"] == f"livré : /livraisons/{code}/final.mp4"


def test_deliver_refusal_fails_step_with_reason(media_world, monkeypatch):
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    with Session() as s:
        grant(s, ids["alice"], "settings.manage")
        s.commit()
    client.put("/settings/delivery-targets", headers=h["alice"], json={"items": [{**SFTP, "host_key": None}]})

    def refused(t, trust_any=False):
        raise transfer.TransferError("clé du serveur SFTP non enregistrée (empreinte reçue : SHA256:xyz)")
    monkeypatch.setattr(transfer, "connect", refused)
    r = client.post("/workflows", headers=h["alice"], json=graph_body(ids, [
        node("d", "delivery.send", target_id="client", source="original")], [link("t", "d")]))
    assert r.status_code == 201, r.text
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        base.objects[s.get(Asset, a).storage_key] = (b"V", "video/mp4")
    index(Session, a)
    work(Session, runner())
    run = one_run(Session)
    assert run.status == "failed" and "SHA256:xyz" in steps_of(Session, run.id)["d"].error


# --- Archiver / Restaurer -------------------------------------------------------------------------------------------

class ArchiveRemote(FakeRemote):
    cold = False

    def get(self, path, writer, report=None):
        if ArchiveRemote.cold:
            raise transfer.ColdObject("objet en stockage froid : restauration demandée")
        data = self.files[path]
        writer.write(data)
        return len(data)

    def delete(self, path):
        self.files.pop(path, None)


def _archive_world(media_world, monkeypatch, files):
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    with Session() as s:
        grant(s, ids["alice"], "settings.manage")
        grant(s, ids["alice"], "assets.download")
        s.commit()
    S3 = {"id": "froid", "name": "Archive S3", "kind": "s3", "bucket": "archives", "username": "k", "secret": "s",
          "storage_class": "DEEP_ARCHIVE"}
    assert client.put("/settings/delivery-targets", headers=h["alice"], json={"items": [S3]}).status_code == 200
    monkeypatch.setattr(transfer, "connect", lambda t, trust_any=False: ArchiveRemote(t, files))
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        asset = s.get(Asset, a)
        asset.storage_key, asset.size_bytes, asset.status = f"originals/{a}", 8, AssetStatus.INDEXED
        base.objects[asset.storage_key] = (b"ORIGINAL", "video/mp4")
        s.commit()
    return a


def _run(client, h, ids, Session, runner, brick_nodes, asset_id, name):
    r = client.post("/workflows", headers=h["alice"], json={**graph_body(ids, brick_nodes, [link("t", brick_nodes[0]["id"])], name=name)})
    assert r.status_code == 201, r.text
    with Session() as s:
        s.get(Workflow, uuid.UUID(r.json()["id"])).trigger = {"brick": "manual", "params": {}}
        s.commit()
    with Session() as s:
        code = s.get(Asset, asset_id).code
    r = client.post(f"/workflows/{r.json()['id']}/runs", headers=h["alice"], json={"asset_code": code})
    assert r.status_code == 201, r.text
    return uuid.UUID(r.json()["id"])


def test_archive_to_remote_then_restore(media_world, monkeypatch):
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    files: dict = {}
    a = _archive_world(media_world, monkeypatch, files)
    run_id = _run(client, h, ids, Session, runner, [node("ar", "asset.archive", mode="remote", target_id="froid", subdir="{date}")], a, "Archive")
    work(Session, runner())
    with Session() as s:
        run, asset = s.get(WorkflowRun, run_id), s.get(Asset, a)
        assert run.status == "succeeded", steps_of(Session, run_id)["ar"].error
        arch = asset.archive
    assert arch["kind"] == "remote" and arch["target"] == "Archive S3" and arch["storage_class"] == "DEEP_ARCHIVE"
    assert files[arch["path"]] == b"ORIGINAL" and arch["path"].endswith(".mp4")
    assert f"originals/{a}" not in base.objects                                # retiré de Theia
    for shown in (client.get(f"/assets/{a}", headers=h["alice"]).json(),        # repère « Archivé » : fiche et listes
                  next(i for i in client.get("/assets", headers=h["alice"]).json()["items"] if i["id"] == str(a))):
        assert shown["archive"]["target"] == "Archive S3" and shown["restored_at"] is None
    r = client.get(f"/assets/{a}/original", headers=h["alice"])
    assert r.status_code == 409 and "Restaurer" in r.text
    # Glacier : restauration demandée, l'étape attend puis réessaie
    ArchiveRemote.cold = True
    run2 = _run(client, h, ids, Session, runner, [node("re", "asset.restore", keep_archive=False)], a, "Restauration")
    work(Session, runner())
    st = steps_of(Session, run2)["re"]
    assert st.status == "on_hold" and "froid" in st.output["message"]
    ArchiveRemote.cold = False
    from tests.test_workflow_advanced import advance
    for _ in range(3):
        advance(Session, rounds=2, step=timedelta(minutes=31))
        while runner().run_once():
            pass
    with Session() as s:
        asset = s.get(Asset, a)
        assert s.get(WorkflowRun, run2).status == "succeeded", steps_of(Session, run2)["re"].error
        assert asset.archive is None and asset.storage_key.startswith(f"originals/{a}/")   # clé neuve
    assert base.objects[asset.storage_key][0] == b"ORIGINAL" and files == {}     # archive supprimée (option)
    shown = client.get(f"/assets/{a}", headers=h["alice"]).json()
    assert shown["archive"] is None and shown["restored_at"]                      # repère « Restauré »
    r = client.post(f"/assets/{a}/versions", headers=h["alice"], files={"file": ("v2.mp4", b"DEUX", "video/mp4")})
    assert r.status_code in (200, 201), r.text
    assert client.get(f"/assets/{a}", headers=h["alice"]).json()["restored_at"] is None     # nouveau fichier : repère retiré


def test_archive_to_nas_keeps_original_readable(media_world, monkeypatch):
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    from tests.test_workflow_media import add_storage
    a = _archive_world(media_world, monkeypatch, {})
    nas = add_storage(Session, ids, tmp_path, folder="prets")
    run_id = _run(client, h, ids, Session, runner, [node("ar", "asset.archive", mode="storage", storage_id=str(nas), subdir="archives")], a, "Archive NAS")
    work(Session, runner())
    with Session() as s:
        assert s.get(WorkflowRun, run_id).status == "succeeded", steps_of(Session, run_id)["ar"].error
        asset = s.get(Asset, a)
        assert asset.storage_id == nas and asset.location_path.startswith("archives/") and asset.archive["kind"] == "storage"
        path = tmp_path / str(nas) / asset.location_path
    assert path.read_bytes() == b"ORIGINAL" and f"originals/{a}" not in base.objects
    run2 = _run(client, h, ids, Session, runner, [node("re", "asset.restore")], a, "Retour")
    work(Session, runner())
    with Session() as s:
        asset = s.get(Asset, a)
        assert s.get(WorkflowRun, run2).status == "succeeded", steps_of(Session, run2)["re"].error
        assert asset.storage_id is None and asset.archive is None
    assert base.objects[asset.storage_key][0] == b"ORIGINAL" and path.exists()   # copie archivée gardée


@pytest.mark.parametrize("read_only", [True, False])
def test_media_of_an_existing_archive_storage(media_world, monkeypatch, read_only):
    """Stockage « médias déjà archivés » : média archivé dès l'indexation, restauré dans Theia, jamais indexé une seconde fois."""
    import os
    import time

    from mam.config import get_settings
    from mam.models import Storage, StorageScan
    from mam.storages.scanner import Scanner
    from tests.test_workflow_media import add_storage
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    _archive_world(media_world, monkeypatch, {})
    sid = add_storage(Session, ids, tmp_path, folder="prets")
    with Session() as s:
        st = s.get(Storage, sid)
        st.archived, st.read_only = True, read_only
        s.commit()
    path = tmp_path / str(sid) / "1998" / "JT.mxf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"VIEUX JT")
    os.utime(path, (time.time() - 9999,) * 2)
    clock = [time.time()]
    monkeypatch.setenv("STORAGE_MOUNT_ROOT", str(tmp_path))
    sc = Scanner(Session, SimpleNamespace(enqueue=lambda *a: None), get_settings(), require_mount=False, clock=lambda: clock[0])

    def scan():
        with Session() as s:
            s.add(StorageScan(storage_id=sid, status="pending", trigger="manual"))
            s.commit()
        sc.run_pending()
        clock[0] += 3600
        sc.confirm_pending()
    scan()
    with Session() as s:
        asset = s.scalar(select(Asset).where(Asset.storage_id == sid))
        a = asset.id
        assert (asset.archive["kind"], asset.archive["path"], asset.archive["size"]) == ("storage", "1998/JT.mxf", 8)
        asset.status = AssetStatus.INDEXED
        s.commit()
    run = _run(client, h, ids, Session, runner, [node("re", "asset.restore", keep_archive=False)], a, "Retour")
    work(Session, runner())
    work(Session, runner())
    with Session() as s:
        asset = s.get(Asset, a)
        assert s.get(WorkflowRun, run).status == "succeeded", steps_of(Session, run)["re"].error
        assert asset.storage_id is None and asset.archive is None and base.objects[asset.storage_key][0] == b"VIEUX JT"
    assert path.exists() is read_only                                  # lecture seule : jamais effacé
    scan()
    scan()
    with Session() as s:
        assert s.scalar(select(Asset.id).where(Asset.storage_id == sid)) is None


# --- Watch folder sur un serveur distant -------------------------------------------------------------------------------

class FakeServer:
    """Serveur en mémoire : {chemin complet : [contenu, date]}."""

    def __init__(self, files):
        self.files, self.down = files, False

    def __call__(self, target, trust_any=False):
        if self.down:
            raise ConnectionError("connexion refusée")
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def listing(self, path, recursive, limit):
        return {p: (len(d), t) for p, (d, t) in self.files.items() if p.startswith(path + "/") and (recursive or "/" not in p[len(path) + 1:])}

    def size(self, path):
        return len(self.files[path][0])

    def get(self, path, writer, report=None):
        return writer.write(self.files[path][0])

    def delete(self, path):
        del self.files[path]


def _remote_watch(media_world, monkeypatch, files, **params):  # noqa: F811
    from mam.workflows.triggers import WatchFolders
    from tests.test_workflow_triggers import Clock
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    with Session() as s:
        grant(s, ids["alice"], "settings.manage")
        s.commit()
    assert client.put("/settings/delivery-targets", headers=h["alice"], json={"items": [SFTP]}).status_code == 200
    server = FakeServer(files)
    monkeypatch.setattr(transfer, "connect", server)
    trigger = {"id": "t", "brick": "folder.watch", "x": 0, "y": 0, "params": {
        "place": "remote", "target_id": "client", "path": "entrees", "stable_seconds": 30, "target": "object", "folder_id": str(ids["prets"]), **params}}
    r = client.post("/workflows", headers=h["alice"], json={"name": "Arrivées", "graph": {
        "nodes": [trigger, node("n", "log", message="{var.watch.storage} {var.watch.path}")], "edges": [link("t", "n")]}})
    clock = Clock()
    return r, server, WatchFolders(runner(), clock=clock), clock


def test_watch_remote_server_imports_once(media_world, monkeypatch, secret_key):  # noqa: F811
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    r, server, watch, clock = _remote_watch(media_world, monkeypatch, {
        "/livraisons/entrees/jour/sujet.mp4": [b"MEDIA" * 50, 1.0], "/livraisons/entrees/copie.mp4.part": [b"x", 1.0],
        "/livraisons/entrees/archive.mp4": [b"archive", 1.0]})
    assert r.status_code == 201, r.text
    wf_id = uuid.UUID(r.json()["id"])
    with Session() as s:                                        # original archivé par Theia sur ce serveur : jamais repris
        a = s.get(Asset, add_asset(Session, ids["rushes"], "ancien"))
        a.archive = {"kind": "remote", "target_id": "client", "path": "/livraisons/entrees/archive.mp4"}
        s.commit()
    assert watch.poll_workflow(wf_id) == 0
    clock.advance(35)
    server.down = True
    assert watch.poll_workflow(wf_id) == 0                      # serveur coupé : rien n'est perdu
    server.down = False
    assert watch.poll_workflow(wf_id) == 1
    with Session() as s:
        run = s.scalars(select(WorkflowRun)).one()
        asset = s.get(Asset, run.asset_id)
        assert asset.filename == "sujet.mp4" and asset.folder_id == ids["prets"]
        assert run.triggered_by == "folder.watch"
    assert base.objects[f"originals/{asset.id}"][0] == b"MEDIA" * 50 and "/livraisons/entrees/jour/sujet.mp4" in server.files
    clock.advance(100)
    assert watch.poll_workflow(wf_id) == 0
    # Serveur employé par un workflow : ne peut pas être retiré sans prévenir.
    assert client.put("/settings/delivery-targets", headers=h["alice"], json={"items": []}).status_code in (409, 422)


def test_watch_remote_ignores_the_copy_kept_after_a_restore(media_world, monkeypatch, secret_key):  # noqa: F811
    """Original restauré en gardant sa copie sur le serveur surveillé : cette copie n'est pas importée comme un nouveau média ;
    un fichier d'une autre taille au même nom l'est."""
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    first = add_asset(Session, ids["rushes"], "ancien")
    with Session() as s:
        a = s.get(Asset, first)
        a.archive, a.restored_at, a.size_bytes = None, datetime.now(timezone.utc), 7
        s.commit()
        path = f"/livraisons/entrees/{a.code}_ancien.mp4"
    r, server, watch, clock = _remote_watch(media_world, monkeypatch, {path: [b"archive", 1.0]})
    wf_id = uuid.UUID(r.json()["id"])
    for _ in range(3):
        assert watch.poll_workflow(wf_id) == 0
        clock.advance(100)
    with Session() as s:
        assert s.scalars(select(WorkflowRun)).all() == [] and len(s.scalars(select(Asset)).all()) == 1
    server.files[path] = [b"un autre contenu", 2.0]
    watch.poll_workflow(wf_id)
    clock.advance(100)
    assert watch.poll_workflow(wf_id) == 1


def test_watch_remote_server_to_storage_and_delete(media_world, monkeypatch, secret_key):  # noqa: F811
    from tests.test_workflow_media import add_storage
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    dest = add_storage(Session, ids, tmp_path)
    r, server, watch, clock = _remote_watch(media_world, monkeypatch, {
        "/livraisons/entrees/plan.mov": [b"PLAN" * 9, 1.0], "/livraisons/entrees/plan.json": [b'{"titre": "x"}', 1.0]},
        target="storage", dest_storage_id=str(dest), source="delete", conflict="rename", sidecar="auto")
    assert r.status_code == 201, r.text
    wf_id = uuid.UUID(r.json()["id"])
    watch.poll_workflow(wf_id)
    clock.advance(35)
    assert watch.poll_workflow(wf_id) == 1
    assert (tmp_path / str(dest) / "plan.mov").read_bytes() == b"PLAN" * 9
    assert "/livraisons/entrees/plan.mov" not in server.files
    assert not [k for k in base.objects if "watch/" in k]       # copie de passage retirée


def test_watch_remote_validation(media_world, monkeypatch, secret_key):  # noqa: F811
    r, *_ = _remote_watch(media_world, monkeypatch, {}, target_id="absent", path="")
    assert r.status_code == 422 and "target_id" in r.text and "path" in r.text
