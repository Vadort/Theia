"""Sauvegardes de la base planifiées depuis Paramètres : créneaux, destinations, rotation, reprises, droits."""
import os
import stat
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from mam import dbbackup
from mam.dbbackup import DbBackups, last_slot, next_slot
from mam.models import AppSetting, DbBackup, Storage, User, Workflow
from tests.test_workflow_media import add_storage, media_world  # noqa: F401
from tests.test_workflows import world  # noqa: F401

UTC = timezone.utc


class Clock:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)

    def __call__(self):
        return self.now


@pytest.fixture
def tools(tmp_path, monkeypatch):
    """Faux pg_dump / pg_restore : écrivent et relisent un fichier ; mot de passe attendu dans l'environnement seulement."""
    d = tmp_path / "pgbin"
    d.mkdir()
    (d / "pg_dump").write_text('#!/bin/sh\n[ -e "$(dirname "$0")/fail" ] && { echo "connexion refusée" >&2; exit 1; }\n'
                               'case "$*" in *motdepasse*) exit 9;; esac\n[ "$PGPASSWORD" = motdepasse ] || exit 8\necho DUMP > "$4"\n')
    (d / "pg_restore").write_text('#!/bin/sh\nfor f; do :; done\n'
                                 'if [ "$1" = --list ]; then grep -q DUMP "$f" && echo "1; 0 1 TABLE DATA public assets mam"\n'
                                 'else [ ! -e "$(dirname "$0")/abime" ] || { echo "could not uncompress data" >&2; exit 1; }; fi\n')
    for f in d.iterdir():
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(dbbackup, "PG_BIN", str(d))
    return d


@pytest.fixture
def backup_world(media_world, tools):
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    with Session() as s:
        s.get(User, ids["alice"]).is_admin = True
        s.commit()
    clock = Clock()
    nas = add_storage(Session, ids, tmp_path)
    worker = DbBackups(runner(), "postgresql+psycopg://mam:motdepasse@db/mam", str(tmp_path), clock=clock)
    return client, Session, h, tmp_path, nas, worker, clock, tools


def _config(nas, **kw):
    return {"enabled": True, "local": False, "time": "02:30", "storage_id": str(nas), "folder": "sauvegardes/base", "keep": 2, **kw}


def _files(tmp_path, nas):
    d = tmp_path / str(nas) / "sauvegardes/base"
    return sorted(os.listdir(d)) if d.is_dir() else []


def test_slots_local_time_days_and_dst():
    cfg = {**dbbackup.DEFAULTS, "local": False, "enabled": True, "storage_id": "x"}
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)                                 # mardi
    assert last_slot(cfg, now) == datetime(2026, 12, 22, 1, 30, tzinfo=UTC)
    assert next_slot(cfg, now) == datetime(2026, 12, 23, 1, 30, tzinfo=UTC)
    assert next_slot({**cfg, "days": [6]}, now) == datetime(2026, 12, 27, 1, 30, tzinfo=UTC)
    assert last_slot({**cfg, "days": [1]}, now - timedelta(hours=11)) == datetime(2026, 12, 15, 1, 30, tzinfo=UTC)
    summer = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
    assert last_slot(cfg, summer).hour == 0                                          # 02:30 à Paris en été
    hours = {**cfg, "mode": "hours", "every_hours": 6}
    assert next_slot(hours, now) == datetime(2026, 12, 22, 17, 0, tzinfo=UTC)
    assert next_slot({**cfg, "enabled": False}, now) is None
    only = {**cfg, "enabled": False, "local": True}                                  # destination enregistrée, mais décochée
    assert [p["destination"] for p in dbbackup.plans(only, scheduled=False)] == ["local"]
    assert next_slot({**cfg, "enabled": False, "local": True}, now) == datetime(2026, 12, 23, 1, 30, tzinfo=UTC)


