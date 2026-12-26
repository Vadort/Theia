"""Surveillance (watch folder) des stockages SMB/NFS :
- indexation initiale à l'activation ;
- nouveaux fichiers et fichiers modifiés détectés par des scans espacés (sans notification de fichiers) ;
- fichier en cours de copie ou d'écriture jamais indexé (taille/date changeantes, date d'origine conservée,
  fichier illisible, fichier temporaire caché de l'ingest) ;
- interruption puis reconnexion SMB/NFS : rien de marqué absent pendant la coupure, réconciliation à la reprise ;
- aucun doublon (scans répétés, revérification entre deux scans, fichier écrit par l'ingest, course avec l'ingest) ;
- fichiers source jamais modifiés ; API (activation, état, droits) ."""
import hashlib
import os
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from mam.models import Asset, AssetStatus, IngestRecording, IngestSource, Storage, StoragePendingFile, StorageScan
from mam.permissions import create_folder
from mam.storages.scanner import Scanner
from test_storages import FakeMounterClient, api, scan_env  # noqa: F401  (fixtures)

STABLE = 60


def index_tasks(queue) -> int:
    return queue.r.llen("mam:q:index")


def assets(Session, sid):
    with Session() as s:
        return {a.location_path: a for a in s.scalars(select(Asset).where(Asset.storage_id == sid))}


def watch(Session, sid, interval=120, **values):
    with Session() as s:
        st = s.get(Storage, sid)
        st.watch_enabled, st.watch_interval_seconds = True, interval
        for k, v in values.items():
            setattr(st, k, v)
        s.commit()


def run_due(sc):
    """Un tour du planificateur du service indexer : scans échus, puis revérification des fichiers en attente."""
    created = sc.schedule_due()
    sc.run_pending()
    sc.confirm_pending()
    return created


def last_scan(Session, sid):
    with Session() as s:                                  # created_at à la seconde sous SQLite : départage par started_at
        scans = list(s.scalars(select(StorageScan).where(StorageScan.storage_id == sid)))
    far = datetime.max.replace(tzinfo=timezone.utc)
    return max(scans, key=lambda x: (x.started_at.replace(tzinfo=timezone.utc) if x.started_at else far)) if scans else None


def now_of(sc):
    return datetime.fromtimestamp(sc.clock(), timezone.utc)


# --- Indexation initiale ------------------------------------------------------------------------------

def test_activation_indexes_media_already_present(scan_env):
    Session, queue, sid, fid, d, put, scan, sc = scan_env
    put("Archives/JT 2025.mxf")
    put("rush.mov")
    watch(Session, sid)
    assert sc.schedule_due() == 1 and last_scan(Session, sid).trigger == "watch_start"   # jamais scanné : scan initial
    sc.run_pending()
    assert last_scan(Session, sid).pending == 2 and assets(Session, sid) == {}           # 1re observation
    sc.advance(STABLE + 1)
    assert sc.confirm_pending() == 2                                                     # sans reparcourir le partage
    found = assets(Session, sid)
    assert set(found) == {"Archives/JT 2025.mxf", "rush.mov"} and all(a.folder_id == fid for a in found.values())
    assert index_tasks(queue) == 2
    with Session() as s:
        assert s.scalar(select(func.count()).select_from(StoragePendingFile)) == 0


# --- Nouveaux fichiers et fichiers modifiés ------------------------------------------------------------

def test_new_and_modified_files_detected_by_spaced_scans(scan_env):
    Session, queue, sid, _, d, put, scan, sc = scan_env
    put("a.mp4")
    watch(Session, sid, interval=120)
    run_due(sc)
    sc.advance(STABLE + 1)
    run_due(sc)
    assert set(assets(Session, sid)) == {"a.mp4"}
    sc.advance(30)
    assert sc.schedule_due() == 0                         # intervalle de surveillance non écoulé : aucune charge
    sc.advance(120)
    put("nouveau.mxf")
    put("a.mp4", b"version 2", mtime=time.time() - 30)   # modifié hors de Theia
    assert run_due(sc) == 1 and last_scan(Session, sid).trigger == "watch"
    assert last_scan(Session, sid).pending == 2
    sc.advance(STABLE + 1)
    assert sc.confirm_pending() == 2
    found = assets(Session, sid)
    assert set(found) == {"a.mp4", "nouveau.mxf"} and found["a.mp4"].size_bytes == len(b"version 2")
    # a.mp4 : sa tâche d'indexation, pas encore consommée, n'est pas dupliquée (anti-doublon de la file)
    assert found["a.mp4"].status is AssetStatus.PENDING and index_tasks(queue) == 2


