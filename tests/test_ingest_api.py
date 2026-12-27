"""API Ingest : configuration des sources réservée aux administrateurs, validation des paramètres SRT,
phrase secrète jamais renvoyée ni journalisée, suivi limité aux dossiers lisibles, relance sans doublon."""
import logging
import time
import uuid

import pytest

from mam.auth import hash_password
from mam.ingest import HEARTBEAT_KEY
from mam.models import Asset, FolderGrant, FolderRole, IngestRecording, IngestSource, User
from mam.permissions import create_folder

PASSWORD = "mot de passe solide"
SECRET = "phrase-secrete-srt-42"


@pytest.fixture
def world(ctx, monkeypatch):
    monkeypatch.setenv("INGEST_PORT_MIN", "9000")
    monkeypatch.setenv("INGEST_PORT_MAX", "9003")
    client, storage, Session, queue = ctx
    with Session() as s:
        people = {}
        for name, admin in (("admin", True), ("contrib", False), ("lecteur", False), ("autre", False)):
            people[name] = User(email=f"{name}@example.org", password_hash=hash_password(PASSWORD), is_admin=admin)
            s.add(people[name])
        s.flush()
        direct = create_folder(s, "Direct", None)
        prive = create_folder(s, "Privé", None)
        s.add_all([FolderGrant(folder_id=direct.id, user_id=people["contrib"].id, role=FolderRole.EDITOR),
                   FolderGrant(folder_id=direct.id, user_id=people["lecteur"].id, role=FolderRole.READER)])
        s.commit()
        folders = {"direct": direct.id, "prive": prive.id}

    def login(name):
        r = client.post("/auth/login", json={"email": f"{name}@example.org", "password": PASSWORD})
        return {"Authorization": f"Bearer {r.json()['access_token']}"}
    return client, Session, queue, folders, login


def body(fid, **over):
    b = {"name": "Plateau A", "protocol": "srt", "folder_id": str(fid),
         "config": {"port": 9000, "latency_ms": 200, "key_length": 16, "passphrase": SECRET}}
    b.update(over)
    return b


def test_admin_creates_source_secret_never_returned(world, caplog):
    client, Session, _, folders, login = world
    h = login("admin")
    with caplog.at_level(logging.INFO):
        r = client.post("/ingest/sources", headers=h, json=body(folders["direct"]))
    assert r.status_code == 201, r.text
    src = r.json()
    assert src["listen_port"] == 9000 and src["config"] == {"latency_ms": 200, "key_length": 16}
    assert src["secret_set"] is True and SECRET not in r.text
    assert src["address"].startswith("srt://") and ":9000?mode=caller" in src["address"] and SECRET not in src["address"]
    assert src["state"] == "offline"                                     # service d'enregistrement absent
    assert SECRET not in caplog.text
    listed = client.get("/ingest/sources", headers=h).json()
    assert SECRET not in str(listed) and listed["service_online"] is False
    with Session() as s:
        assert s.get(IngestSource, uuid.UUID(src["id"])).secret == SECRET  # transmis au service seulement


def test_service_online_from_heartbeat(world):
    client, _, queue, folders, login = world
    h = login("admin")
    client.post("/ingest/sources", headers=h, json=body(folders["direct"]))
    queue.r.set(HEARTBEAT_KEY, str(time.time()))
    listed = client.get("/ingest/sources", headers=h).json()
    assert listed["service_online"] is True and listed["items"][0]["state"] == "stopped"


