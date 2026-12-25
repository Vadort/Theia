"""Statistiques d'activité (relevé, suppression d'un média, rapport) et journal de diffusion du playout (lecture, rapprochement, API)."""
import subprocess
import sys
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import func, select

from mam import activity_stats, airlog
from mam.models import ActivityEvent, AirEvent, AppSetting, Asset, AssetStatus, SendJob, Storage, StorageDay, WorkflowMediaJob
from tests.test_workflows import add_asset, grant, world  # noqa: F401

NOW = datetime(2026, 12, 25, 12, tzinfo=timezone.utc)
CFG = dict(airlog.DEFAULTS)


def _storage(s, ids):
    row = Storage(name="ply", protocol="nfs", host="nas", share="/x", folder_id=ids["rushes"], tags=["ply"])
    s.add(row)
    s.flush()
    return row


def test_hours_are_kept_after_deletion(world):
    client, Session, h, ids = world
    with Session() as s:
        a = s.get(Asset, uuid.UUID(str(add_asset(Session, ids['rushes']))))
        a.status, a.duration_seconds, a.size_bytes, a.created_at = AssetStatus.INDEXED, 3600.0, 1000, NOW - timedelta(days=40)
        s.add(SendJob(asset_id=a.id, storage_id=_storage(s, ids).id, filename="x.mxf", status="done", finished_at=NOW, clip_in=10.0, clip_out=70.0, bytes_total=50))
        s.add(WorkflowMediaJob(kind="deliver", status="done", asset_id=a.id, finished_at=NOW, result={"size": 7}))
        s.add(WorkflowMediaJob(kind="deliver", status="failed", asset_id=a.id))
        s.commit()
        assert activity_stats.collect(s, NOW) >= 4
        assert activity_stats.collect(s, NOW + timedelta(minutes=10)) == 0            # rien en double
        s.delete(a)
        s.commit()
        activity_stats.collect(s, NOW + timedelta(days=1))
        r = activity_stats.report(s, 3, date(2026, 12, 26))
    assert r["months"] == ["2026-10", "2026-11", "2026-12"]
    rows = {x["month"]: x for x in r["rows"]}
    assert rows["2026-11"]["ingested"] == {"count": 1, "seconds": 3600.0, "bytes": 1000}
    assert rows["2026-12"]["delivered"] == {"count": 2, "seconds": 3660.0, "bytes": 57}


def test_derived_media_are_not_ingested_twice(world):
    client, Session, h, ids = world
    first, second = add_asset(Session, ids['rushes']), add_asset(Session, ids['rushes'])
    with Session() as s:
        a, b = s.get(Asset, uuid.UUID(str(first))), s.get(Asset, uuid.UUID(str(second)))
        for x in (a, b):
            x.status, x.duration_seconds = AssetStatus.INDEXED, 100.0
        b.origin_id, b.storage_key = a.id, a.storage_key                              # copie virtuelle : même fichier
        s.commit()
        activity_stats.collect(s, NOW)
        assert s.scalar(select(func.count()).select_from(ActivityEvent).where(ActivityEvent.ref_id == b.id)) == 0
        assert s.scalar(select(func.sum(StorageDay.seconds))) == 100.0


def test_months_and_rights(world):
    client, Session, h, ids = world
    assert activity_stats.months_back(date(2026, 2, 3), 3) == ["2025-12", "2026-01", "2026-02"]
    assert client.get("/stats/activity", headers=h["bob"]).status_code == 403
    assert client.get("/air-events/report?start=2026-12-01&end=2026-12-31", headers=h["bob"]).status_code == 403
    with Session() as s:
        grant(s, ids["bob"], "stats.view")
        s.commit()
    r = client.get("/stats/activity?months=6", headers=h["bob"])
    assert r.status_code == 200 and len(r.json()["months"]) == 6
    assert client.get("/air-events/report?start=2026-12-31&end=2026-12-01", headers=h["bob"]).status_code == 422
    assert client.post("/air-events/import", headers=h["bob"], files={"file": ("a.csv", b"x")}).status_code == 403


