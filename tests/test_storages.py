"""Stockages SMB/NFS : validation (aucune injection d'option de montage), service de montage (états, erreurs
compréhensibles, identifiants), accès aux fichiers indexés en place (pas d'échappement, jamais de
suppression physique), scan et réconciliation, API (droits, secrets), ingest écrit sur un stockage."""
import logging
import os
import time
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from mam.auth import hash_password
from mam.models import (Asset, AssetStatus, FolderGrant, FolderRole, IngestRecording, IngestSource, Storage,
                        StorageScan, User)
from mam.permissions import create_folder
from mam.storage import ObjectNotFound, RangeNotSatisfiable, StorageError
from mam.storages.files import RoutingStorage, StorageUnavailable, external_key, resolve
from mam.storages.mounter import Mounter, explain
from mam.storages.scanner import Scanner
from mam.storages.spec import SpecError, credentials_file_content, mount_command, validate

PASSWORD = "mot de passe solide"
SMB_PASS = "S3cret-du-NAS!"


# --- Validation et commande de montage -----------------------------------------------------------

@pytest.mark.parametrize("protocol,host,share,options,field", [
    ("ftp", "nas", "v", {}, "protocol"),
    ("smb", "", "v", {}, "host"),
    ("smb", "nas local", "v", {}, "host"),
    ("smb", "nas,uid=0", "v", {}, "host"),                         # injection d'option par l'hôte
    ("smb", "127.0.0.1", "v", {}, "host"),                         # boucle locale refusée
    ("smb", "nas", "videos,uid=0", {}, "share"),                   # injection par le partage
    ("smb", "nas", "", {}, "share"),
    ("smb", "nas", "v", {"username": "mam,uid=0"}, "username"),
    ("smb", "nas", "v", {"username": "mam", "domain": "a,b"}, "domain"),
    ("smb", "nas", "v", {"version": "1.0"}, "version"),            # SMB1 refusé
    ("nfs", "nas", "exports/v", {}, "share"),                      # chemin absolu exigé
    ("nfs", "nas", "/exports/../etc", {}, "share"),
    ("nfs", "nas", "/exports/v,rw", {}, "share"),
    ("nfs", "nas", "/v", {"version": "2"}, "version"),
])
def test_invalid_specs_refused(protocol, host, share, options, field):
    with pytest.raises(SpecError) as e:
        validate(protocol, host, share, options, True)
    assert e.value.field == field


def test_mount_commands_are_restricted():
    smb = mount_command(validate("smb", "NAS.local", "/Videos/", {"username": "mam", "domain": "CORP"}, True),
                        "/storages/x", "/creds/x")
    assert smb[:5] == ["mount", "-t", "cifs", "//nas.local/Videos", "/storages/x"]
    opts = smb[-1].split(",")
    assert {"ro", "nosuid", "nodev", "noexec", "vers=3.1.1", "credentials=/creds/x"} <= set(opts)
    assert not any(o.startswith(("password", "username")) for o in opts)     # jamais sur la ligne de commande
    assert "nohandlecache" in opts                   # liste des dossiers jamais gardée : un fichier déposé hors SMB reste visible
    guest = mount_command(validate("smb", "nas", "v", {}, False), "/s", None)[-1].split(",")
    assert "rw" in guest and "guest" in guest
    nfs = mount_command(validate("nfs", "192.168.1.20", "/exports/v", {"version": "3"}, True), "/s", None)
    assert nfs[3] == "192.168.1.20:/exports/v" and {"ro", "nosuid", "vers=3", "nolock", "soft"} <= set(nfs[-1].split(","))


def test_credentials_file_refuses_line_injection():
    assert credentials_file_content("mam", "p=a,b", "CORP") == "username=mam\npassword=p=a,b\ndomain=CORP\n"
    with pytest.raises(SpecError):
        credentials_file_content("mam", "x\nusername=root", None)


def test_mount_errors_explained():
    assert explain("mount error(13): Permission denied", "smb").startswith("accès refusé")
    assert explain("mount error(113): No route to host", "smb").startswith("serveur injoignable")
    assert explain("mount.nfs: access denied by server while mounting nas:/x", "nfs").startswith("accès refusé")
    assert explain("mount error(2): No such file or directory", "smb").startswith("partage introuvable")
    assert explain("", "nfs") == "échec du montage"


# --- Service de montage ----------------------------------------------------------------------------