@pytest.mark.parametrize("over,field", [
    ({"config": {"port": 8999, "passphrase": SECRET}}, "port"),                   # hors plage ouverte
    ({"config": {"port": 9004, "passphrase": SECRET}}, "port"),
    ({"config": {"port": "9000", "passphrase": SECRET}}, "port"),                 # pas un entier
    ({"config": {"passphrase": SECRET}}, "port"),                                 # port manquant
    ({"config": {"port": 9000}}, "passphrase"),                                   # chiffrement obligatoire
    ({"config": {"port": 9000, "passphrase": "court"}}, "passphrase"),            # < 10 caractères
    ({"config": {"port": 9000, "passphrase": "x" * 80}}, "passphrase"),           # > 79
    ({"config": {"port": 9000, "passphrase": "phrase accentuée é"}}, "passphrase"),
    ({"config": {"port": 9000, "passphrase": SECRET, "latency_ms": 5}}, "latency_ms"),
    ({"config": {"port": 9000, "passphrase": SECRET, "latency_ms": 9000}}, "latency_ms"),
    ({"config": {"port": 9000, "passphrase": SECRET, "key_length": 20}}, "key_length"),
    ({"protocol": "rist"}, "protocol"),                                           # connecteur inexistant
    ({"name": "   "}, "name"),
    ({"name": "a\x00b"}, "name"),
    ({"folder_id": str(uuid.uuid4())}, "folder_id"),
    ({"max_duration_seconds": 5}, "max_duration_seconds"),
    ({"max_bytes": 1000}, "max_bytes"),                                          # moins de 1 Mio
    ({"max_duration_seconds": 12 * 3600 + 1}, "max_duration_seconds"),           # au-delà de 12 h
])
def test_invalid_source_refused(world, over, field):
    client, Session, _, folders, login = world
    r = client.post("/ingest/sources", headers=login("admin"), json=body(folders["direct"], **over))
    assert r.status_code == 422, r.text
    assert field in r.json()["detail"][0]["loc"]
    with Session() as s:
        assert s.query(IngestSource).count() == 0


def test_port_and_name_unique(world):
    client, _, _, folders, login = world
    h = login("admin")
    assert client.post("/ingest/sources", headers=h, json=body(folders["direct"])).status_code == 201
    r = client.post("/ingest/sources", headers=h, json=body(folders["direct"], name="Plateau B"))
    assert r.status_code == 422 and "déjà utilisé" in r.text                       # même port
    r = client.post("/ingest/sources", headers=h, json=body(folders["direct"], config={"port": 9001, "passphrase": SECRET}))
    assert r.status_code == 409                                                     # même nom


def test_only_admins_configure(world):
    client, _, _, folders, login = world
    for who in ("contrib", "lecteur"):
        h = login(who)
        assert client.post("/ingest/sources", headers=h, json=body(folders["direct"])).status_code == 403
    sid = client.post("/ingest/sources", headers=login("admin"), json=body(folders["direct"])).json()["id"]
    h = login("contrib")
    assert client.patch(f"/ingest/sources/{sid}", headers=h, json={"enabled": False}).status_code == 403
    assert client.delete(f"/ingest/sources/{sid}", headers=h).status_code == 403
    assert client.post("/ingest/sources", json=body(folders["direct"])).status_code == 401
    # un token d'API, même d'un administrateur, ne configure pas l'ingest
    ha = login("admin")
    token = client.post("/tokens", headers=ha, json={"name": "t", "scopes": ["read", "upload", "edit"], "expires_in_days": 1}).json()["token"]
    assert client.post("/ingest/sources", headers={"Authorization": f"Bearer {token}"},
                       json=body(folders["direct"], name="X", config={"port": 9002, "passphrase": SECRET})).status_code == 403


def test_visibility_follows_folder_rights(world):
    client, _, _, folders, login = world
    ha = login("admin")
    client.post("/ingest/sources", headers=ha, json=body(folders["direct"]))
    client.post("/ingest/sources", headers=ha, json=body(folders["prive"], name="Régie privée",
                                                         config={"port": 9001, "passphrase": SECRET}))
    contrib = client.get("/ingest/sources", headers=login("contrib")).json()["items"]
    assert [s["name"] for s in contrib] == ["Plateau A"]
    assert contrib[0]["address"] and contrib[0]["listen_port"] == 9000 and not contrib[0]["can_manage"]   # peut déposer
    lecteur = client.get("/ingest/sources", headers=login("lecteur")).json()["items"]
    assert [s["name"] for s in lecteur] == ["Plateau A"]
    assert lecteur[0]["address"] is None and lecteur[0]["config"] is None and lecteur[0]["listen_port"] is None
    assert client.get("/ingest/sources", headers=login("autre")).json()["items"] == []


