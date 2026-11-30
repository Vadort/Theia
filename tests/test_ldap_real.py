"""Synchronisation AD/LDAP contre un VRAI annuaire (OpenLDAP dans un conteneur, osixia/openldap) : LDAPS et
StartTLS avec un certificat signé par une autorité générée pour le test, compte de service en lecture seule,
recherche paginée, entryUUID, memberOf, connexion avec le mot de passe de l'annuaire, erreurs de certificat, de
nom, de port, de compte et de base DN, compte supprimé de l'annuaire puis désactivé.

Ignoré sans Docker ni l'image (MAM_LDAP_IMAGE, osixia/openldap:1.5.0 par défaut). Active Directory n'est pas
disponible ici : ses spécificités (objectGUID binaire, filtre userAccountControl) sont couvertes par
tests/test_ldap_sync.py."""
import socket
import uuid

import ldap_container as lc
import pytest
from sqlalchemy import select

from mam import secretbox
from mam.auth import hash_password
from mam.ldapsync import SECRET_KEY, SETTINGS_KEY, validate
from mam.ldapsync.scheduler import LdapScheduler
from mam.models import AppSetting, Group, GroupMember, LdapSyncRun, User

RO_PW = lc.RO_PW
THEIA_ADMIN_PW = "mot de passe administrateur 1"


pytestmark = pytest.mark.skipif(not lc.available(), reason=f"Docker ou l'image {lc.IMAGE} absents")


@pytest.fixture(scope="module")
def directory(tmp_path_factory):
    d = lc.start(tmp_path_factory.mktemp("ldapcerts"))
    yield d
    d["admin"].unbind()
    lc.stop(d["name"])


def _cfg(d, **over):
    base = {"enabled": True, "host": "localhost", "port": d["ldaps"], "encryption": "ldaps", "ca_cert": d["ca"],
            "base_dn": "ou=people,dc=example,dc=org", "bind_dn": "cn=readonly,dc=example,dc=org",
            "user_filter": "(objectClass=inetOrgPerson)",
            "attributes": {"id": "entryUUID", "username": "uid", "email": "mail", "groups": "memberOf"},
            "interval_minutes": 1440, "missing_rule": "disable", "missing_max_percent": 100, "group_mappings": []}
    base.update(over)
    return base


@pytest.fixture
def admin_headers(ctx, monkeypatch):
    monkeypatch.setenv("MAM_SECRET_KEY", "k" * 48)
    client, _, Session, _ = ctx
    with Session() as s:
        s.add(User(username="admin", password_hash=hash_password(THEIA_ADMIN_PW), is_admin=True, is_active=True))
        s.commit()
    tok = client.post("/auth/login", json={"username": "admin", "password": THEIA_ADMIN_PW}).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def _body(cfg, password=RO_PW):
    return {**cfg, "bind_password": password}


@pytest.mark.parametrize("mode", ["ldaps", "starttls"])
def test_connection_test_ok(ctx, admin_headers, directory, mode):
    client, _, _, _ = ctx
    port = directory["ldaps"] if mode == "ldaps" else directory["plain"]
    r = client.post("/admin/ldap/test", headers=admin_headers, json=_body(_cfg(directory, encryption=mode, port=port)))
    out = r.json()
    assert r.status_code == 200 and out["ok"], out
    assert [s["step"] for s in out["steps"]] == ["connect", "tls", "bind", "search", "attributes"]
    assert {u["username"] for u in out["sample"]} == {"alice", "bob", "admin"}


@pytest.mark.parametrize("over,password,step,text", [
    ({"ca_cert": ""}, RO_PW, "tls", "certificat du serveur"),                       # autorité inconnue
    ({"host": "127.0.0.1"}, RO_PW, "tls", "ne correspond pas au nom"),             # nom absent du certificat
    ({"port": "plain"}, RO_PW, "tls", "négociation TLS"),                          # LDAPS sur le port 389
    ({}, "mauvais-mot-de-passe", "bind", "refusé par l'annuaire"),
    ({"base_dn": "ou=absent,dc=example,dc=org"}, RO_PW, "search", "introuvable"),
])
def test_connection_test_errors_explained(ctx, admin_headers, directory, over, password, step, text):
    client, _, _, _ = ctx
    if over.get("port") == "plain":
        over = {"port": directory["plain"]}
    r = client.post("/admin/ldap/test", headers=admin_headers, json=_body(_cfg(directory, **over), password))
    out = r.json()
    failed = [s for s in out["steps"] if not s["ok"]]
    assert not out["ok"] and failed[0]["step"] == step and text in failed[0]["detail"], out
    assert password not in r.text