@pytest.fixture
def mounter_env(ctx, tmp_path):
    _, _, Session, queue = ctx
    with Session() as s:
        folder = create_folder(s, "Stockages", None)
        st = Storage(name="NAS", protocol="smb", host="nas", share="videos", options={"version": "3.1.1", "username": "mam"},
                     folder_id=folder.id, credentials_set=True)
        s.add(st)
        s.commit()
        sid = st.id
    mounted, calls = set(), []

    def runner(args, timeout):
        calls.append(args)
        if args[0] == "mount":
            if runner.fail:
                return 32, runner.fail
            mounted.add(args[4])
        elif args[0] == "umount":
            mounted.discard(args[-1])
        return 0, ""
    runner.fail = None
    stat = SimpleNamespace(f_blocks=1000, f_frsize=4096, f_bavail=250)
    m = Mounter(Session, str(tmp_path / "storages"), str(tmp_path / "creds"), runner=runner,
                is_mount=lambda p: p in mounted, stat=lambda p: stat if p in mounted else None, redis=queue.r)
    return m, Session, sid, calls, mounted, runner


def state(Session, sid):
    with Session() as s:
        return s.get(Storage, sid)


def test_mounter_needs_credentials_then_mounts(mounter_env):
    m, Session, sid, calls, mounted, _ = mounter_env
    m.reconcile()
    st = state(Session, sid)
    assert st.state == "error" and "identifiants SMB absents" in st.state_message and calls == []
    m.save_credentials(sid, "mam", SMB_PASS, None)
    path = m.credentials_path(sid)
    assert oct(os.stat(path).st_mode & 0o777) == "0o600" and SMB_PASS in open(path).read()
    m.reconcile()
    st = state(Session, sid)
    assert st.state == "mounted" and st.mounted_revision == 1 and st.free_bytes == 250 * 4096
    assert calls[-1][-1].endswith(f"credentials={path}") and SMB_PASS not in " ".join(calls[-1])
    assert m.redis.get("mam:storage-mounter:heartbeat")
    n = len(calls)
    m.reconcile()                                            # déjà monté : rien à refaire
    assert len(calls) == n


def test_mounter_error_remount_and_unmount(mounter_env):
    m, Session, sid, calls, mounted, runner = mounter_env
    m.save_credentials(sid, "mam", SMB_PASS, None)
    runner.fail = "mount error(13): Permission denied"
    m.reconcile()
    assert state(Session, sid).state_message.startswith("accès refusé")
    runner.fail = None
    m.reconcile()
    assert state(Session, sid).state == "mounted"
    with Session() as s:                                      # configuration modifiée : démontage puis montage
        s.get(Storage, sid).revision = 2
        s.commit()
    m.reconcile()
    assert [c[0] for c in calls[-2:]] == ["umount", "mount"] and state(Session, sid).mounted_revision == 2
    with Session() as s:
        s.get(Storage, sid).enabled = False
        s.commit()
    m.reconcile()
    assert state(Session, sid).state == "unmounted" and not mounted


def test_mounter_reports_unresponsive_storage(mounter_env):
    m, Session, sid, _, mounted, _ = mounter_env
    m.save_credentials(sid, "mam", SMB_PASS, None)
    m.reconcile()
    m.stat = lambda p: None                                   # serveur tombé : statvfs ne répond plus
    m.reconcile()
    st = state(Session, sid)
    assert st.state == "error" and "ne répond pas" in st.state_message


def test_mounter_cleans_orphans(mounter_env):
    m, Session, sid, _, mounted, _ = mounter_env
    m.save_credentials(sid, "mam", SMB_PASS, None)
    m.reconcile()
    with Session() as s:
        s.delete(s.get(Storage, sid))
        s.commit()
    m.reconcile()
    assert not mounted and not os.path.exists(m.credentials_path(sid)) and not os.path.exists(m.target(sid))