def test_watch_interval_never_below_60_seconds(scan_env):
    Session, _, sid, _, _, _, _, sc = scan_env
    watch(Session, sid, interval=5, last_scan_at=now_of(sc))
    sc.advance(30)
    assert sc.schedule_due() == 0
    sc.advance(31)
    assert sc.schedule_due() == 1


# --- Fichiers en cours de copie ou d'écriture ----------------------------------------------------------

def test_file_still_being_copied_is_not_indexed(scan_env):
    Session, queue, sid, _, d, put, scan, sc = scan_env
    old = time.time() - 86400
    put("copie.mxf", b"x" * 10, mtime=old)                # date d'origine conservée (cp -p, robocopy) mais copie en cours
    scan()
    for size in (20, 30):                                 # la taille grossit à chaque observation
        sc.advance(STABLE + 1)
        put("copie.mxf", b"x" * size, mtime=old)
        assert sc.confirm_pending() == 0 and scan().added == 0
    sc.advance(STABLE - 1)
    assert sc.confirm_pending() == 0                      # pas encore stable depuis assez longtemps
    sc.advance(2)
    assert sc.confirm_pending() == 1                      # copie terminée : taille et date stables
    a = assets(Session, sid)["copie.mxf"]
    assert a.size_bytes == 30 and index_tasks(queue) == 1


def test_ingest_temporary_file_and_deleted_partial_copy_ignored(scan_env):
    Session, queue, sid, _, d, put, scan, sc = scan_env
    put("Direct/.plateau.mxf.partial")                   # écriture de l'ingest sous un nom caché
    put("abandon.mov")
    assert scan().pending == 1
    os.remove(d / "abandon.mov")                          # copie annulée avant la fin
    sc.advance(STABLE + 1)
    assert sc.confirm_pending() == 0 and assets(Session, sid) == {}
    with Session() as s:
        assert s.scalar(select(func.count()).select_from(StoragePendingFile)) == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root lit tous les fichiers")
def test_unreadable_file_waits_and_is_reported(scan_env):
    Session, queue, sid, _, d, put, scan, sc = scan_env
    put("verrou.mxf")
    scan()
    os.chmod(d / "verrou.mxf", 0)                         # droits du partage : lecture refusée
    try:
        sc.advance(STABLE + 1)
        assert sc.confirm_pending() == 0 and assets(Session, sid) == {}
        with Session() as s:
            assert "lecture impossible" in s.scalar(select(StoragePendingFile.note))
        os.chmod(d / "verrou.mxf", 0o644)
        sc.advance(1)
        assert sc.confirm_pending() == 1
    finally:
        os.chmod(d / "verrou.mxf", 0o644)


# --- Interruption et reconnexion -----------------------------------------------------------------------

def test_reconnection_resumes_and_reconciles_missed_changes(scan_env):
    Session, queue, sid, _, d, put, scan, sc = scan_env
    put("a.mp4")
    put("b.mp4")
    watch(Session, sid)
    run_due(sc)
    sc.advance(STABLE + 1)
    run_due(sc)
    assert set(assets(Session, sid)) == {"a.mp4", "b.mp4"}
    # coupure SMB/NFS : plus de scan, rien de marqué absent
    with Session() as s:
        st = s.get(Storage, sid)
        st.state, st.state_message, st.state_at = "error", "serveur injoignable", now_of(sc)
        s.commit()
    os.remove(d / "b.mp4")                                # changements faits pendant la coupure
    put("c.mp4")
    sc.advance(3600)
    assert run_due(sc) == 0
    assert assets(Session, sid)["b.mp4"].missing_since is None
    # reconnexion : réconciliation immédiate, sans attendre l'intervalle
    sc.advance(10)
    with Session() as s:
        st = s.get(Storage, sid)
        st.state, st.state_message, st.state_at, st.last_scan_at = "mounted", None, now_of(sc), now_of(sc) - timedelta(seconds=20)
        s.commit()
    assert run_due(sc) == 1 and last_scan(Session, sid).trigger == "reconnect"
    found = assets(Session, sid)
    assert found["b.mp4"].missing_since is not None       # suppression manquée réconciliée (asset conservé)
    sc.advance(STABLE + 1)
    assert sc.confirm_pending() == 1 and "c.mp4" in assets(Session, sid)


