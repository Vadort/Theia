"""MOS : découpe et encodage des messages, changements de conduite, passerelle réelle face à la rédaction simulée, adresses refusées."""
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from sqlalchemy import select

from mam import mos
from mam.models import AppSetting, Asset, AssetStatus, MosMessage, MosObject, MosPlaceholder, Rundown
from mam.mos_gateway import Gateway
from tests.test_workflows import add_asset, grant, world  # noqa: F401

SIM = Path(__file__).resolve().parents[1] / "scripts" / "simulators" / "nrcs.py"


def story(i, *items):
    return {"id": i, "slug": i, "num": "", "items": [{"id": x, "slug": "", "obj": x, "mos": "theia.mos", "channel": "", "dur": None} for x in items]}


def el(xml):
    return mos.parse(f"<mos><mosID>theia.mos</mosID><ncsID>n</ncsID><messageID>1</messageID>{xml}</mos>")[1]


def ids(rows):
    return "".join(r["id"] for r in rows)


@pytest.mark.parametrize("encoding", ["utf-16-be", "utf-16-le", "utf-8"])
def test_framer_cuts_messages_whatever_the_blocks(encoding):
    texts = [mos.message("theia.mos", "ncs", n, mos.tag("roSlug", f"Été 😀 & <{n}>")) for n in range(3)]
    raw = "\n".join(texts).encode(encoding)
    for size in (1, 7, len(raw)):
        f, out = mos.Framer(), []
        for i in range(0, len(raw), size):
            out += f.feed(raw[i:i + size])
        assert [mos.parse(t)[1].text for t in out] == [f"Été 😀 & <{n}>" for n in range(3)]


def test_framer_and_parser_refuse_garbage():
    with pytest.raises(mos.MosError):
        mos.Framer().feed(b"GET / HTTP/1.1\r\n\r\n")
    for bad in ('<!DOCTYPE x [<!ENTITY a "b">]><mos><heartbeat/></mos>', "<mos><a></mos>", "<mos></mos>", "<x><y/></x>"):
        with pytest.raises(mos.MosError):
            mos.parse(bad)


@pytest.mark.parametrize("xml,expected", [
    ('<roElementAction operation="INSERT"><element_target><storyID>B</storyID></element_target><element_source><story><storyID>X</storyID></story></element_source></roElementAction>', "AXBCD"),
    ('<roElementAction operation="MOVE"><element_target><storyID>A</storyID></element_target><element_source><storyID>C</storyID><storyID>D</storyID></element_source></roElementAction>', "CDAB"),
    ('<roElementAction operation="SWAP"><element_source><storyID>A</storyID><storyID>D</storyID></element_source></roElementAction>', "DBCA"),
    ('<roElementAction operation="DELETE"><element_source><storyID>B</storyID></element_source></roElementAction>', "ACD"),
    ('<roElementAction operation="REPLACE"><element_target><storyID>B</storyID></element_target><element_source><story><storyID>Y</storyID></story><story><storyID>Z</storyID></story></element_source></roElementAction>', "AYZCD"),
    ("<roStoryAppend><story><storyID>X</storyID></story></roStoryAppend>", "ABCDX"),
    ("<roStoryInsert><storyID>A</storyID><story><storyID>X</storyID></story></roStoryInsert>", "XABCD"),
    ("<roStoryReplace><storyID>C</storyID><story><storyID>X</storyID></story></roStoryReplace>", "ABXD"),
    ("<roStoryMove><storyID>D</storyID><storyID>B</storyID></roStoryMove>", "ADBC"),
    ("<roStoryMove><storyID>A</storyID><storyID></storyID></roStoryMove>", "BCDA"),
    ("<roStoryMoveMultiple><storyID>C</storyID><storyID>D</storyID><storyID>A</storyID></roStoryMoveMultiple>", "CDAB"),
    ("<roStorySwap><storyID>A</storyID><storyID>B</storyID></roStorySwap>", "BACD"),
    ("<roStoryDelete><storyID>A</storyID><storyID>D</storyID></roStoryDelete>", "BC")])