def test_update_keeps_secret_and_bumps_revision(world):
    client, Session, _, folders, login = world
    h = login("admin")
    sid = client.post("/ingest/sources", headers=h, json=body(folders["direct"])).json()["id"]
    r = client.patch(f"/ingest/sources/{sid}", headers=h, json={"config": {"port": 9002, "latency_ms": 300}})
    assert r.status_code == 200 and r.json()["listen_port"] == 9002 and r.json()["secret_set"]
    with Session() as s:
        src = s.get(IngestSource, uuid.UUID(sid))
        assert src.secret == SECRET and src.revision == 2
    client.patch(f"/ingest/sources/{sid}", headers=h, json={"name": "Plateau A bis"})
    with Session() as s:
        assert s.get(IngestSource, uuid.UUID(sid)).revision == 2                   # renommage : pas de relance
    client.patch(f"/ingest/sources/{sid}", headers=h, json={"config": {"port": 9002, "passphrase": "nouvelle-phrase-99"}})
    with Session() as s:
        src = s.get(IngestSource, uuid.UUID(sid))
        assert src.secret == "nouvelle-phrase-99" and src.revision == 3


def test_folder_targeted_by_source_cannot_be_deleted(world):
    client, _, _, folders, login = world
    h = login("admin")
    client.post("/ingest/sources", headers=h, json=body(folders["prive"]))
    r = client.delete(f"/folders/{folders['prive']}", headers=h)
    assert r.status_code == 409 and "ingest" in r.json()["detail"]


def _recording(Session, folder_id, status="completed", **kw):
    with Session() as s:
        r = IngestRecording(source_name="Plateau A", protocol="srt", folder_id=folder_id, status=status,
                            asset_id=uuid.uuid4(), **kw)
        s.add(r)
        s.commit()
        return r.id, r.asset_id


def test_recordings_filtered_by_rights(world):
    client, Session, _, folders, login = world
    _recording(Session, folders["direct"])
    _recording(Session, folders["prive"], status="failed", error="dossier cible supprimé")
    admin = client.get("/ingest/recordings", headers=login("admin")).json()
    assert admin["total"] == 2 and admin["counts"]["failed"] == 1
    contrib = client.get("/ingest/recordings", headers=login("contrib")).json()
    assert contrib["total"] == 1 and contrib["counts"] == {"receiving": 0, "finalizing": 0, "completed": 1, "failed": 0}
    assert contrib["items"][0]["asset_id"] is None                              # média absent (supprimé)
    assert client.get("/ingest/recordings", headers=login("autre")).json()["total"] == 0
    assert client.get("/ingest/recordings?status=bidon", headers=login("admin")).status_code == 422
    assert client.get("/ingest/recordings?status=finalizing,bidon", headers=login("admin")).status_code == 422
    ended = client.get("/ingest/recordings?status=finalizing,completed,failed", headers=login("admin")).json()
    assert ended["total"] == sum(ended["counts"][k] for k in ("finalizing", "completed", "failed"))
    assert all(r["status"] != "receiving" for r in ended["items"])


def test_recordings_overlapping_time_window_for_timeline(world):
    """Timeline de la page Ingest : enregistrements qui chevauchent [since, until[, en cours compris ; droits inchangés."""
    from datetime import datetime, timedelta, timezone
    client, Session, _, folders, login = world
    t0 = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    at = lambda m: t0 + timedelta(minutes=m)                                     # noqa: E731
    before, _ = _recording(Session, folders["direct"], started_at=at(0), ended_at=at(30))       # fini avant la plage
    over, _ = _recording(Session, folders["direct"], started_at=at(50), ended_at=at(70))        # chevauche le début
    inside, _ = _recording(Session, folders["direct"], started_at=at(80), ended_at=at(90))
    running, _ = _recording(Session, folders["direct"], status="receiving", started_at=at(20))  # en cours, sans fin
    after, _ = _recording(Session, folders["direct"], started_at=at(130), ended_at=at(140))     # commence après
    hidden, _ = _recording(Session, folders["prive"], started_at=at(80), ended_at=at(90))       # dossier illisible
    q = {"since": at(60).isoformat(), "until": at(120).isoformat(), "limit": 500}
    ids = {i["id"] for i in client.get("/ingest/recordings", headers=login("admin"), params=q).json()["items"]}
    assert ids == {str(over), str(inside), str(running), str(hidden)}
    ids = {i["id"] for i in client.get("/ingest/recordings", headers=login("contrib"), params=q).json()["items"]}
    assert ids == {str(over), str(inside), str(running)}
    assert str(before) not in ids and str(after) not in ids
    bad = client.get("/ingest/recordings", headers=login("admin"), params={"since": at(60).isoformat(), "until": at(60).isoformat()})
    assert bad.status_code == 422
    assert client.get("/ingest/recordings", headers=login("admin"), params={"limit": 501}).status_code == 422