CSV = b"""Playout log v2
Date;Start Time;Duration;House ID;Title;Channel;Status
2026-12-24;20:00:00:12;00:01:30:00;ABC123.mxf;Sujet;Theia 1;Aired
2026-12-24;23:59:30:00;00:00:30:00;pub.mxf;Pub;Theia 1;Aborted
2026-12-25;00:00:00:00;00:00:00:00;pub.mxf;Pub;Theia 1;Failed
;;;;;;
"""


def test_formats():
    events, skipped = airlog.parse(CSV, "a.csv", CFG)
    assert skipped == 0 and [e["status"] for e in events] == ["aired", "partial", "failed"]
    assert events[0]["started_at"] == datetime(2026, 12, 24, 19, 0, 0, 480000, tzinfo=timezone.utc) and events[0]["duration"] == 90
    # Sans date par ligne : date du nom du fichier, et lendemain après minuit
    night = b"time,file\n23:50:00,a.mov\n00:10:00,b.mov\n00:20:00,c.mov\n"
    days = [e["started_at"].astimezone(airlog.ZoneInfo("Europe/Paris")).day for e in airlog.parse(night, "asrun_2026-12-24.csv", CFG)[0]]
    assert days == [24, 25, 25]
    broadcast = b"date\tstart\tend\tid\n24/12/2026\t25:30:00\t25:31:00\tx\n"
    e = airlog.parse(broadcast, "x", CFG)[0][0]
    assert e["started_at"] == datetime(2026, 12, 25, 0, 30, tzinfo=timezone.utc) and e["duration"] == 60
    xml = "<?xml version='1.0' encoding='UTF-16'?><l xmlns='u'><ev><startTime>2026-12-24T20:00:00Z</startTime><duration>5,5</duration><clipName>é</clipName></ev></l>".encode("utf-16")
    e = airlog.parse(xml, "x.xml", CFG)[0][0]
    assert e["started_at"].hour == 20 and e["duration"] == 5.5 and e["house_id"] == "é"
    own = {**CFG, "columns": {"start": "Quand", "house_id": "Quoi"}}
    assert airlog.parse(b"Quand;Quoi;id\n2026-12-24 08:00:00;m.mxf;9\n", "x", own)[0][0]["house_id"] == "m.mxf"
    for bad in (b"", b"bonjour", b"<!DOCTYPE a><a/>", b"<a>", b"<a/>", "<!DOCTYPE a><a/>".encode("utf-16-le"), b"time,file\n10:00:00,a.mov\n"):
        if bad:
            with pytest.raises(airlog.AirlogError):
                airlog.parse(bad, "x.csv", CFG)