def test_story_changes(xml, expected):
    rows = [story(i) for i in "ABCD"]
    assert ids(mos.apply(rows, el(xml))) == expected
    if "SWAP" not in xml.upper():                       # message répété après une coupure : même conduite (sauf élément disparu)
        try:
            assert ids(mos.apply(mos.apply(rows, el(xml)), el(xml))) == expected
        except mos.OutOfSync:
            assert "REPLACE" in xml.upper()


@pytest.mark.parametrize("xml,expected", [
    ("<roItemInsert><storyID>A</storyID><itemID>2</itemID><item><itemID>9</itemID></item></roItemInsert>", "1923"),
    ("<roItemReplace><storyID>A</storyID><itemID>2</itemID><item><itemID>9</itemID></item></roItemReplace>", "193"),
    ("<roItemMoveMultiple><storyID>A</storyID><itemID>3</itemID><itemID>1</itemID></roItemMoveMultiple>", "312"),
    ("<roItemDelete><storyID>A</storyID><itemID>1</itemID></roItemDelete>", "23"),
    ('<roElementAction operation="INSERT"><element_target><storyID>A</storyID><itemID>1</itemID></element_target><element_source><item><itemID>9</itemID></item></element_source></roElementAction>', "9123"),
    ('<roElementAction operation="SWAP"><element_target><storyID>A</storyID></element_target><element_source><itemID>1</itemID><itemID>3</itemID></element_source></roElementAction>', "321")])
def test_item_changes(xml, expected):
    out = mos.apply([story("A", "1", "2", "3"), story("B")], el(xml))
    assert ids(out[0]["items"]) == expected and ids(out) == "AB"