def test_retry_failed_recording(world, tmp_path):
    client, Session, _, folders, login = world
    part = tmp_path / "x.part"
    part.write_bytes(b"ts")
    rid, _ = _recording(Session, folders["direct"], status="failed", error="stockage", local_path=str(part), attempts=5)
    done, _ = _recording(Session, folders["direct"])
    assert client.post(f"/ingest/recordings/{rid}/retry", headers=login("contrib")).status_code == 403
    h = login("admin")
    listed = {i["id"]: i for i in client.get("/ingest/recordings", headers=h).json()["items"]}
    assert listed[str(rid)]["can_retry"] and not listed[str(done)]["can_retry"]
    assert client.post(f"/ingest/recordings/{rid}/retry", headers=h).status_code == 202
    with Session() as s:
        r = s.get(IngestRecording, rid)
        assert r.status == "finalizing" and r.attempts == 0
    assert client.post(f"/ingest/recordings/{rid}/retry", headers=h).status_code == 409    # déjà relancé
    assert client.post(f"/ingest/recordings/{done}/retry", headers=h).status_code == 409


def test_recording_links_existing_asset(world):
    client, Session, _, folders, login = world
    rid, asset_id = _recording(Session, folders["direct"])
    with Session() as s:
        s.add(Asset(id=asset_id, title="t", filename="t.ts", mime_type="video/mp2t", size_bytes=1,
                    storage_key=f"originals/{asset_id}", folder_id=folders["direct"]))
        s.commit()
    item = client.get("/ingest/recordings", headers=login("lecteur")).json()["items"][0]
    assert item["asset_id"] == str(asset_id)


def test_delete_source_keeps_history(world):
    client, Session, _, folders, login = world
    h = login("admin")
    sid = client.post("/ingest/sources", headers=h, json=body(folders["direct"])).json()["id"]
    _recording(Session, folders["direct"], source_id=uuid.UUID(sid))
    assert client.delete(f"/ingest/sources/{sid}", headers=h).status_code == 204
    assert client.get("/ingest/sources", headers=h).json()["items"] == []
    assert client.get("/ingest/recordings", headers=h).json()["total"] == 1


def test_protocols_listed(world):
    client, _, _, _, login = world
    p = client.get("/ingest/protocols", headers=login("lecteur")).json()
    assert p[0]["protocol"] == "srt" and p[0]["transport"] == "udp" and (p[0]["port_min"], p[0]["port_max"]) == (9000, 9003)


def test_recording_limits_no_size_limit_by_default_and_12_hours(world, monkeypatch):
    """Pas de limite de taille par défaut (ni 4 Gio) ; durée maximale par défaut et plafond : 12 h. Une limite de
    taille reste possible par source et se retire avec 0 ; un plafond INGEST_MAX_BYTES (> 0) s'applique s'il est défini."""
    client, Session, _, folders, login = world
    h = login("admin")
    proto = next(p for p in client.get("/ingest/protocols", headers=h).json() if p["protocol"] == "srt")
    assert proto["max_duration_seconds"] == 12 * 3600 and proto["max_bytes"] is None
    src = client.post("/ingest/sources", headers=h, json=body(folders["direct"])).json()
    assert src["max_duration_seconds"] == 12 * 3600 and src["max_bytes"] is None
    r = client.patch(f"/ingest/sources/{src['id']}", headers=h, json={"max_bytes": 50 * 1024 ** 3})   # 50 Gio, au-delà de 4 Gio
    assert r.status_code == 200 and r.json()["max_bytes"] == 50 * 1024 ** 3
    r = client.patch(f"/ingest/sources/{src['id']}", headers=h, json={"max_bytes": 0})
    assert r.status_code == 200 and r.json()["max_bytes"] is None
    monkeypatch.setenv("INGEST_MAX_BYTES", str(4 * 1024 ** 3))
    r = client.patch(f"/ingest/sources/{src['id']}", headers=h, json={"max_bytes": 5 * 1024 ** 3})
    assert r.status_code == 422 and "max_bytes" in r.json()["detail"][0]["loc"]