def test_schedule_runs_once_per_slot_rotates_and_catches_up(backup_world):
    client, Session, h, tmp, nas, worker, clock, tools = backup_world
    assert client.put("/settings/db-backup", headers=h["alice"], json=_config(nas)).status_code == 200
    with Session() as s:                                                             # réglage antérieur à l'horloge du test
        row = s.get(AppSetting, dbbackup.SETTING_KEY)
        row.value = {**row.value, "since": "2026-12-22T11:00:00+00:00"}
        s.commit()
    assert worker.poll() is False                                                    # créneau de la nuit passée : non rattrapé
    clock.now += timedelta(days=3)                                                   # machine en veille 3 jours : une seule sauvegarde
    assert worker.poll() is True and worker.poll() is False
    assert len(_files(tmp, nas)) == 1
    for _ in range(3):
        clock.now += timedelta(days=1)
        while worker.poll():
            pass
    files = _files(tmp, nas)
    assert len(files) == 2 and all(f.endswith(".dump") for f in files)               # rotation : 2 gardées, rien de partiel
    with Session() as s:
        rows = list(s.scalars(select(DbBackup)))
        assert [r.status for r in rows] == ["done", "done"] and rows[0].tables == 1 and len(rows[0].sha256) == 64
    assert not [x for x in os.listdir(tmp) if x.startswith(dbbackup.TMP_PREFIX)]


def test_manual_backup_delete_and_rights(backup_world):
    client, Session, h, tmp, nas, worker, clock, tools = backup_world
    url = "/settings/db-backup"
    assert client.get(url, headers=h["bob"]).status_code == 403
    assert client.post(f"{url}/run", headers=h["bob"]).status_code == 403
    client.put(url, headers=h["alice"], json={"local": False})
    assert client.post(f"{url}/run", headers=h["alice"]).status_code == 409           # aucune destination
    assert client.put(url, headers=h["alice"], json=_config(nas, enabled=False)).status_code == 200
    assert client.post(f"{url}/run", headers=h["alice"]).status_code == 202
    assert client.post(f"{url}/run", headers=h["alice"]).status_code == 409           # déjà demandée
    assert worker.poll() is True
    b = client.get(url, headers=h["alice"]).json()["backups"][0]
    assert b["status"] == "done" and b["origin"] == "manual" and b["size"] == 5 and b["path"].startswith("sauvegardes/base/")
    assert client.delete(f"{url}/backups/{b['id']}", headers=h["alice"]).status_code == 200
    assert worker.poll() is True and _files(tmp, nas) == []
    assert client.get(url, headers=h["alice"]).json()["backups"] == []
    assert client.delete(f"{url}/backups/{uuid.uuid4()}", headers=h["alice"]).status_code == 404


def test_failure_retried_three_times_then_reported(backup_world):
    client, Session, h, tmp, nas, worker, clock, tools = backup_world
    client.put("/settings/db-backup", headers=h["alice"], json=_config(nas))
    (tools / "fail").touch()
    clock.now = (datetime.now(UTC) + timedelta(days=2)).replace(hour=12)              # loin du créneau de 02:30, quelle que soit l'heure du test
    for i in range(3):
        assert worker.poll() is True
        assert worker.poll() is False                                                # pas avant 10 minutes
        clock.now += timedelta(minutes=11)
    assert worker.poll() is False
    with Session() as s:
        row = s.scalar(select(DbBackup))
        assert row.status == "failed" and row.attempts == 3 and "connexion refusée" in row.error
        assert "motdepasse" not in row.error
    assert _files(tmp, nas) == []


def test_damaged_backup_is_never_stored(backup_world):
    """Sommaire lisible mais données abîmées : seule la lecture complète le voit."""
    client, Session, h, tmp, nas, worker, clock, tools = backup_world
    client.put("/settings/db-backup", headers=h["alice"], json=_config(nas))
    (tools / "abime").touch()
    clock.now = datetime.now(UTC) + timedelta(days=1)
    assert worker.poll() is True
    with Session() as s:
        row = s.scalar(select(DbBackup))
        assert row.status == "pending" and "could not uncompress data" in row.error
    assert _files(tmp, nas) == []


def test_interrupted_backup_is_resumed(backup_world):
    client, Session, h, tmp, nas, worker, clock, tools = backup_world
    client.put("/settings/db-backup", headers=h["alice"], json=_config(nas, enabled=False))
    client.post("/settings/db-backup/run", headers=h["alice"])
    assert worker._claim() is not None and worker.poll() is False                    # en cours ailleurs
    clock.now += timedelta(minutes=16)
    assert worker.poll() is True
    assert len(_files(tmp, nas)) == 1