def test_unknown_story_asks_for_the_whole_rundown():
    with pytest.raises(mos.OutOfSync):
        mos.apply([story("A")], el("<roStoryInsert><storyID>Q</storyID><story><storyID>X</storyID></story></roStoryInsert>"))


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _until(check, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return True
        time.sleep(0.1)
    return False


def _configure(Session, ids_, lower, upper, **extra):
    with Session() as s:
        value = {"enabled": True, "mos_id": "theia.mos", "folder_ids": [str(ids_["rushes"])],
                 "ncs": [{"id": "ncs.simulateur", "name": "Simulateur", "host": "127.0.0.1", "lower": lower, "upper": upper, "encoding": "utf-16-be"}], **extra}
        s.merge(AppSetting(key=mos.SETTING_KEY, value=value))
        s.commit()


@pytest.fixture()
def link(world, tmp_path):  # noqa: F811
    client, memory, h, ids_ = world
    # Copie sur fichier, une connexion par fil comme en production : la base en mémoire n'a qu'une connexion pour tous.
    engine = create_engine(f"sqlite:///{tmp_path}/mos.db", connect_args={"timeout": 30}, poolclass=NullPool)
    with engine.connect() as target, memory().connection() as source:
        source.connection.driver_connection.backup(target.connection.driver_connection)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    lower, upper = _port(), _port()
    _configure(Session, ids_, lower, upper)
    g = Gateway(Session, lower=0, upper=0, bind="127.0.0.1")
    yield Session, ids_, g, lower, upper
    g.close()


def test_whole_exchange_with_the_simulated_newsroom(link):
    Session, ids_, g, lower, upper = link
    with Session() as s:
        ready = add_asset(Session, ids_["rushes"])
        s.get(Asset, ready).status = AssetStatus.INDEXED
        s.commit()
        code = s.get(Asset, ready).code
    servers = [g.listen("lower"), g.listen("upper")]
    g.refresh()
    sim = subprocess.Popen([sys.executable, str(SIM), "--theia", "127.0.0.1", "--bind", "127.0.0.1", "--lower", str(g.ports["lower"]), "--upper", str(g.ports["upper"]),
                            "--listen-lower", str(lower), "--listen-upper", str(upper), "--wait", "30", "--changes", "25"],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        out, _ = sim.communicate(timeout=120)
    finally:
        sim.kill()
        for s in servers:
            s.close()
    assert sim.returncode == 0, out
    assert "MOS 2.8.5" in out and "0 refusés, 25 changements vérifiés" in out and "ÉCART" not in out
    assert f"/ {code} : READY" in out and " : NOT READY" in out                       # le média prêt, et la vidéo attendue
    with Session() as s:
        row = s.scalar(select(Rundown))
        assert row.ready and row.slug.startswith("Journal de 20 h") and row.starts_at.endswith("20:00:00")
        p = s.scalar(select(MosPlaceholder))
        assert p.slug == "Reportage grève (à monter)" and p.duration == 90 and "deux interviews" in p.description


def test_waiting_video_becomes_ready_once_linked(link):
    Session, ids_, g, lower, upper = link
    g.refresh()
    media = add_asset(Session, ids_["rushes"])
    with Session() as s:
        s.get(Asset, media).status = AssetStatus.INDEXED
        s.add(MosPlaceholder(obj_id="ATT-1", ncs_id="ncs.simulateur", slug="À monter"))
        s.add(Rundown(ncs_id="ncs.simulateur", ro_id="R", slug="JT", stories=[story("A", "ATT-1")], sent={}))
        s.commit()
        mos.announce(s, g.cfg)
        s.commit()                                                                       # base partagée avec les fils d'envoi
        assert "<status>NOT READY</status>" in s.scalar(select(MosMessage.body))
        assert mos.announce(s, g.cfg) == 0                                              # rien de changé : rien de renvoyé
        s.get(MosPlaceholder, "ATT-1").asset_id = media
        s.commit()
        assert mos.announce(s, g.cfg) == 1
        s.commit()
        assert "<status>READY</status>" in s.scalars(select(MosMessage.body).order_by(MosMessage.id.desc())).first()


def test_catalogue_sends_only_changes_and_deletions(link):
    Session, ids_, g, lower, upper = link
    g.refresh()
    a, b = add_asset(Session, ids_["rushes"]), add_asset(Session, ids_["rushes"])
    with Session() as s:
        for x in (a, b):
            s.get(Asset, x).status = AssetStatus.INDEXED
        s.commit()
    bodies = lambda: _drain(Session)  # noqa: E731
    assert g.catalogue() == 2 and all("<status>NEW</status>" in x for x in bodies())
    assert g.catalogue() == 0 and bodies() == []
    with Session() as s:
        s.get(Asset, a).title = "Nouveau titre"
        s.delete(s.get(Asset, b))
        s.commit()
    assert g.catalogue() == 2
    sent = bodies()
    assert any("Nouveau titre" in x and "UPDATED" in x for x in sent) and any("DELETED" in x for x in sent)
    with Session() as s:
        s.get(Asset, a).folder_id = None                                                 # sorti des dossiers proposés
        s.commit()
    assert g.catalogue() == 1 and "DELETED" in bodies()[0]
    with Session() as s:
        assert s.scalars(select(MosObject)).all() == []


def _drain(Session):
    with Session() as s:
        rows = s.scalars(select(MosMessage).order_by(MosMessage.id)).all()
        out = [r.body for r in rows]
        for r in rows:
            s.delete(r)
        s.commit()
        return out


def test_undeclared_address_and_wrong_names_are_refused(link):
    Session, ids_, g, lower, upper = link
    server = g.listen("upper")
    with socket.create_connection(("127.0.0.1", g.ports["upper"]), 5) as c:                # réglages pas encore lus : aucune adresse admise
        c.settimeout(5)
        assert c.recv(10) == b""
    g.refresh()
    beat = "<heartbeat><time/></heartbeat>"
    with socket.create_connection(("127.0.0.1", g.ports["upper"]), 5) as c:
        c.settimeout(5)
        c.sendall(mos.message("theia.mos", "ncs.simulateur", 5, beat).encode("utf-16-be"))
        assert "heartbeat" in c.recv(4096).decode("utf-16-be")
        c.sendall(mos.message("theia.mos", "autre", 6, beat).encode("utf-16-be"))
        assert c.recv(10) == b""
    server.close()


def test_repeated_message_is_applied_once_and_unknown_rundown_requested(link):
    Session, ids_, g, *_ = link
    g.refresh()
    create = "<roCreate><roID>R</roID><roSlug>JT</roSlug><story><storyID>A</storyID></story><story><storyID>B</storyID></story></roCreate>"
    swap = "<roStorySwap><roID>R</roID><storyID>A</storyID><storyID>B</storyID></roStorySwap>"
    say = lambda n, body: g.receive("127.0.0.1", "upper", mos.message("theia.mos", "ncs.simulateur", n, body))[1]  # noqa: E731
    assert "OK" in say(1, create)[0]
    assert say(2, swap) == say(2, swap)
    with Session() as s:
        assert ids(s.scalar(select(Rundown)).stories) == "BA"
    assert "NACK" in say(3, "<roStoryDelete><roID>Z</roID><storyID>A</storyID></roStoryDelete>")[0]
    assert "NACK" in say(4, "<roStoryDelete><roID>Z</roID><storyID>B</storyID></roStoryDelete>")[0]
    with Session() as s:
        assert [m.body for m in s.scalars(select(MosMessage))].count("<roReq><roID>Z</roID></roReq>") == 1


def test_messages_kept_in_order_until_acknowledged(link):
    """La rédaction coupe avant de répondre : le même message (même messageID) est renvoyé, puis les suivants."""
    Session, ids_, g, lower, upper = link
    with Session() as s:
        for n in range(3):
            mos.send(s, "ncs.simulateur", "upper", mos.tag("roCreate", f"m{n}"))
        s.commit()
    seen, server = [], socket.create_server(("127.0.0.1", upper))

    def newsroom():
        for turn in range(2):
            conn, _ = server.accept()
            f = mos.Framer()
            while data := conn.recv(65536):
                for text in f.feed(data):
                    head, e = mos.parse(text)
                    if e.tag == "heartbeat":                                            # rien en file au démarrage de l'envoi
                        conn.sendall(text.encode("utf-16-be"))
                        continue
                    seen.append((head["id"], e.text))
                    if turn == 0:
                        conn.close()
                        break
                    conn.sendall(mos.message("theia.mos", "ncs.simulateur", head["id"], mos.ro_ack("R")).encode("utf-16-be"))
                else:
                    continue
                break
    threading.Thread(target=newsroom, daemon=True).start()
    import mam.mos_gateway as mg
    old, mg.RETRY = mg.RETRY, 0.1
    try:
        g.refresh()
        def empty():
            with Session() as s:
                return s.scalar(select(MosMessage.id).limit(1)) is None
        assert _until(empty)
    finally:
        mg.RETRY = old
        server.close()
    assert [t for _, t in seen] == ["m0", "m0", "m1", "m2"] and seen[0][0] == seen[1][0]
    assert uuid.UUID(str(ids_["rushes"]))


def test_api_rundowns_wanted_settings_and_system_state(world):  # noqa: F811
    client, Session, h, ids_ = world
    assert client.get("/rundowns", headers=h["bob"]).status_code == 403 and client.get("/settings/mos", headers=h["bob"]).status_code == 403
    with Session() as s:
        for cap in ("settings.manage", "rundowns.view", "rundowns.edit", "activity.view"):
            grant(s, ids_["alice"], cap)
        s.commit()
    a = h["alice"]
    assert client.get("/auth/me", headers=a).json()["rundowns"] is False
    ncs = {"id": "ncs.a", "name": "JT", "host": "10.1.2.3"}
    put = lambda **k: client.put("/settings/mos", headers=a, json={"enabled": True, "mos_id": "theia.mos", "ncs": [ncs], "folder_ids": [str(ids_["rushes"])], **k})  # noqa: E731
    for bad in ({"ncs": []}, {"ncs": [ncs, ncs]}, {"ncs": [{**ncs, "host": "a b"}]}, {"mos_id": "a/b"}, {"folder_ids": [str(uuid.uuid4())]}):
        assert put(**bad).status_code == 422, bad
    r = put()
    assert r.status_code == 200 and r.json()["online"] is False and r.json()["ncs"][0]["upper"] == 10541
    assert client.get("/auth/me", headers=a).json()["rundowns"] is True
    media = add_asset(Session, ids_["rushes"])
    with Session() as s:
        s.get(Asset, media).status = AssetStatus.INDEXED
        code = s.get(Asset, media).code
        s.add(MosPlaceholder(obj_id="ATT-1", ncs_id="ncs.a", slug="À monter"))
        row = Rundown(ncs_id="ncs.a", ro_id="R", slug="JT", stories=[story("A", "ATT-1", code), story("B", "ZZZ")], sent={})
        row.stories[1]["items"][0]["mos"] = "graphiques"
        s.add(row)
        s.commit()
        rid = row.id
    d = client.get("/rundowns", headers=a).json()
    assert d["items"][0]["videos"] == 2 and d["items"][0]["waiting"] == 1 and d["wanted"][0]["used_in"] == ["JT"] and d["items"][0]["ncs"] == "JT"
    rows = client.get(f"/rundowns/{rid}", headers=a).json()["rows"]
    assert [i["state"] for x in rows for i in x["items"]] == ["waiting", "ready", "other"]
    refs = client.get("/rundowns/media", headers=a, params={"q": code.lower()}).json()
    assert len(refs) == 1 and f"<objID>{code}</objID>" in refs[0]["reference"] and mos.parse(refs[0]["reference"])[1].tag == "ncsItem"
    assert client.put("/rundowns/wanted/ATT-1", headers=a, json={"asset_id": str(uuid.uuid4())}).status_code == 404
    assert client.put("/rundowns/wanted/ATT-1", headers=a, json={"asset_id": str(media)}).status_code == 204
    assert client.get("/rundowns", headers=a).json()["items"][0]["waiting"] == 0
    assert client.delete("/rundowns/wanted/ATT-1", headers=a).status_code == 204
    system = client.get("/system/workers", headers=a).json()
    assert {"service": "mos-gateway", "online": False} in system["services"] and system["newsrooms"] == []


def test_metrics_of_the_newsroom(world):  # noqa: F811
    import json

    from mam import mos_gateway
    from mam.metrics import StateCollector
    client, Session, h, ids_ = world
    _configure(Session, ids_, 1, 2)
    with Session() as s:
        s.add(Rundown(ncs_id="ncs.simulateur", ro_id="R", slug="JT", stories=[story("A", "ATT-1", "", "XXXXXX")], sent={}))
        s.add(MosPlaceholder(obj_id="ATT-1", ncs_id="ncs.simulateur", slug="À monter"))
        s.commit()

        class Redis:
            def get(self, key):
                return json.dumps({"at": 990, "enabled": True, "ncs": [{"id": "n", "open": 1, "pending": 3, "in": 980, "out": 985, "error": None}]})
        c = object.__new__(StateCollector)
        c.r = Redis()
        out = {(x.name, *x.labels.values()): x.value for f in [*c._newsrooms(1000), *c._antenna_metrics(s, time.time())] for x in f.samples}
    assert out[("mam_mos_heartbeat_age_seconds",)] == 10 and out[("mam_mos_pending_messages", "n")] == 3 and out[("mam_mos_last_exchange_age_seconds", "n")] == 15
    assert out[("mam_mos_connected", "n")] == 0                                         # signal de 1970 : passerelle arrêtée
    assert out[("mam_rundowns",)] == 1 and out[("mam_rundown_videos", "waiting")] == 1 and out[("mam_rundown_videos", "unknown")] == 2 and out[("mam_rundown_wanted_videos",)] == 1
    assert mos_gateway.online(None) is False