def test_closed_port_reported(ctx, admin_headers, directory):
    client, _, _, _ = ctx
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        free = s.getsockname()[1]
    out = client.post("/admin/ldap/test", headers=admin_headers, json=_body(_cfg(directory, port=free))).json()
    assert out["steps"][0]["step"] == "connect" and "refusée" in out["steps"][0]["detail"]


def test_real_sync_groups_login_and_removed_account(ctx, admin_headers, directory):
    client, _, Session, queue = ctx
    with Session() as s:
        g = Group(name="Régie")
        s.add(g)
        s.commit()
        gid = str(g.id)
    cfg = _cfg(directory, encryption="starttls", port=directory["plain"],
               group_mappings=[{"ldap_dn": "cn=regie,ou=groups,dc=example,dc=org", "group_id": gid}])
    r = client.put("/admin/ldap", headers=admin_headers, json=_body(cfg))
    assert r.status_code == 200 and r.json()["secret_set"], r.text
    assert client.post("/admin/ldap/sync", headers=admin_headers).status_code == 202
    run_id = LdapScheduler(Session, queue.r).tick()            # le worker indexer exécute la demande
    with Session() as s:
        run = s.get(LdapSyncRun, run_id)
        assert run.trigger == "manual" and run.found == 3 and run.created == 2, (run.status, run.errors)
        assert any("déjà utilisé par un compte local" in e["message"] for e in run.errors)   # homonyme de « admin »
        users = {u.username: u for u in s.scalars(select(User))}
        alice = users["alice"]
        assert alice.auth_source == "ldap" and alice.email == "alice@example.org" and uuid.UUID(alice.external_id)
        assert users["admin"].auth_source == "local" and users["admin"].is_admin       # compte local intouché
        assert {(m.user_id, m.source) for m in s.scalars(select(GroupMember))} == {(alice.id, "ldap")}
        assert run.memberships == 1
    # Connexion avec le mot de passe de l'annuaire (StartTLS, certificat vérifié).
    assert client.post("/auth/login", json={"username": "alice", "password": "Alice-mot-de-passe-1"}).status_code == 200
    assert client.post("/auth/login", json={"username": "alice", "password": "faux"}).status_code == 401
    # Relance : aucun doublon.
    queue.r.delete("mam:ldap:sync:request")
    run2 = LdapScheduler(Session, queue.r)._run(validate(cfg), None)
    with Session() as s:
        assert (s.get(LdapSyncRun, run2).created, s.get(LdapSyncRun, run2).unchanged) == (0, 2)
    # bob supprimé de l'annuaire : désactivé (règle « désactiver »), connexion refusée ; jamais supprimé.
    assert directory["admin"].delete("uid=bob,ou=people,dc=example,dc=org")
    run3 = LdapScheduler(Session, queue.r)._run(validate(cfg), None)
    with Session() as s:
        run = s.get(LdapSyncRun, run3)
        bob = s.scalar(select(User).where(User.username == "bob"))
        assert run.disabled == 1 and bob is not None and not bob.is_active and bob.ldap_disabled
    assert client.post("/auth/login", json={"username": "bob", "password": "Bob-mot-de-passe-2"}).status_code == 401
    st = client.get("/admin/ldap", headers=admin_headers).json()
    assert st["synced_accounts"] == 2 and st["missing_accounts"] == 1 and st["last_run"]["disabled"] == 1
    assert [m["username"] for m in client.get("/admin/ldap/missing", headers=admin_headers).json()] == ["bob"]
    with Session() as s:
        token = s.get(AppSetting, SECRET_KEY).value["token"]
        assert RO_PW not in token and secretbox.decrypt(token) == RO_PW
        assert RO_PW not in str(s.get(AppSetting, SETTINGS_KEY).value)