def test_indexer_restart_resumes_interrupted_scan_and_pending_files(scan_env):
    Session, queue, sid, _, d, put, scan, sc = scan_env
    put("a.mp4")
    watch(Session, sid)
    run_due(sc)                                           # a.mp4 en attente (état en base)
    with Session() as s:
        s.add(StorageScan(storage_id=sid, status="running", trigger="watch"))   # scan coupé par l'arrêt du service
        s.commit()
    restarted = Scanner(Session, queue, sc.settings, require_mount=False, clock=sc.clock)
    restarted.recover()
    restarted.run_pending()
    sc.advance(STABLE + 1)
    assert restarted.confirm_pending() == 1 and set(assets(Session, sid)) == {"a.mp4"}


def test_lost_mount_between_scans_concludes_nothing(scan_env):
    Session, queue, sid, _, d, put, scan, sc = scan_env
    put("a.mp4")
    scan()
    sc.require_mount = True                               # le dossier existe mais le partage n'est plus monté
    sc.advance(STABLE + 1)
    assert sc.confirm_pending() == 0 and assets(Session, sid) == {}
    with Session() as s:
        assert s.scalar(select(func.count()).select_from(StoragePendingFile)) == 1   # repris après la remontée


# --- Doublons ------------------------------------------------------------------------------------------

def test_repeated_scans_and_rechecks_never_duplicate(scan_env):
    Session, queue, sid, _, d, put, scan, sc = scan_env
    put("a.mp4")
    scan()
    sc.advance(STABLE + 1)
    scan()                                                # le scan confirme…
    assert sc.confirm_pending() == 0                      # … la revérification n'a plus rien à faire
    for _ in range(3):
        sc.advance(STABLE + 1)
        scan()
        sc.confirm_pending()
    assert len(assets(Session, sid)) == 1 and index_tasks(queue) == 1


def test_file_written_by_ingest_not_duplicated(scan_env, tmp_path):
    """L'ingest écrit sur le stockage surveillé (nom caché puis renommage) et crée l'asset : le scanner le retrouve
    par sa clé (stockage + chemin), sans second asset ni seconde tâche d'indexation."""
    from mam.ingest.recorder import Recorder
    Session, queue, sid, fid, d, put, scan, sc = scan_env
    with Session() as s:
        s.get(Storage, sid).read_only = False
        s.commit()
    part = tmp_path / "x.part"
    part.write_bytes(b"\x47" * 1880)
    with Session() as s:
        r = IngestRecording(source_name="Plateau A", protocol="srt", folder_id=fid, status="finalizing",
                            local_path=str(part), asset_id=uuid.uuid4(), storage_id=sid, storage_subdir="Direct")
        s.add(r)
        s.commit()
        rid, aid = r.id, r.asset_id
    watch(Session, sid)
    assert Recorder(Session, None, queue, sc.settings, require_mount=False).finalize(rid) is True
    assert index_tasks(queue) == 1                        # tâche créée par l'ingest
    for _ in range(3):
        run_due(sc)
        sc.advance(STABLE + 1)
        scan()
    found = assets(Session, sid)
    assert len(found) == 1 and next(iter(found.values())).id == aid and index_tasks(queue) == 1
    with Session() as s:
        assert s.scalar(select(func.count()).select_from(StoragePendingFile)) == 0


@pytest.mark.parametrize("read_only", [True, False])
def test_all_folders_and_subfolders_watched_in_ro_and_rw(scan_env, read_only):
    """Lecture seule comme lecture/écriture : tous les dossiers et sous-dossiers du partage, à toute profondeur."""
    Session, queue, sid, fid, d, put, scan, sc = scan_env
    watch(Session, sid, read_only=read_only)
    for rel in ("racine.mp4", "A/a.mov", "A/B/b.mxf", "A/B/C/D/E/profond.mp4", "Été 2026/Plateau (1)/p.mp4"):
        put(rel)
    run_due(sc)
    sc.advance(STABLE + 1)
    run_due(sc)
    assert set(assets(Session, sid)) == {"racine.mp4", "A/a.mov", "A/B/b.mxf", "A/B/C/D/E/profond.mp4",
                                         "Été 2026/Plateau (1)/p.mp4"}