def test_rec_stop_rights_double_click_and_audit(world):
    """REC / STOP : droit « Ingest : enregistrer » + dépôt sur le dossier de destination ; un seul REC accepté
    (double clic, deux écrans) ; écoute arrêtée → REC refusé et désarmé ; audit."""
    from sqlalchemy import select as sel

    from mam.models import AuditEvent, UserCapability
    client, Session, _, folders, login = world
    admin = login("admin")
    sid = client.post("/ingest/sources", headers=admin, json=body(folders["direct"])).json()["id"]
    with Session() as s:
        for name in ("contrib", "lecteur"):
            uid = s.scalar(sel(User.id).where(User.email == f"{name}@example.org"))
            s.add(UserCapability(user_id=uid, capability="ingest.record"))
        s.commit()
    listed = lambda who: next(x for x in client.get("/ingest/sources", headers=login(who)).json()["items"] if x["id"] == sid)  # noqa: E731
    src = listed("contrib")
    assert src["rec_supported"] and src["can_record"] and not src["rec_armed"]
    assert not listed("lecteur")["can_record"]                                        # lecture seule sur le dossier
    assert client.post(f"/ingest/sources/{sid}/rec", headers=login("lecteur")).status_code == 403
    assert client.post(f"/ingest/sources/{sid}/rec", headers=login("autre")).status_code == 403   # sans le droit
    contrib = login("contrib")
    r = client.post(f"/ingest/sources/{sid}/rec", headers=contrib)
    assert r.status_code == 200 and r.json()["rec_armed"] and r.json()["rec_armed_at"]
    again = client.post(f"/ingest/sources/{sid}/rec", headers=contrib)
    assert again.status_code == 409 and "déjà" in again.json()["detail"]
    assert client.post(f"/ingest/sources/{sid}/stop", headers=contrib).json()["rec_armed"] is False
    assert client.post(f"/ingest/sources/{sid}/stop", headers=contrib).status_code == 409
    # écoute arrêtée : REC refusé ; arrêter l'écoute désarme REC
    assert client.post(f"/ingest/sources/{sid}/rec", headers=contrib).status_code == 200
    client.patch(f"/ingest/sources/{sid}", headers=admin, json={"enabled": False})
    with Session() as s:
        assert s.get(IngestSource, uuid.UUID(sid)).rec_requested is False
    refused = client.post(f"/ingest/sources/{sid}/rec", headers=contrib)
    assert refused.status_code == 409 and "écoute arrêtée" in refused.json()["detail"]
    assert client.post(f"/ingest/sources/{uuid.uuid4()}/rec", headers=admin).status_code == 404
    with Session() as s:
        actions = [e.action for e in s.scalars(sel(AuditEvent).where(AuditEvent.target_id == sid))]
    assert actions.count("ingest_rec_started") == 2 and actions.count("ingest_rec_stopped") == 1
    assert "access_denied" in actions


def _grant_record(Session, *names):
    from sqlalchemy import select as sel

    from mam.models import UserCapability
    with Session() as s:
        for name in names:
            uid = s.scalar(sel(User.id).where(User.email == f"{name}@example.org"))
            s.add(UserCapability(user_id=uid, capability="ingest.record"))
        s.commit()


def _slot(sid, start, minutes=30, **kw):
    from datetime import timedelta
    return {"source_id": sid, "title": kw.pop("title", "JT 13h"), "starts_at": start.isoformat(),
            "ends_at": (start + timedelta(minutes=minutes)).isoformat(), "timezone": "Europe/Paris", **kw}


