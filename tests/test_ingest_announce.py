"""Adresse annoncée aux émetteurs SRT : explicite > IP d'écoute précise > hôte de la page ; jamais une IP
figée, jamais l'IP du conteneur ; valeur invalide ignorée et signalée."""
import logging

import pytest

from mam.ingest.announce import PLACEHOLDER, announce_host, announce_note, valid_host
from tests.test_ingest_api import body, world  # noqa: F401  (fixture réutilisée)


@pytest.mark.parametrize("public, bind, req, expected", [
    ("192.168.1.82", "0.0.0.0", "192.168.1.173", ("192.168.1.82", "config")),     # explicite prioritaire
    ("mam.studio.lan", "", "10.0.0.5", ("mam.studio.lan", "config")),             # nom d'hôte accepté
    (" 192.168.1.82 ", "0.0.0.0", None, ("192.168.1.82", "config")),              # espaces tolérés
    ("", "192.168.1.82", "192.168.1.173", ("192.168.1.82", "bind")),             # seule IP où le port est publié
    ("", "0.0.0.0", "192.168.1.82", ("192.168.1.82", "request")),                # IP par laquelle on joint le serveur
    ("", "", "192.168.1.82", ("192.168.1.82", "request")),
    ("", "127.0.0.1", "localhost", ("localhost", "request")),                    # boucle locale : pas d'IP d'écoute
    ("", "::", "fd00::82", ("[fd00::82]", "request")),                           # IPv6 entre crochets
    ("", "0.0.0.0", None, (PLACEHOLDER, "placeholder")),
    ("", "0.0.0.0", "", (PLACEHOLDER, "placeholder")),
])
def test_selection_order(public, bind, req, expected):
    assert announce_host(public, bind, req) == expected


@pytest.mark.parametrize("bad", ["srt://192.168.1.82", "192.168.1.82:9001", "0.0.0.0", "a b", "-x.lan", "x" * 300])
def test_invalid_public_host_ignored_and_logged(bad, caplog):
    assert not valid_host(bad)
    with caplog.at_level(logging.WARNING):
        assert announce_host(bad, "0.0.0.0", "192.168.1.82") == ("192.168.1.82", "request")
    assert "INGEST_PUBLIC_HOST ignoré" in caplog.text


def test_notes():
    assert "INGEST_BIND=127.0.0.1" in announce_note("127.0.0.1", "request")
    assert "IP_DU_SERVEUR" in announce_note("0.0.0.0", "placeholder")
    assert announce_note("0.0.0.0", "request") is None and announce_note("192.168.1.82", "bind") is None


def _address(client, h, fid, host):
    r = client.post("/ingest/sources/test", headers={**h, "Host": host}, json=body(fid, config={
        "port": 9001, "latency_ms": 120, "key_length": 16, "passphrase": "phrase-secrete-srt-42"}))
    assert r.status_code == 200, r.text
    return r.json()


def test_api_follows_page_host_when_not_configured(world, monkeypatch):
    client, _, _, folders, login = world
    monkeypatch.setenv("INGEST_PUBLIC_HOST", "")
    monkeypatch.setenv("INGEST_BIND", "0.0.0.0")
    h = login("admin")
    out = _address(client, h, folders["direct"], "192.168.1.82:8000")
    assert out["address"] == "srt://192.168.1.82:9001?mode=caller&latency=120000&pbkeylen=16"
    assert out["address_note"] is None
    # Même serveur joint par une autre IP : l'adresse suit, rien n'est mémorisé
    assert _address(client, h, folders["direct"], "10.1.2.3")["address"].startswith("srt://10.1.2.3:9001?")


def test_api_explicit_host_wins_and_loopback_bind_warns(world, monkeypatch):
    client, _, _, folders, login = world
    h = login("admin")
    monkeypatch.setenv("INGEST_PUBLIC_HOST", "192.168.1.82")
    monkeypatch.setenv("INGEST_BIND", "127.0.0.1")
    out = _address(client, h, folders["direct"], "192.168.1.173")
    assert out["address"].startswith("srt://192.168.1.82:9001?")
    assert "boucle locale" in out["address_note"]


def test_api_source_list_uses_bind_ip(world, monkeypatch):
    client, _, _, folders, login = world
    monkeypatch.setenv("INGEST_PUBLIC_HOST", "")
    monkeypatch.setenv("INGEST_BIND", "192.168.1.82")
    h = login("admin")
    assert client.post("/ingest/sources", headers=h, json=body(folders["direct"])).status_code == 201
    src = client.get("/ingest/sources", headers={**h, "Host": "192.168.1.173"}).json()["items"][0]
    assert src["address"].startswith("srt://192.168.1.82:9000?") and src["address_note"] is None