def test_remote_destination_and_usage_protected(backup_world, monkeypatch):
    from mam.workflows import transfer
    client, Session, h, tmp, nas, worker, clock, tools = backup_world
    monkeypatch.setenv("MAM_SECRET_KEY", "k" * 40)
    target = {"id": "nuage", "name": "Nuage", "kind": "s3", "bucket": "b", "base_path": "theia"}
    r = client.put("/settings/delivery-targets", headers=h["alice"], json={"items": [target]})
    assert r.status_code == 200, r.text
    r = client.put("/settings/db-backup", headers=h["alice"], json=_config(nas, destination="target", target_id="nuage", storage_id=None, enabled=False))
    assert r.status_code == 200, r.text
    store = {}

    class Remote:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def put(self, reader, path, size, conflict, report=None): store[path] = reader.read()
        def exists(self, path): return path in store
        def delete(self, path): del store[path]
    monkeypatch.setattr(transfer, "connect", lambda t, trust_any=False: Remote())
    client.post("/settings/db-backup/run", headers=h["alice"])
    assert worker.poll() is True
    assert [k.startswith("theia/sauvegardes/base/theia-base-") for k in store] == [True] and list(store.values()) == [b"DUMP\n"]
    r = client.put("/settings/delivery-targets", headers=h["alice"], json={"items": []})
    assert r.status_code == 409 and dbbackup.USAGE_LABEL in r.text


def test_validation_and_folder_never_indexed(backup_world):
    from mam.storages.scanner import theia_dirs
    client, Session, h, tmp, nas, worker, clock, tools = backup_world
    url = "/settings/db-backup"
    with Session() as s:
        s.get(Storage, nas).read_only = True
        s.commit()
    for bad, field in ((_config(nas), "storage_id"), (_config(nas, folder=""), "folder"), (_config(nas, folder="a/../b"), "folder"),
                       (_config(nas, days=[]), "days"), (_config(nas, time="25:00"), "time"), (_config(nas, timezone="Mars/Base"), "timezone"),
                       (_config(nas, destination="target", target_id="x"), "target_id"), (_config(nas, every_hours=5), "every_hours")):
        r = client.put(url, headers=h["alice"], json=bad)
        assert r.status_code == 422 and field in r.text, (field, r.text)
    with Session() as s:
        s.get(Storage, nas).read_only = False
        s.commit()
    assert client.put(url, headers=h["alice"], json=_config(nas)).status_code == 200
    with Session() as s:
        assert "sauvegardes/base" in theia_dirs(s, nas)
        s.add(Workflow(name="Entrées", enabled=True, graph={"nodes": [], "edges": []}, trigger={
            "brick": "folder.watch", "params": {"storage_id": str(nas), "path": "entrees"}}))
        s.commit()
    r = client.put(url, headers=h["alice"], json=_config(nas, folder="Entrees/base"))      # dossier déjà surveillé
    assert r.status_code == 422 and "Watch folder" in r.text


def test_metrics_report_late_and_failed_backups(backup_world):
    from mam.metrics import StateCollector
    client, Session, h, tmp, nas, worker, clock, tools = backup_world
    client.put("/settings/db-backup", headers=h["alice"], json=_config(nas))

    def read(now):
        with Session() as db:
            return {f.name: f.samples[0].value for f in StateCollector(Session, None)._backup_metrics(db, now.timestamp()) if f.samples}
    got = read(datetime.now(UTC))
    assert got == {"mam_db_backup_enabled": 1, "mam_db_backup_last_failed": 0, "mam_db_backup_late_seconds": 0}
    clock.now = datetime.now(UTC) + timedelta(days=1, hours=1)
    assert read(clock.now)["mam_db_backup_late_seconds"] > 0
    worker.poll()
    assert read(clock.now)["mam_db_backup_late_seconds"] == 0


def test_delete_when_destination_no_longer_exists(backup_world):
    client, Session, h, tmp, nas, worker, clock, tools = backup_world
    client.put("/settings/db-backup", headers=h["alice"], json={"local": False})
    with Session() as s:
        for kind, dest in (("target", "disparue"), ("storage", str(uuid.uuid4()))):
            s.add(DbBackup(origin="manual", destination=kind, destination_id=dest, destination_name="X", folder="b",
                           path="b/x.dump", status="deleting", attempts=0))
        s.commit()
    while worker.poll():
        pass
    with Session() as s:
        assert s.query(DbBackup).count() == 0


@pytest.fixture
def local_volume(tmp_path, monkeypatch):
    root = tmp_path / "DB_PGSQL"
    root.mkdir()
    mounted = {"yes": True}
    monkeypatch.setattr(dbbackup, "LOCAL_ROOT", str(root))
    monkeypatch.setattr(dbbackup.os.path, "ismount", lambda p: mounted["yes"] and p == str(root))
    return root, mounted