def test_schedules_create_conflicts_rights_and_occurrences(world):
    """Planification : création (titre, marges, répétition, métadonnées), conflits sur la même source (marges
    comprises), droits (ingest.record + dépôt sur le dossier), créneaux d'une plage avec leur état, annulation d'une
    occurrence, suppression ; audit."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import select as sel

    from mam.models import AuditEvent
    client, Session, _, folders, login = world
    admin = login("admin")
    sid = client.post("/ingest/sources", headers=admin, json=body(folders["direct"])).json()["id"]
    _grant_record(Session, "contrib", "lecteur")
    contrib = login("contrib")
    t0 = (datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
    daily = _slot(sid, t0, repeat="daily", pre_roll_seconds=60, post_roll_seconds=120,
                  custom_metadata=[{"key": "Émission", "value": "JT"}])
    r = client.post("/ingest/schedules", headers=contrib, json=daily)
    assert r.status_code == 201, r.text
    x = r.json()
    assert x["repeat"] == "daily" and x["custom_metadata"] == [{"key": "Émission", "value": "JT"}] and x["can_edit"]
    # conflits : même heure le surlendemain (série), ou bout à bout mais marge après de la série
    clash = client.post("/ingest/schedules", headers=contrib, json=_slot(sid, t0 + timedelta(days=2, minutes=10)))
    assert clash.status_code == 409 and "JT 13h" in clash.json()["detail"][0]["msg"]
    assert client.post("/ingest/schedules", headers=contrib, json=_slot(sid, t0 + timedelta(minutes=31))).status_code == 409
    ok = client.post("/ingest/schedules", headers=contrib, json=_slot(sid, t0 + timedelta(minutes=35), title="Météo"))
    assert ok.status_code == 201
    # saisie invalide, droits
    bad = client.post("/ingest/schedules", headers=contrib, json=_slot(sid, t0 + timedelta(hours=5), repeat="weekly"))
    assert bad.status_code == 422 and bad.json()["detail"][0]["loc"][-1] == "repeat_days"
    naive = _slot(sid, t0 + timedelta(hours=5))
    naive["starts_at"] = naive["starts_at"][:19]
    assert client.post("/ingest/schedules", headers=contrib, json=naive).status_code == 422
    assert client.post("/ingest/schedules", headers=login("lecteur"), json=_slot(sid, t0 + timedelta(hours=6))).status_code == 403
    assert client.post("/ingest/schedules", headers=login("autre"), json=_slot(sid, t0 + timedelta(hours=6))).status_code == 403
    # créneaux sur 3 jours : la série (3) + la météo (1), états « planned »
    plage = {"since": (t0 - timedelta(hours=1)).isoformat(), "until": (t0 + timedelta(days=2, hours=1)).isoformat()}
    got = client.get("/ingest/schedules", headers=login("lecteur"), params=plage).json()
    assert len(got["items"]) == 2 and not any(i["can_edit"] for i in got["items"])
    occ = [o for o in got["occurrences"] if o["schedule_id"] == x["id"]]
    assert len(occ) == 3 and {o["state"] for o in got["occurrences"]} == {"planned"}
    assert occ[0]["record_from"] < occ[0]["start"] < occ[0]["end"] < occ[0]["record_until"]
    # annuler la 2e occurrence ; supprimer la météo
    second = occ[1]["start"]
    r = client.post(f"/ingest/schedules/{x['id']}/skip", headers=contrib, json={"occurrence_start": second})
    assert r.status_code == 200
    bogus = client.post(f"/ingest/schedules/{x['id']}/skip", headers=contrib,
                        json={"occurrence_start": (t0 + timedelta(minutes=7)).isoformat()})
    assert bogus.status_code == 422
    assert client.delete(f"/ingest/schedules/{ok.json()['id']}", headers=login("lecteur")).status_code == 403
    assert client.delete(f"/ingest/schedules/{ok.json()['id']}", headers=contrib).status_code == 204
    got = client.get("/ingest/schedules", headers=contrib, params=plage).json()
    assert [o["state"] for o in got["occurrences"]] == ["planned", "skipped", "planned"]
    assert client.get("/ingest/schedules", headers=contrib,
                      params={"since": plage["until"], "until": plage["since"]}).status_code == 422
    with Session() as s:
        actions = [e.action for e in s.scalars(sel(AuditEvent).where(AuditEvent.action.like("ingest_schedule%")))]
    assert sorted(actions) == ["ingest_schedule_created", "ingest_schedule_created", "ingest_schedule_deleted",
                               "ingest_schedule_skipped"]


def test_stop_during_scheduled_slot_skips_only_this_occurrence(world):
    from datetime import datetime, timedelta, timezone

    from mam.models import IngestSchedule
    client, Session, _, folders, login = world
    admin = login("admin")
    sid = client.post("/ingest/sources", headers=admin, json=body(folders["direct"])).json()["id"]
    start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)
    with Session() as s:                    # créneau en cours, répété chaque jour (saisi hier par exemple)
        s.add(IngestSchedule(source_id=uuid.UUID(sid), title="Direct", starts_at=start, ends_at=start + timedelta(hours=1),
                             timezone="Europe/Paris", repeat="daily", repeat_days=[], skipped=[]))
        s.commit()
    src = next(x for x in client.get("/ingest/sources", headers=admin).json()["items"] if x["id"] == sid)
    assert src["scheduled_title"] == "Direct" and src["scheduled_until"]
    r = client.post(f"/ingest/sources/{sid}/stop", headers=admin)     # REC non armé, mais créneau en cours
    assert r.status_code == 200 and r.json()["scheduled_title"] is None
    with Session() as s:
        [x] = s.query(IngestSchedule).all()
        assert len(x.skipped) == 1
    assert client.post(f"/ingest/sources/{sid}/stop", headers=admin).status_code == 409


def test_schedule_moved_to_another_source_and_conflict(world):
    """Créneau déplacé (glisser sur la timeline) vers une autre source : PUT avec source_id ; refusé (409) si la
    source de destination a déjà un créneau à cette heure ; titre et marges conservés."""
    from datetime import datetime, timedelta, timezone
    client, Session, _, folders, login = world
    admin = login("admin")
    a = client.post("/ingest/sources", headers=admin, json=body(folders["direct"])).json()["id"]
    b = client.post("/ingest/sources", headers=admin, json=body(folders["direct"], name="Plateau B", config={**body(folders["direct"])["config"], "port": 9001})).json()["id"]
    t0 = (datetime.now(timezone.utc) + timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
    x = client.post("/ingest/schedules", headers=admin, json=_slot(a, t0, pre_roll_seconds=60)).json()
    client.post("/ingest/schedules", headers=admin, json=_slot(b, t0 + timedelta(hours=2), title="Occupé"))
    moved = client.put(f"/ingest/schedules/{x['id']}", headers=admin, json=_slot(b, t0 + timedelta(minutes=15), pre_roll_seconds=60))
    assert moved.status_code == 200 and moved.json()["source_id"] == b and moved.json()["pre_roll_seconds"] == 60
    clash = client.put(f"/ingest/schedules/{x['id']}", headers=admin, json=_slot(b, t0 + timedelta(hours=2, minutes=10)))
    assert clash.status_code == 409 and "Occupé" in clash.json()["detail"][0]["msg"]


def test_rtmp_source_key_hidden_and_listed_with_srt(world, caplog):
    client, _, queue, folders, login = world
    h, key = login("admin"), "cle-de-flux-0123456789"
    with caplog.at_level(logging.INFO):
        r = client.post("/ingest/sources", headers=h, json=body(folders["direct"], name="Drone", protocol="rtmp", config={"port": 1935, "passphrase": key}))
    assert r.status_code == 201, r.text
    src = r.json()
    assert src["transport"] == "tcp" and src["address"].endswith("/live") and src["rec_supported"] is True and src["secret_set"] is True
    assert key not in r.text and key not in caplog.text
    assert client.post("/ingest/sources", headers=h, json=body(folders["direct"])).status_code == 201
    names = lambda p: {s["name"] for s in client.get(f"/ingest/sources?protocol={p}", headers=h).json()["items"]}  # noqa: E731
    assert names("srt,rtmp") == {"Drone", "Plateau A"} and names("rtmp") == {"Drone"}
    r = client.patch(f"/ingest/sources/{src['id']}", headers=h, json={"config": {"port": 1936}})          # clé conservée
    assert r.status_code == 200 and r.json()["secret_set"] is True and r.json()["listen_port"] == 1936
    r = client.post("/ingest/sources", headers=h, json=body(folders["direct"], name="X", protocol="rtmp", config={"port": 9001, "passphrase": key}))
    assert r.status_code == 422 and "1935" in r.text
    test = client.post("/ingest/sources/test", headers=h, json={"protocol": "rtmp", "folder_id": str(folders["direct"]), "config": {"port": 1935, "passphrase": key}})
    assert test.status_code == 200 and "1935–1938" in test.text and key not in test.text
    assert client.get("/ingest/recordings?protocol=srt,rtmp", headers=h).status_code == 200
    from mam.ingest.recorder import CAPABILITIES_KEY
    queue.r.set(CAPABILITIES_KEY, '{"rtmp": {"available": true, "reason": null, "tls": false}}')
    cfg = {"port": 1935, "passphrase": key, "tls": True}
    test = client.post("/ingest/sources/test", headers=h, json={"protocol": "rtmp", "folder_id": str(folders["direct"]), "config": cfg}).json()
    assert test["address"].startswith("rtmps://") and [c["status"] for c in test["checks"] if c["key"] == "tls"] == ["error"]