def test_folders_created_by_theia_are_not_watched(scan_env):
    """Dossiers créés par Theia exclus : destinations des ingests (source actuelle, ancien enregistrement, sous-dossier
    imbriqué) et dossiers cachés de travail. Un dossier au nom voisin (SRT2 / SRT) reste surveillé ; les assets créés
    par l'ingest dans un dossier exclu ne sont jamais marqués absents."""
    Session, queue, sid, fid, d, put, scan, sc = scan_env
    with Session() as s:
        s.get(Storage, sid).read_only = False
        s.add(IngestSource(name="Plateau A", protocol="srt", folder_id=fid, listen_port=9000, config={},
                           max_duration_seconds=3600, storage_id=sid, storage_subdir="SRT"))
        s.add(IngestRecording(source_name="ancien", protocol="mxl", folder_id=fid, status="completed",
                              storage_id=sid, storage_subdir="Prod/MXL"))
        s.add(Asset(title="ingest", filename="rec.mxf", mime_type="application/mxf", size_bytes=4, folder_id=fid,
                    storage_key=f"storages/{sid}/SRT/rec.mxf", storage_id=sid, location_path="SRT/rec.mxf"))
        s.commit()
    watch(Session, sid)
    for rel in ("SRT/a_la_main.mp4", "SRT/sous/x.mp4", "Prod/MXL/y.mxf", "Prod/MXL/z/w.mp4", ".theia-send-1/clip.mkv",
                "SRT2/garde.mp4", "Prod/garde.mp4", "Prod/MXL2/garde.mp4", "SRTx.mp4"):
        put(rel)
    for _ in range(2):
        run_due(sc)
        sc.advance(STABLE + 1)
    found = assets(Session, sid)
    assert set(found) == {"SRT/rec.mxf", "SRT2/garde.mp4", "Prod/garde.mp4", "Prod/MXL2/garde.mp4", "SRTx.mp4"}
    assert found["SRT/rec.mxf"].missing_since is None     # fichier de l'ingest jamais vu par le scan : pas « absent »
    with Session() as s:
        assert s.scalar(select(func.count()).select_from(StoragePendingFile)) == 0


def test_race_with_ingest_creating_the_same_asset(scan_env, monkeypatch):
    """L'ingest crée l'asset entre la lecture de la base et la création par le scanner : la contrainte unique est
    rattrapée (aucune erreur de scan, aucun doublon)."""
    Session, queue, sid, fid, d, put, scan, sc = scan_env
    put("Direct/srt.ts")
    scan()
    sc.advance(STABLE + 1)
    st = os.stat(d / "Direct/srt.ts")
    real_accept = sc._accept

    def accept(db, sid_, folder_id, rel, size, mtime, known):
        with Session() as other:                          # commit de l'ingest, dans une autre session
            other.add(Asset(title="ingest", filename="srt.ts", mime_type="video/mp2t", size_bytes=st.st_size,
                            storage_key=f"storages/{sid}/{rel}", folder_id=fid, storage_id=sid, location_path=rel,
                            location_mtime=st.st_mtime))
            other.commit()
        return real_accept(db, sid_, folder_id, rel, size, mtime, known)
    monkeypatch.setattr(sc, "_accept", accept)
    r = scan()
    assert r.status == "completed" and r.added == 0
    found = assets(Session, sid)
    assert len(found) == 1 and found["Direct/srt.ts"].title == "ingest" and index_tasks(queue) == 0


