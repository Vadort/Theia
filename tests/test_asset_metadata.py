"""Métadonnées personnalisées d'un asset (paires clé/valeur) : lecture avec le droit `read`,
écriture avec `edit` (contrôlée par l'API), validation des entrées, audit sans les valeurs, index resynchronisé."""
import logging

import pytest
from sqlalchemy import select

from mam.auth import hash_password
from mam.models import Asset, AssetStatus, FolderGrant, FolderRole, SearchOutbox, User
from mam.permissions import create_folder

PASSWORD = "mot de passe solide"


@pytest.fixture
def world(ctx):
    """bob : Modification sur Projets, Lecture seule sur Archives, rien sur Direction."""
    client, _, Session, _ = ctx
    with Session() as s:
        bob = User(email="bob@example.org", password_hash=hash_password(PASSWORD), is_active=True)
        s.add(bob)
        s.flush()
        projets = create_folder(s, "Projets", None)
        archives = create_folder(s, "Archives", None)
        direction = create_folder(s, "Direction", None)
        s.add_all([FolderGrant(folder_id=projets.id, user_id=bob.id, role=FolderRole.EDITOR),
                   FolderGrant(folder_id=archives.id, user_id=bob.id, role=FolderRole.READER)])
        assets = {}
        for name, folder in (("p", projets), ("a", archives), ("d", direction)):
            a = Asset(title=f"média {name}", filename=f"{name}.mp4", mime_type="video/mp4", size_bytes=1,
                      storage_key=f"o/{name}", folder_id=folder.id, status=AssetStatus.INDEXED)
            s.add(a)
            s.flush()
            assets[name] = a.id
        s.get(Asset, assets["a"]).custom_metadata = [{"key": "Source", "value": "Archives INA"}]
        s.commit()
        s.execute(SearchOutbox.__table__.delete())
        s.commit()
    r = client.post("/auth/login", json={"email": "bob@example.org", "password": PASSWORD})
    return client, Session, {"Authorization": f"Bearer {r.json()['access_token']}"}, assets


def put(client, headers, asset_id, items):
    return client.put(f"/assets/{asset_id}/metadata", headers=headers, json={"items": items})


ITEMS = [{"key": "Réalisateur", "value": "Agnès Varda"}, {"key": "Saison", "value": "2"},
         {"key": "Notes", "value": "Plan large\nà recadrer"}]


def test_create_read_update_and_clear(world, caplog):
    client, Session, h, assets = world
    assert client.get(f"/assets/{assets['p']}", headers=h).json()["custom_metadata"] == []
    with caplog.at_level(logging.INFO, logger="mam.audit"):
        r = put(client, h, assets["p"], ITEMS)
    assert r.status_code == 200 and r.json()["custom_metadata"] == ITEMS          # ordre conservé
    assert client.get(f"/assets/{assets['p']}", headers=h).json()["custom_metadata"] == ITEMS
    audit = [r for r in caplog.records if getattr(r, "action", None) == "asset_metadata_updated"]
    assert audit and audit[0].items == 3
    assert "Varda" not in caplog.text                                              # valeurs jamais journalisées
    with Session() as s:
        assert assets["p"] in set(s.scalars(select(SearchOutbox.asset_id)))       # index resynchronisé

    changed = [{"key": "Réalisateur", "value": "Jacques Demy"}]
    assert put(client, h, assets["p"], changed).json()["custom_metadata"] == changed  # modification + retrait
    assert put(client, h, assets["p"], []).json()["custom_metadata"] == []           # tout retirer
    with Session() as s:
        assert s.get(Asset, assets["p"]).custom_metadata is None


def test_unchanged_metadata_is_a_no_op(world):
    client, Session, h, assets = world
    put(client, h, assets["p"], ITEMS)
    with Session() as s:
        version = s.get(Asset, assets["p"]).version
    assert put(client, h, assets["p"], ITEMS).status_code == 200
    with Session() as s:
        assert s.get(Asset, assets["p"]).version == version


def test_keys_and_values_are_normalized(world):
    client, _, h, assets = world
    r = put(client, h, assets["p"], [{"key": "  Lieu   de  tournage ", "value": "  Paris  "}])
    assert r.json()["custom_metadata"] == [{"key": "Lieu de tournage", "value": "Paris"}]


def test_read_only_can_read_but_not_write(world, caplog):
    client, Session, h, assets = world
    assert client.get(f"/assets/{assets['a']}", headers=h).json()["custom_metadata"] == [
        {"key": "Source", "value": "Archives INA"}]
    with caplog.at_level(logging.INFO, logger="mam.audit"):
        r = put(client, h, assets["a"], ITEMS)
    assert r.status_code == 403 and "edit" in r.json()["detail"]
    assert any(getattr(x, "action", None) == "access_denied" for x in caplog.records)
    with Session() as s:
        assert s.get(Asset, assets["a"]).custom_metadata == [{"key": "Source", "value": "Archives INA"}]


def test_forbidden_or_unknown_asset_hidden(world):
    client, Session, h, assets = world
    assert put(client, h, assets["d"], ITEMS).status_code == 404
    assert put(client, h, "00000000-0000-0000-0000-000000000000", ITEMS).status_code == 404
    with Session() as s:
        assert s.get(Asset, assets["d"]).custom_metadata is None


def test_authentication_and_token_scope_required(world):
    client, _, h, assets = world
    assert client.put(f"/assets/{assets['p']}/metadata", json={"items": ITEMS}).status_code == 401
    token = client.post("/tokens", headers=h, json={"name": "lecture", "scopes": ["read"], "expires_in_days": 1}).json()["token"]
    th = {"Authorization": f"Bearer {token}"}
    assert put(client, th, assets["p"], ITEMS).status_code == 403
    assert client.get(f"/assets/{assets['p']}", headers=th).status_code == 200


@pytest.mark.parametrize("items", [
    [{"key": "", "value": "x"}],                                   # clé vide
    [{"key": "   ", "value": "x"}],                                # clé faite d'espaces
    [{"key": "Lieu", "value": "  "}],                              # valeur vide
    [{"key": "k" * 65, "value": "x"}],                             # clé trop longue
    [{"key": "k", "value": "v" * 2001}],                           # valeur trop longue
    [{"key": "a\x00b", "value": "x"}],                             # caractère de contrôle
    [{"key": "a\nb", "value": "x"}],                               # retour à la ligne dans une clé
    [{"key": "k", "value": "a\x1bb"}],                             # séquence d'échappement
    [{"key": "Lieu", "value": "a"}, {"key": "LIEU", "value": "b"}],  # doublon (casse ignorée)
    [{"key": f"k{i}", "value": "v"} for i in range(51)],          # trop de paires
    [{"key": "k"}],                                                # valeur manquante
    [{"key": "k", "value": 3}],                                    # valeur non textuelle
])
def test_invalid_items_refused(world, items):
    client, Session, h, assets = world
    assert put(client, h, assets["p"], items).status_code == 422
    with Session() as s:
        assert s.get(Asset, assets["p"]).custom_metadata is None


def test_limits_accepted(world):
    client, _, h, assets = world
    items = [{"key": "k" * 63 + str(i % 10), "value": "v" * 2000} for i in range(10)]
    items += [{"key": f"clé {i}", "value": "v"} for i in range(40)]
    assert put(client, h, assets["p"], items).status_code == 200