def test_matching_and_reading_again(world):
    client, Session, h, ids = world
    aid = uuid.UUID(str(add_asset(Session, ids['rushes'])))
    with Session() as s:
        a = s.get(Asset, aid)
        a.code = "ABC123"
        s.add(SendJob(asset_id=aid, storage_id=_storage(s, ids).id, filename="PUB.mxf", status="done"))
        grant(s, ids["alice"], "settings.manage")
        grant(s, ids["alice"], "stats.view")
        s.commit()
    up = lambda data: client.post("/air-events/import", headers=h["alice"], files={"file": ("asrun.csv", data, "text/csv")})  # noqa: E731
    assert up(CSV).json() == {"read": 3, "added": 3, "matched": 3, "skipped": 0}
    more = CSV + b"2026-12-25;08:00:00:00;00:00:10:00;inconnu.mxf;=cmd();Theia 1;Aired\n"
    assert up(more).json() == {"read": 4, "added": 1, "matched": 0, "skipped": 0}     # journal qui grossit
    assert up(b"n'importe quoi").status_code == 422
    r = client.get(f"/assets/{aid}/air-events", headers=h["alice"]).json()
    assert r["count"] == 2 and r["seconds"] == 120 and [x["status"] for x in r["items"]] == ["failed", "partial", "aired"]
    rep = client.get("/air-events/report?start=2026-12-24&end=2026-12-25", headers=h["alice"]).json()
    assert (rep["total"], rep["unknown"], rep["failed"]) == (3, 1, 1) and rep["items"][0]["code"] == "ABC123" and rep["items"][0]["count"] == 2
    csv = client.get("/air-events/report.csv?start=2026-12-24&end=2026-12-25", headers=h["alice"])
    assert "'=cmd()" in csv.text and csv.text.startswith("\ufeff") and "2026-12-24 20:00:00" in csv.text
    # Média arrivé après son passage : rattaché à la relecture
    late = uuid.UUID(str(add_asset(Session, ids['rushes'])))
    with Session() as s:
        s.get(Asset, late).filename = "inconnu.mxf"
        s.commit()
    assert up(more).json()["added"] == 0
    assert client.get(f"/assets/{late}/air-events", headers=h["alice"]).json()["count"] == 1
    # Deux médias du même nom : aucun plutôt qu'un faux
    with Session() as s:
        s.get(Asset, uuid.UUID(str(add_asset(Session, ids['rushes'])))).filename = "inconnu.mxf"
        s.commit()
        assert airlog.find_asset(s, "D:\\media\\inconnu.mxf") is None


def test_watched_folder_and_settings(world, tmp_path):
    client, Session, h, ids = world
    with Session() as s:
        grant(s, ids["alice"], "settings.manage")
        sid = str(_storage(s, ids).id)
        s.commit()
    put = lambda **k: client.put("/settings/airlog", headers=h["alice"], json={"enabled": True, "storage_id": sid, "path": "logs"} | k)  # noqa: E731
    for bad in ({"path": ""}, {"path": "../x"}, {"timezone": "Mars/Base"}, {"storage_id": str(uuid.uuid4())}):
        assert put(**bad).status_code == 422, bad
    watch = airlog.AirlogWatcher(Session, str(tmp_path), require_mount=False)
    assert watch.poll() == 0                                                          # désactivé
    r = put()
    assert r.status_code == 200 and r.json()["storages"][0]["name"] == "ply"
    assert watch.poll() == 0 and "introuvable" in client.get("/settings/airlog", headers=h["alice"]).json()["error"]
    logs = tmp_path / sid / "logs"
    logs.mkdir(parents=True)
    (logs / "asrun.csv").write_bytes(CSV)
    (logs / "faux.csv").write_bytes(b"rien")
    assert watch.poll() == 3 and watch.poll() == 0
    out = client.get("/settings/airlog", headers=h["alice"]).json()
    assert out["last_added"] == 3 and "faux.csv" in out["error"]
    with (logs / "asrun.csv").open("ab") as f:
        f.write(b"2026-12-25;09:00:00:00;00:00:10:00;z.mxf;Z;Theia 1;Aired\n")
    assert watch.poll() == 1


@pytest.mark.parametrize("extra", [[], ["--xml"]])
def test_playout_simulator_is_read_by_theia(tmp_path, extra):
    media = tmp_path / "media"
    media.mkdir()
    (media / "ABC123_sujet.mxf").write_bytes(b"")
    (media / "l'été & co.mov").write_bytes(b"")
    script = Path(__file__).parents[1] / "scripts/simulators/playout.py"
    subprocess.run([sys.executable, str(script), "--media", str(media), "--log", str(tmp_path / "l"), "--day", "2026-12-24", "--count", "40", "--faults", "30", *extra], check=True)
    f = next((tmp_path / "l").iterdir())
    events, skipped = airlog.parse(f.read_bytes(), f.name, CFG)
    assert len(events) == 40 and skipped == 0 and {e["house_id"] for e in events} == {"ABC123_sujet.mxf", "l'été & co.mov"}