def test_race_on_insert_caught_by_unique_constraint(scan_env, monkeypatch):
    """Même course, mais l'asset de l'ingest n'apparaît qu'au moment de l'insertion : savepoint et reprise."""
    Session, queue, sid, fid, d, put, scan, sc = scan_env
    put("x.mxf")
    scan()
    sc.advance(STABLE + 1)
    from mam.storages import scanner as mod
    real_select = mod.select
    calls = {"n": 0}

    def blind_select(*a, **k):                            # la relecture ne voit pas encore l'asset de l'ingest
        stmt = real_select(*a, **k)
        if a and a[0] is Asset and calls["n"] == 0:
            calls["n"] += 1
            with Session() as other:
                other.add(Asset(title="ingest", filename="x.mxf", mime_type="application/mxf", size_bytes=4,
                                storage_key=f"storages/{sid}/x.mxf", folder_id=fid, storage_id=sid, location_path="x.mxf"))
                other.commit()
            return real_select(Asset).where(Asset.id == uuid.uuid4())
        return stmt
    monkeypatch.setattr(mod, "select", blind_select)
    with Session() as s:
        p = s.scalar(real_select(StoragePendingFile))
    accepted = sc.confirm_pending()
    assert accepted == 0 and p is not None
    assert len(assets(Session, sid)) == 1 and index_tasks(queue) == 0


# --- Fichiers source jamais modifiés -------------------------------------------------------------------

def test_source_files_never_modified(scan_env):
    Session, queue, sid, _, d, put, scan, sc = scan_env
    put("a.mxf", b"broadcast")
    put("Sous dossier/b.mov", b"rush")
    before = {p: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime) for p in d.rglob("*") if p.is_file()}
    for path in [d, d / "Sous dossier"]:
        os.chmod(path, 0o555)                             # partage en lecture seule
    try:
        watch(Session, sid)
        for _ in range(3):
            run_due(sc)
            sc.advance(STABLE + 121)
        assert len(assets(Session, sid)) == 2
    finally:
        for path in [d, d / "Sous dossier"]:
            os.chmod(path, 0o755)
    after = {p: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime) for p in d.rglob("*") if p.is_file()}
    assert after == before and sorted(x.name for x in d.rglob("*")) == ["Sous dossier", "a.mxf", "b.mov"]


# --- API -----------------------------------------------------------------------------------------------

def make_storage(api, state="mounted"):  # noqa: F811
    client, Session, queue, fake, folders, login, root = api
    with Session() as s:
        st = Storage(name="NAS", protocol="nfs", host="nas", share="/v", options={"version": "4.1"},
                     folder_id=folders["nas"], state=state)
        s.add(st)
        s.commit()
        return st.id


def test_api_activation_starts_initial_scan_and_shows_state(api):  # noqa: F811
    client, Session, queue, fake, folders, login, root = api
    sid = make_storage(api)
    h = login("admin")
    queue.r.set("mam:storage-mounter:heartbeat", str(time.time()))
    out = client.get("/storages", headers=h).json()["items"][0]
    assert out["watch_enabled"] is False and out["watch"]["state"] == "off"
    r = client.patch(f"/storages/{sid}", headers=h, json={"watch_enabled": True, "watch_interval_seconds": 300})
    assert r.status_code == 200, r.text
    w = r.json()["watch"]
    assert r.json()["watch_enabled"] is True and w["state"] == "scanning" and w["label"] == "Scan initial en cours"
    assert w["interval_seconds"] == 300 and w["since"]
    assert r.json()["last_scan"]["trigger"] == "watch_start"
    # pas de second scan initial si on réactive pendant qu'il attend
    client.patch(f"/storages/{sid}", headers=h, json={"watch_enabled": False})
    client.patch(f"/storages/{sid}", headers=h, json={"watch_enabled": True})
    with Session() as s:
        assert s.scalar(select(func.count()).where(StorageScan.storage_id == sid, StorageScan.status == "pending")) == 1
        p = StoragePendingFile(storage_id=sid, path="lock.mxf", size=1, mtime=1.0, observed_at=datetime.now(timezone.utc),
                               note="lecture impossible : Permission denied")
        s.add(p)
        s.execute(StorageScan.__table__.update().values(status="completed"))
        s.commit()
    w = client.get("/storages", headers=h).json()["items"][0]["watch"]
    assert w["state"] == "active" and w["pending_files"] == 1 and w["unreadable"] == ["lock.mxf"]