def _drain(worker):
    while worker.poll():
        pass


def test_local_copy_is_on_by_default_and_can_be_turned_off(backup_world, local_volume):
    client, Session, h, tmp, nas, worker, clock, tools = backup_world
    url, (root, _) = "/settings/db-backup", local_volume
    out = client.get(url, headers=h["alice"]).json()
    assert out["config"]["local"] is True and out["config"]["enabled"] is False and out["next_at"]
    _drain(worker)                                                                   # aucun réglage : première copie aussitôt
    (name,) = os.listdir(root / "BACKUP")
    b = client.get(url, headers=h["alice"]).json()["backups"][0]
    assert b["status"] == "done" and b["path"] == f"BACKUP/{name}" and "DB_PGSQL" in b["destination_name"]
    assert stat.S_IMODE(os.stat(root / "BACKUP" / name).st_mode) == 0o600
    off = client.put(url, headers=h["alice"], json={"local": False}).json()
    assert off["config"]["local"] is False and off["next_at"] is None
    clock.now += timedelta(days=2)
    assert worker.poll() is False and os.listdir(root / "BACKUP") == [name]           # copies déjà faites gardées
    assert client.post(f"{url}/run", headers=h["alice"]).status_code == 409


def test_local_copy_and_other_destination_run_and_rotate_separately(backup_world, local_volume):
    client, Session, h, tmp, nas, worker, clock, tools = backup_world
    url, (root, mounted) = "/settings/db-backup", local_volume
    assert client.put(url, headers=h["alice"], json=_config(nas, local=True)).status_code == 200
    with Session() as s:
        row = s.get(AppSetting, dbbackup.SETTING_KEY)
        row.value = {**row.value, "since": "2026-12-22T11:00:00+00:00"}
        s.commit()
    for _ in range(4):
        clock.now += timedelta(days=1)
        _drain(worker)
    assert len(os.listdir(root / "BACKUP")) == 2 and len(_files(tmp, nas)) == 2       # « garder 2 », de chaque côté
    # Volume non monté : la copie locale échoue avec un message clair, l'autre se fait quand même.
    mounted["yes"] = False
    clock.now += timedelta(hours=1)
    assert client.post(f"{url}/run", headers=h["alice"]).status_code == 202
    _drain(worker)
    got = {b["destination_name"]: b for b in client.get(url, headers=h["alice"]).json()["backups"] if b["origin"] == "manual"}
    local = got.pop(dbbackup.LOCAL_NAME)
    assert local["status"] == "failed" and "dossier DB_PGSQL non monté" in local["error"]
    assert [b["status"] for b in got.values()] == ["done"]
    from mam.metrics import StateCollector
    with Session() as s:                                                             # la réussite de l'une ne cache pas l'échec de l'autre
        m = {f.name: f.samples[0].value for f in StateCollector(Session, None)._backup_metrics(s, clock.now.timestamp()) if f.samples}
    assert m["mam_db_backup_last_failed"] == 1 and m["mam_db_backup_enabled"] == 1


def test_only_one_media_server_handles_local_copies(backup_world, local_volume):
    client, Session, h, tmp, nas, worker, clock, tools = backup_world
    url, (root, _) = "/settings/db-backup", local_volume
    other = DbBackups(worker.runner, worker.database_url, str(tmp), clock=clock, local=False)
    assert client.post(f"{url}/run", headers=h["alice"]).status_code == 202
    assert other.poll() is False and not (root / "BACKUP").exists()
    # Service db-backup (Swarm) : le volume seulement, sans stockages montés.
    only = DbBackups(SimpleNamespace(session=Session), worker.database_url, str(root), clock=clock, remote=False)
    with Session() as s:
        s.add(DbBackup(origin="manual", destination="storage", destination_id=str(nas), destination_name="X", folder="b", status="pending"))
        s.commit()
    _drain(only)
    assert len(os.listdir(root / "BACKUP")) == 2 and os.listdir(root) == ["BACKUP"] and _files(tmp, nas) == []
    _drain(worker)
    for b in client.get(url, headers=h["alice"]).json()["backups"]:
        client.delete(f"{url}/backups/{b['id']}", headers=h["alice"])
    _drain(other)                                                                    # supprime l'autre copie, pas les locales
    assert _files(tmp, nas) == [] and len(os.listdir(root / "BACKUP")) == 2
    _drain(worker)
    assert os.listdir(root / "BACKUP") == [] and worker.poll() is False               # créneau supprimé : pas refait
