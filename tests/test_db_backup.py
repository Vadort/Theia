"""Sauvegardes de la base planifiées depuis Paramètres : créneaux, destinations, rotation, reprises, droits."""
import os
import stat
import uuid
from datetime import datetime, timedelta, timezone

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
    (d / "pg_restore").write_text('#!/bin/sh\ngrep -q DUMP "$2" && echo "1; 0 1 TABLE DATA public assets mam"\n')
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
    return {"enabled": True, "time": "02:30", "storage_id": str(nas), "folder": "sauvegardes/base", "keep": 2, **kw}


def _files(tmp_path, nas):
    d = tmp_path / str(nas) / "sauvegardes/base"
    return sorted(os.listdir(d)) if d.is_dir() else []


def test_slots_local_time_days_and_dst():
    cfg = {**dbbackup.DEFAULTS, "enabled": True, "storage_id": "x"}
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
    clock.now = datetime.now(UTC) + timedelta(days=1)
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
    with Session() as s:
        for kind, dest in (("target", "disparue"), ("storage", str(uuid.uuid4()))):
            s.add(DbBackup(origin="manual", destination=kind, destination_id=dest, destination_name="X", folder="b",
                           path="b/x.dump", status="deleting", attempts=0))
        s.commit()
    while worker.poll():
        pass
    with Session() as s:
        assert s.query(DbBackup).count() == 0