def test_api_watch_interrupted_when_unmounted_and_validation(api):  # noqa: F811
    client, Session, queue, fake, folders, login, root = api
    sid = make_storage(api, state="error")
    h = login("admin")
    queue.r.set("mam:storage-mounter:heartbeat", str(time.time()))
    r = client.patch(f"/storages/{sid}", headers=h, json={"watch_enabled": True})
    assert r.status_code == 200 and r.json()["watch"]["state"] == "interrupted"
    assert "reconnexion" in r.json()["watch"]["message"] and r.json()["last_scan"] is None   # scan à la reconnexion
    assert client.patch(f"/storages/{sid}", headers=h, json={"watch_interval_seconds": 10}).status_code == 422
    assert client.patch(f"/storages/{sid}", headers=h, json={"scan_paused": True}).json()["watch"]["state"] == "paused"


def test_api_archived_storage(api):  # noqa: F811
    client, Session, queue, fake, folders, login, root = api
    sid, h = make_storage(api), login("admin")
    assert client.patch(f"/storages/{sid}", headers=h, json={"archived": True}).json()["archived"] is True
    r = client.patch(f"/storages/{sid}", headers=h, json={"tags": ["ply"], "read_only": False})
    assert r.json()["playout"] is True and r.json()["archived"] is False                  # un playout n'est jamais indexé


def test_api_only_admins_toggle_watch(api):  # noqa: F811
    client, Session, queue, fake, folders, login, root = api
    sid = make_storage(api)
    r = client.patch(f"/storages/{sid}", headers=login("lecteur"), json={"watch_enabled": True})
    assert r.status_code == 403
    with Session() as s:
        assert s.get(Storage, sid).watch_enabled is False
    items = client.get("/storages", headers=login("lecteur")).json()["items"]
    assert items and items[0]["watch"]["state"] == "off" and items[0]["can_manage"] is False


def test_scanner_thread_survives_database_down_at_startup(monkeypatch):
    """Swarm démarre les services sans ordre : PostgreSQL injoignable au lancement de l'indexer ne doit pas tuer le
    fil des scans (constaté sur un Swarm réel à deux nœuds : scans restés « pending »)."""
    import threading
    calls = {"recover": 0, "loop": 0}
    stop = threading.Event()
    sc = Scanner.__new__(Scanner)

    def recover():
        calls["recover"] += 1
        if calls["recover"] == 1:
            raise OSError("failed to resolve host 'postgres'")

    def schedule_due():
        calls["loop"] += 1
        if calls["loop"] >= 2:
            stop.set()
    monkeypatch.setattr(sc, "recover", recover, raising=False)
    monkeypatch.setattr(sc, "schedule_due", schedule_due, raising=False)
    monkeypatch.setattr(sc, "run_pending", lambda: None, raising=False)
    monkeypatch.setattr(sc, "confirm_pending", lambda: None, raising=False)
    sc.run_forever(stop, interval=0)
    assert calls == {"recover": 2, "loop": 2}           # reprise refaite une fois la base revenue, puis boucle normale


@pytest.mark.skipif(os.geteuid() == 0, reason="root lit un dossier 000")
def test_folder_unreadable_during_scan_never_marks_its_files_missing(scan_env):
    """Production : partage remonté pendant un scan, « live : Host is down » sur un sous-dossier, et ses 6 fichiers
    marqués absents alors qu'ils étaient là. Un dossier illisible n'a pas été vu : rien n'y est conclu."""
    Session, queue, sid, _, d, put, scan, sc = scan_env
    put("live/a.mp4")
    put("b.mp4")
    put("c.mp4")
    watch(Session, sid)
    run_due(sc)
    sc.advance(STABLE + 1)
    run_due(sc)
    assert set(assets(Session, sid)) == {"live/a.mp4", "b.mp4", "c.mp4"}
    os.remove(d / "c.mp4")                                # vraie suppression, à côté du dossier illisible
    os.chmod(d / "live", 0)
    try:
        sc.advance(121)
        run_due(sc)
    finally:
        os.chmod(d / "live", 0o755)
    found = assets(Session, sid)
    assert found["live/a.mp4"].missing_since is None      # illisible : non vu, donc pas absent
    assert found["c.mp4"].missing_since is not None       # réellement supprimé : absent
    assert "live" in (last_scan(Session, sid).errors or [""])[0]
    os.chmod(d, 0)                                        # racine illisible : aucune conclusion
    try:
        sc.advance(121)
        run_due(sc)
    finally:
        os.chmod(d, 0o755)
    assert assets(Session, sid)["b.mp4"].missing_since is None