def test_mounter_api_requires_token(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from mam.storages import mounter as mod
    monkeypatch.setenv("MOUNTER_TOKEN", "jeton-de-test")
    m = Mounter(None, str(tmp_path / "s"), str(tmp_path / "c"))
    mod.app.dependency_overrides[mod.get_mounter] = lambda: m
    try:
        client = TestClient(mod.app)
        sid = uuid.uuid4()
        body = {"username": "mam", "password": SMB_PASS}
        assert client.put(f"/credentials/{sid}", json=body).status_code == 401
        assert client.put(f"/credentials/{sid}", json=body, headers={"Authorization": "Bearer faux"}).status_code == 401
        assert client.put(f"/credentials/{sid}", json=body, headers={"Authorization": "Bearer jeton-de-test"}).status_code == 204
        assert os.path.exists(m.credentials_path(sid))
        bad = {"username": "mam", "password": "a\nusername=root"}
        assert client.put(f"/credentials/{sid}", json=bad, headers={"Authorization": "Bearer jeton-de-test"}).status_code == 422
        assert client.delete(f"/credentials/{sid}", headers={"Authorization": "Bearer jeton-de-test"}).status_code == 204
        assert not os.path.exists(m.credentials_path(sid))
        monkeypatch.setenv("MOUNTER_TOKEN", "")
        assert client.put(f"/credentials/{sid}", json=body, headers={"Authorization": "Bearer "}).status_code == 401
    finally:
        mod.app.dependency_overrides.clear()


# --- Fichiers indexés en place ---------------------------------------------------------------------

@pytest.fixture
def share(tmp_path):
    sid = uuid.uuid4()
    root = tmp_path / "storages"
    d = root / str(sid)
    (d / "Reportages").mkdir(parents=True)
    (d / "Reportages" / "été.mxf").write_bytes(b"0123456789")
    (tmp_path / "secret.txt").write_text("hors du montage")
    os.symlink(tmp_path / "secret.txt", d / "lien.mp4")
    return str(root), sid, d


class FakeS3:
    def __init__(self):
        self.deleted, self.objects = [], {}

    def put(self, key, f, ct):
        self.objects[key] = f.read()

    def delete(self, key):
        self.deleted.append(key)

    def ping(self):
        return "pong"


def test_routing_reads_ranges_and_never_deletes(share):
    root, sid, d = share
    s3 = FakeS3()
    rs = RoutingStorage(s3, root, require_mount=False)
    key = external_key(sid, "Reportages/été.mxf")
    obj = rs.open(key, "bytes=2-5")
    assert b"".join(obj.chunks) == b"2345" and obj.content_range == "bytes 2-5/10" and obj.length == 4
    assert b"".join(rs.open(key, "bytes=-3").chunks) == b"789"
    with pytest.raises(RangeNotSatisfiable):
        rs.open(key, "bytes=20-")
    rs.delete(key)
    assert os.path.exists(d / "Reportages" / "été.mxf") and s3.deleted == []   # fichier physique conservé
    rs.delete("originals/x")
    assert s3.deleted == ["originals/x"] and rs.ping() == "pong"
    with pytest.raises(StorageError):
        rs.put(key, None, "video/mxf")


@pytest.mark.parametrize("rel", ["../secret.txt", "Reportages/../../secret.txt", "lien.mp4", "/etc/passwd", ""])
def test_no_escape_from_mount(share, rel):
    root, sid, _ = share
    with pytest.raises(ObjectNotFound):
        resolve(root, sid, rel, require_mount=False)


def test_unmounted_storage_is_unavailable(share):
    root, sid, _ = share
    with pytest.raises(StorageUnavailable):
        resolve(root, sid, "Reportages/été.mxf", require_mount=True)   # dossier présent mais non monté


# --- Scan et réconciliation ------------------------------------------------------------------------

@pytest.fixture
def scan_env(ctx, tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_MOUNT_ROOT", str(tmp_path / "storages"))
    monkeypatch.setenv("STORAGE_STABLE_SECONDS", "60")
    _, _, Session, queue = ctx
    with Session() as s:
        folder = create_folder(s, "NAS", None)
        st = Storage(name="NAS", protocol="nfs", host="nas", share="/v", options={"version": "4.1"},
                     folder_id=folder.id, state="mounted")
        s.add(st)
        s.commit()
        sid, fid = st.id, folder.id
    d = tmp_path / "storages" / str(sid)
    d.mkdir(parents=True)
    old = time.time() - 3600

    def put(rel, data=b"data", mtime=old):
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        os.utime(p, (mtime, mtime))
    from mam.config import get_settings
    clock = [time.time()]
    sc = Scanner(Session, queue, get_settings(), require_mount=False, clock=lambda: clock[0])
    sc.advance = lambda seconds: clock.__setitem__(0, clock[0] + seconds)   # horloge du scanner (stabilité)

    def scan():
        with Session() as s:
            scan = StorageScan(storage_id=sid, status="pending", trigger="manual")
            s.add(scan)
            s.commit()
            scan_id = scan.id
        sc.run(scan_id)
        with Session() as s:
            return s.get(StorageScan, scan_id)
    return Session, queue, sid, fid, d, put, scan, sc


def assets(Session, sid):
    with Session() as s:
        return {a.location_path: a for a in s.scalars(select(Asset).where(Asset.storage_id == sid))}


def test_scan_indexes_existing_media_in_place(scan_env):
    Session, queue, sid, fid, d, put, scan, sc = scan_env
    put("Reportages/Été 2026/plateau_A.mxf")
    put("clip.MP4")
    put("notes.txt")                                          # pas un média
    put(".cache/x.mp4")                                       # dossier caché
    put("._clip.mp4")                                         # fichier caché (métadonnées macOS)
    put("en_cours.mov", b"debut", mtime=time.time())          # en cours d'écriture
    os.symlink("/etc/passwd", d / "lien.mp4")                 # lien : ignoré
    r = scan()                                                # 1re observation : rien d'indexé tant que non stable
    assert r.status == "completed" and (r.added, r.pending, r.missing) == (0, 3, 0) and queue.r.llen("mam:q:index") == 0
    put("en_cours.mov", b"debut et suite", mtime=time.time())  # la copie continue : taille changée
    sc.advance(61)
    r = scan()
    assert r.status == "completed" and (r.added, r.pending, r.missing) == (2, 1, 0)
    found = assets(Session, sid)
    assert set(found) == {"Reportages/Été 2026/plateau_A.mxf", "clip.MP4"}
    a = found["Reportages/Été 2026/plateau_A.mxf"]
    assert a.folder_id == fid and a.mime_type == "application/mxf" and a.title == "plateau A" and a.status is AssetStatus.PENDING
    assert a.storage_key == f"storages/{sid}/Reportages/Été 2026/plateau_A.mxf"
    assert queue.r.llen("mam:q:index") == 2
    # second scan : rien de nouveau, pas de doublon, pas de nouvelle tâche
    assert scan().added == 0 and len(assets(Session, sid)) == 2


def test_scan_reconciles_changes_made_outside(scan_env):
    Session, queue, sid, _, d, put, scan, sc = scan_env
    put("a.mp4")
    put("b.mp4")
    scan()
    sc.advance(61)
    scan()
    with Session() as s:
        for a in s.scalars(select(Asset).where(Asset.storage_id == sid)):
            a.status = AssetStatus.INDEXED
        s.commit()
    put("a.mp4", b"contenu modifie", mtime=time.time() - 120)       # modifié hors de Theia
    os.remove(d / "b.mp4")                                   # supprimé hors de Theia
    put("c.mp4")                                             # ajouté hors de Theia
    r = scan()
    assert (r.added, r.updated, r.missing, r.pending) == (0, 0, 1, 2)    # absent : tout de suite ; ajouts : stabilité
    sc.advance(61)
    r = scan()
    assert (r.added, r.updated, r.missing) == (1, 1, 0)
    found = assets(Session, sid)
    assert found["a.mp4"].status is AssetStatus.PENDING and found["a.mp4"].size_bytes == len(b"contenu modifie")
    assert found["b.mp4"].missing_since is not None and found["b.mp4"].status is AssetStatus.INDEXED   # jamais supprimé
    put("b.mp4")                                             # revenu
    r = scan()
    assert r.restored == 1 and assets(Session, sid)["b.mp4"].missing_since is None


def test_unmounted_storage_never_marks_files_missing(scan_env):
    Session, _, sid, _, d, put, scan, sc = scan_env
    put("a.mp4")
    scan()
    sc.advance(61)
    scan()
    sc.require_mount = True                                   # le dossier existe mais n'est pas un montage
    r = scan()
    assert r.status == "failed" and "non monté" in r.error
    assert assets(Session, sid)["a.mp4"].missing_since is None


def test_scheduled_scans(scan_env):
    Session, _, sid, _, _, _, scan, sc = scan_env
    assert sc.schedule_due() == 1 and sc.schedule_due() == 0   # un seul scan en attente à la fois
    sc.run_pending()
    assert sc.schedule_due() == 0                              # intervalle non écoulé
    with Session() as s:
        s.get(Storage, sid).scan_interval_minutes = 0          # manuel uniquement
        s.get(Storage, sid).last_scan_at = None
        s.commit()
    assert sc.schedule_due() == 0


# --- API -------------------------------------------------------------------------------------------

class FakeMounterClient:
    def __init__(self):
        self.creds, self.deleted, self.down = {}, [], False

    def put_credentials(self, sid, username, password, domain):
        from mam.storages.client import MounterUnavailable
        if self.down:
            raise MounterUnavailable("service de montage injoignable")
        self.creds[str(sid)] = (username, password, domain)

    def delete_credentials(self, sid):
        self.deleted.append(str(sid))


@pytest.fixture
def api(ctx, tmp_path, monkeypatch):
    from mam.api.main import app
    from mam.api.storage_routes import require_mount
    from mam.storages.client import get_mounter_client
    monkeypatch.setenv("STORAGE_MOUNT_ROOT", str(tmp_path / "storages"))
    client, storage, Session, queue = ctx
    fake = FakeMounterClient()
    app.dependency_overrides[get_mounter_client] = lambda: fake
    app.dependency_overrides[require_mount] = lambda: False
    with Session() as s:
        users = {}
        for n, admin in (("admin", True), ("lecteur", False), ("autre", False)):
            users[n] = User(email=f"{n}@example.org", password_hash=hash_password(PASSWORD), is_admin=admin)
            s.add(users[n])
        s.flush()
        nas = create_folder(s, "NAS", None)
        prive = create_folder(s, "Privé", None)
        s.add(FolderGrant(folder_id=nas.id, user_id=users["lecteur"].id, role=FolderRole.READER))
        s.commit()
        folders = {"nas": nas.id, "prive": prive.id}

    def login(n):
        r = client.post("/auth/login", json={"email": f"{n}@example.org", "password": PASSWORD})
        return {"Authorization": f"Bearer {r.json()['access_token']}"}
    yield client, Session, queue, fake, folders, login, tmp_path / "storages"
    app.dependency_overrides.pop(get_mounter_client, None)
    app.dependency_overrides.pop(require_mount, None)


def smb(folder, **over):
    b = {"name": "NAS vidéo", "protocol": "smb", "host": "nas.local", "share": "videos",
         "options": {"username": "mam", "version": "3.0"}, "password": SMB_PASS, "folder_id": str(folder)}
    b.update(over)
    return b


def test_create_smb_storage_password_only_sent_to_mounter(api, caplog):
    client, Session, _, fake, folders, login, _ = api
    with caplog.at_level(logging.DEBUG):
        r = client.post("/storages", headers=login("admin"), json=smb(folders["nas"]))
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["credentials_set"] is True and out["options"] == {"version": "3.0", "username": "mam"} and out["read_only"]
    assert SMB_PASS not in r.text and SMB_PASS not in caplog.text
    assert fake.creds[out["id"]] == ("mam", SMB_PASS, None)
    with Session() as s:
        st = s.get(Storage, uuid.UUID(out["id"]))
        assert SMB_PASS not in str({c.name: getattr(st, c.name) for c in Storage.__table__.columns})
    assert out["state"] == "offline"                          # service de montage absent (pas de battement)


def test_mounter_down_creates_nothing(api):
    client, Session, _, fake, folders, login, _ = api
    fake.down = True
    r = client.post("/storages", headers=login("admin"), json=smb(folders["nas"]))
    assert r.status_code == 503
    with Session() as s:
        assert s.query(Storage).count() == 0


@pytest.mark.parametrize("over,loc", [
    ({"host": "nas,uid=0"}, "host"), ({"share": "v,rw"}, "share"), ({"options": {"username": "a,b"}}, "username"),
    ({"options": {"username": "mam"}, "password": None}, "password"), ({"password": "a\nb"}, "password"),
    ({"protocol": "nfs", "share": "/exports/v", "options": {}, "password": "x"}, "password"),
    ({"folder_id": str(uuid.uuid4())}, "folder_id"), ({"name": " "}, "name"),
])
def test_invalid_storage_refused(api, over, loc):
    client, Session, _, _, folders, login, _ = api
    r = client.post("/storages", headers=login("admin"), json=smb(folders["nas"], **over))
    assert r.status_code == 422 and loc in r.json()["detail"][0]["loc"], r.text


def test_only_admins_manage_and_readers_see_state(api):
    client, _, _, _, folders, login, _ = api
    assert client.post("/storages", headers=login("lecteur"), json=smb(folders["nas"])).status_code == 403
    ha = login("admin")
    sid = client.post("/storages", headers=ha, json=smb(folders["nas"])).json()["id"]
    client.post("/storages", headers=ha, json=smb(folders["prive"], name="Privé", share="prive"))
    items = client.get("/storages", headers=login("lecteur")).json()["items"]
    assert [i["name"] for i in items] == ["NAS vidéo"] and items[0]["host"] is None and items[0]["options"] is None
    assert client.get("/storages", headers=login("autre")).json()["items"] == []
    for method, path in (("patch", f"/storages/{sid}"), ("delete", f"/storages/{sid}"), ("post", f"/storages/{sid}/scan"),
                         ("get", f"/storages/{sid}/browse")):
        r = getattr(client, method)(path, headers=login("lecteur"), **({"json": {}} if method == "patch" else {}))
        assert r.status_code == 403, (method, path)


def test_update_password_and_revision(api):
    client, Session, _, fake, folders, login, _ = api
    h = login("admin")
    sid = client.post("/storages", headers=h, json=smb(folders["nas"])).json()["id"]
    client.patch(f"/storages/{sid}", headers=h, json={"scan_interval_minutes": 15})
    with Session() as s:
        assert s.get(Storage, uuid.UUID(sid)).revision == 1               # pas de remontage
    client.patch(f"/storages/{sid}", headers=h, json={"password": "nouveau-mdp"})
    assert fake.creds[sid][1] == "nouveau-mdp"
    other = {**smb(folders["nas"]), "host": "192.0.2.99", "storage_id": sid}
    other.pop("password")
    for r in (client.patch(f"/storages/{sid}", headers=h, json={"host": "192.0.2.99"}),      # jamais envoyé ailleurs
              client.post("/storages/test", headers=h, json={k: other[k] for k in ("protocol", "host", "share", "options", "storage_id")})):
        assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "password", r.text
    client.patch(f"/storages/{sid}", headers=h, json={"options": {"version": "3.0"}})   # passage en invité
    with Session() as s:
        st = s.get(Storage, uuid.UUID(sid))
        assert st.revision == 3 and not st.credentials_set
    assert sid in fake.deleted


def app_storage():
    """Stockage objet de test injecté dans l'API (fixture ctx)."""
    from mam.api.main import app
    from mam.storage import get_storage
    return app.dependency_overrides[get_storage]()


def test_delete_only_disconnected_with_typed_confirmation_removes_indexed_media_not_files(api):
    """Suppression : stockage déconnecté seulement, mot « Supprimer » exigé par l'API ; ses médias indexés sont retirés
    de Theia (dérivés effacés du stockage objet, index de recherche mis à jour), le fichier du partage est conservé."""
    from mam.models import Derivative, DerivativeKind, DerivativeStatus, SearchOutbox
    client, Session, _, fake, folders, login, root = api
    h = login("admin")
    sid = client.post("/storages", headers=h, json=smb(folders["nas"])).json()["id"]
    share_file = root / sid / "t.mxf"
    share_file.parent.mkdir(parents=True)
    share_file.write_bytes(b"original sur le partage")
    storage = app_storage()
    storage.objects["derivatives/x/proxy.mp4"] = (b"proxy", "video/mp4")
    with Session() as s:
        a = Asset(title="t", filename="t.mxf", mime_type="application/mxf", size_bytes=1, folder_id=folders["nas"],
                  storage_key=external_key(uuid.UUID(sid), "t.mxf"), storage_id=uuid.UUID(sid), location_path="t.mxf")
        s.add(a)
        s.flush()
        s.add(Derivative(asset_id=a.id, kind=DerivativeKind.PROXY, status=DerivativeStatus.READY, format="mp4", storage_key="derivatives/x/proxy.mp4"))
        s.commit()
        aid = a.id
    seen = lambda: next(x for x in client.get("/storages", headers=h).json()["items"] if x["id"] == sid)  # noqa: E731
    assert seen()["assets"] == 1 and seen()["archives"] == 0
    with Session() as s:
        s.get(Asset, aid).archive = {"kind": "storage", "storage_id": sid, "path": "t.mxf"}
        s.commit()
    assert seen()["archives"] == 1                                                       # avertissement avant de supprimer
    r = client.delete(f"/storages/{sid}", headers=h)                                     # sans le mot de confirmation
    assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "confirm"
    assert client.delete(f"/storages/{sid}", headers=h, params={"confirm": "supprimer"}).status_code == 422   # mot exact
    r = client.delete(f"/storages/{sid}", headers=h, params={"confirm": "Supprimer"})    # encore connecté
    assert r.status_code == 409 and "déconnectez" in r.json()["detail"]
    assert client.delete(f"/storages/{sid}", headers=login("lecteur"), params={"confirm": "Supprimer"}).status_code == 403
    client.patch(f"/storages/{sid}", headers=h, json={"enabled": False})
    assert client.delete(f"/storages/{sid}", headers=h, params={"confirm": "Supprimer"}).status_code == 204
    assert sid in fake.deleted
    with Session() as s:
        assert s.get(Storage, uuid.UUID(sid)) is None and s.get(Asset, aid) is None
        assert s.scalar(select(SearchOutbox).where(SearchOutbox.asset_id == aid)) is not None   # retiré de l'index
    assert "derivatives/x/proxy.mp4" not in storage.objects                              # dérivé effacé
    assert share_file.read_bytes() == b"original sur le partage"                         # partage intact


def test_delete_refused_while_ingest_writes_or_send_copies(api):
    from mam.models import IngestSource, SendJob
    client, Session, _, fake, folders, login, _ = api
    h = login("admin")
    sid = client.post("/storages", headers=h, json=smb(folders["nas"], read_only=False)).json()["id"]
    client.patch(f"/storages/{sid}", headers=h, json={"enabled": False})
    with Session() as s:
        src = IngestSource(name="Plateau", protocol="srt", folder_id=folders["nas"], storage_id=uuid.UUID(sid), listen_port=9000,
                           config={}, max_duration_seconds=3600)
        s.add(src)
        s.commit()
        src_id = src.id
    r = client.delete(f"/storages/{sid}", headers=h, params={"confirm": "Supprimer"})
    assert r.status_code == 409 and "ingest" in r.json()["detail"]
    with Session() as s:
        s.delete(s.get(IngestSource, src_id))
        a = Asset(title="t", filename="t.mxf", mime_type="application/mxf", size_bytes=1, folder_id=folders["nas"], storage_key="originals/t")
        s.add(a)
        s.flush()
        s.add(SendJob(asset_id=a.id, storage_id=uuid.UUID(sid), filename="t.mxf", status="processing"))
        s.commit()
    r = client.delete(f"/storages/{sid}", headers=h, params={"confirm": "Supprimer"})
    assert r.status_code == 409 and "envoi" in r.json()["detail"]


def test_scan_request_and_browse(api):
    client, Session, _, _, folders, login, root = api
    h = login("admin")
    sid = client.post("/storages", headers=h, json=smb(folders["nas"])).json()["id"]
    assert client.post(f"/storages/{sid}/scan", headers=h).status_code == 409          # pas encore monté
    with Session() as s:
        s.get(Storage, uuid.UUID(sid)).state = "mounted"
        s.commit()
    assert client.post(f"/storages/{sid}/scan", headers=h).status_code == 202
    assert client.post(f"/storages/{sid}/scan", headers=h).status_code == 409          # déjà en attente
    assert client.get(f"/storages/{sid}/scans", headers=login("lecteur")).json()[0]["status"] == "pending"
    d = root / sid
    (d / "Été, 2026").mkdir(parents=True)
    (d / "Été, 2026" / "a.mxf").write_bytes(b"x")
    (d / "notes.txt").write_text("n")
    b = client.get(f"/storages/{sid}/browse", headers=h).json()
    assert [(e["name"], e["type"]) for e in b["entries"]] == [("Été, 2026", "dir"), ("notes.txt", "file")]
    sub = client.get(f"/storages/{sid}/browse", headers=h, params={"path": "Été, 2026"}).json()
    assert sub["parent"] == "" and sub["entries"][0]["media"] is True and sub["entries"][0]["asset_id"] is None
    for bad in ("../", "Été, 2026/../..", "/etc"):
        assert client.get(f"/storages/{sid}/browse", headers=h, params={"path": bad}).status_code == 404, bad


def test_asset_location_and_original_served_from_storage(api):
    client, Session, _, _, folders, login, root = api
    h = login("admin")
    sid = uuid.UUID(client.post("/storages", headers=h, json=smb(folders["nas"])).json()["id"])
    (root / str(sid)).mkdir(parents=True)
    (root / str(sid) / "a.mxf").write_bytes(b"0123456789")
    with Session() as s:
        a = Asset(title="a", filename="a.mxf", mime_type="application/mxf", size_bytes=10, folder_id=folders["nas"],
                  storage_key=external_key(sid, "a.mxf"), storage_id=sid, location_path="a.mxf", status=AssetStatus.INDEXED)
        s.add(a)
        s.commit()
        aid = a.id
    hl = login("lecteur")
    loc = client.get(f"/assets/{aid}", headers=hl).json()["location"]
    assert loc["storage_name"] == "NAS vidéo" and loc["path"] == "a.mxf" and loc["missing_since"] is None
    from mam.api.main import app
    from mam.storage import get_storage
    previous = app.dependency_overrides.get(get_storage)
    app.dependency_overrides[get_storage] = lambda: RoutingStorage(previous(), str(root), require_mount=False)
    try:
        token = client.post("/auth/media-token", headers=hl).json()["token"]
        r = client.get(f"/assets/{aid}/original", params={"access": token}, headers={"Range": "bytes=0-3"})
        assert r.status_code == 206 and r.content == b"0123"
        assert client.delete(f"/assets/{aid}", headers=h).status_code == 204
    finally:
        app.dependency_overrides[get_storage] = previous
    assert (root / str(sid) / "a.mxf").exists()                                      # jamais supprimé physiquement


# --- Ingest écrit sur un stockage -----------------------------------------------------------------

def test_ingest_written_to_storage_and_indexed_in_place(ctx, tmp_path, monkeypatch):
    from mam.config import get_settings
    from mam.ingest.recorder import Recorder
    monkeypatch.setenv("STORAGE_MOUNT_ROOT", str(tmp_path / "storages"))
    _, storage, Session, queue = ctx
    with Session() as s:
        folder = create_folder(s, "Direct", None)
        st = Storage(name="NAS", protocol="smb", host="nas", share="v", options={"version": "3.1.1"}, read_only=False,
                     folder_id=folder.id, state="mounted")
        s.add(st)
        s.commit()
        sid, fid = st.id, folder.id
    (tmp_path / "storages" / str(sid)).mkdir(parents=True)
    part = tmp_path / "x.part"
    part.write_bytes(b"\x47" * 1880)
    with Session() as s:
        r = IngestRecording(source_name="Plateau A", protocol="srt", folder_id=fid, status="finalizing",
                            local_path=str(part), asset_id=uuid.uuid4(), storage_id=sid, storage_subdir="Direct/SRT")
        s.add(r)
        s.commit()
        rid, aid = r.id, r.asset_id
    rec = Recorder(Session, storage, queue, get_settings(), require_mount=False)
    assert rec.finalize(rid) is True
    with Session() as s:
        a = s.get(Asset, aid)
        assert a.storage_id == sid and a.location_path.startswith("Direct/SRT/plateau-a-") and a.folder_id == fid
        path = tmp_path / "storages" / str(sid) / a.location_path
    assert path.read_bytes() == b"\x47" * 1880 and not part.exists() and storage.objects == {}
    assert not [p for p in path.parent.iterdir() if p.name.startswith(".")]          # pas de fichier temporaire
    assert str(aid) in queue.r.lindex("mam:q:index", 0)


def test_ingest_source_storage_target_validated(api):
    client, Session, _, _, folders, login, _ = api
    h = login("admin")
    ro = client.post("/storages", headers=h, json=smb(folders["nas"])).json()["id"]
    rw = client.post("/storages", headers=h, json=smb(folders["nas"], name="NAS rw", share="rw", read_only=False)).json()["id"]
    src = {"name": "Plateau", "protocol": "srt", "folder_id": str(folders["nas"]),
           "config": {"port": 9000, "passphrase": "phrase-secrete-42"}}
    r = client.post("/ingest/sources", headers=h, json={**src, "storage_id": ro})
    assert r.status_code == 422 and "lecture seule" in r.text
    r = client.post("/ingest/sources", headers=h, json={**src, "storage_id": rw})                 # droits non confirmés
    assert r.status_code == 422 and "droits non confirmés" in r.text
    with Session() as s:                                     # le service de montage a constaté lecture et écriture
        s.get(Storage, uuid.UUID(rw)).access = "rw"
        s.commit()
    r = client.post("/ingest/sources", headers=h, json={**src, "storage_id": rw, "storage_subdir": "../x"})
    assert r.status_code == 422 and "storage_subdir" in r.json()["detail"][0]["loc"]
    r = client.post("/ingest/sources", headers=h, json={**src, "storage_id": rw, "storage_subdir": "Direct/SRT"})
    assert r.status_code == 201 and r.json()["storage_id"] == rw
    r = client.patch(f"/storages/{rw}", headers=h, json={"read_only": True})
    assert r.status_code == 409                                                          # l'ingest y écrit
    client.patch(f"/storages/{rw}", headers=h, json={"enabled": False})
    assert client.delete(f"/storages/{rw}", headers=h, params={"confirm": "Supprimer"}).status_code == 409   # l'ingest y écrit
    with Session() as s:
        assert s.query(IngestSource).one().storage_subdir == "Direct/SRT"
