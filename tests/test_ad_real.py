"""Synchronisation contre un VRAI Active Directory (Samba AD DC dans un conteneur, tests/ad_container.py) : schéma,
objectGUID binaire, comptes désactivés, noms accentués et à virgule, groupes, pagination au-delà de 1 000 comptes,
déplacement et renommage sans doublon, mots de passe expirés, connexion par l'interface.

Ignoré sans Docker ni l'image locale (docker build -t theia-essai-samba-ad:local tests/fixtures/samba-ad)."""
import time

import ad_container as ac
import pytest
from sqlalchemy import func, select

from mam.auth import hash_password
from mam.ldapsync import PRESETS, validate
from mam.ldapsync.scheduler import LdapScheduler
from mam.models import Group, GroupMember, LdapSyncRun, User

pytestmark = pytest.mark.skipif(not ac.available(), reason=f"Docker ou l'image {ac.IMAGE} absents")
OU, GROUPS = f"OU=Régie finale,{ac.BASE}", f"OU=Groupes,{ac.BASE}"
PW = {"alice": "Alice-Martin-1", "jdupont": "Jean-Dupont-2", "parti": "Compte-Parti-3", "expire": "Compte-Expire-4",
      "imbrique": "Compte-Imbrique-5"}
MANY = 1200


@pytest.fixture(scope="module")
def ad(tmp_path_factory):
    d = ac.start(tmp_path_factory.mktemp("adcerts"))
    try:
        ac.tool(d, f"""
samba-tool ou create 'OU=Régie finale' ; samba-tool ou create 'OU=Archives' ; samba-tool ou create 'OU=Groupes'
samba-tool user create svc-theia '{ac.SVC_PW}'
samba-tool user create alice '{PW["alice"]}' --userou='OU=Régie finale' --given-name=Alice --surname=Martin --mail-address=Alice@essai.lan
samba-tool user create jdupont '{PW["jdupont"]}' --userou='OU=Régie finale' --given-name=Jean --surname=Dupont
samba-tool user create parti '{PW["parti"]}' --userou='OU=Régie finale' && samba-tool user disable parti
samba-tool user create expire '{PW["expire"]}' --userou='OU=Régie finale' --must-change-at-next-login
samba-tool user create imbrique '{PW["imbrique"]}' --userou='OU=Régie finale'
samba-tool group add monteurs --groupou='OU=Groupes' ; samba-tool group addmembers monteurs alice
samba-tool group add stagiaires --groupou='OU=Groupes' ; samba-tool group addmembers stagiaires imbrique
samba-tool group addmembers monteurs stagiaires
""")
        # Nom affiché « NOM, Prénom » : fréquent dans AD ; la virgule est échappée dans le DN.
        d["admin"].modify_dn(f"CN=Jean Dupont,{OU}", "CN=DUPONT\\, Jean")
        yield d
    finally:
        d["admin"].unbind()
        ac.stop(d["name"])


def _cfg(d, **over):
    ad_ = PRESETS["ad"]
    return {"directory_type": "ad", "enabled": True, "host": "localhost", "port": d["ldaps"], "encryption": "ldaps", "ca_cert": d["ca"],
            "base_dn": OU, "bind_dn": ac.SVC_DN, "user_filter": ad_["user_filter"], "attributes": dict(ad_["attributes"]),
            "interval_minutes": 1440, "missing_rule": "disable", "missing_max_percent": 100, "group_mappings": [], **over}


@pytest.fixture
def admin(ctx, monkeypatch):
    monkeypatch.setenv("MAM_SECRET_KEY", "k" * 48)
    client, _, Session, _ = ctx
    with Session() as s:
        s.add(User(username="admin", password_hash=hash_password("mot de passe administrateur 1"), is_admin=True, is_active=True))
        s.commit()
    tok = client.post("/auth/login", json={"username": "admin", "password": "mot de passe administrateur 1"}).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def _sync(ctx, admin, cfg) -> LdapSyncRun:
    """Réglage enregistré et synchronisation demandée comme depuis l'interface, puis exécutée par l'indexer."""
    client, _, Session, queue = ctx
    r = client.put("/admin/ldap", headers=admin, json={**cfg, "bind_password": ac.SVC_PW})
    assert r.status_code == 200, r.text
    assert client.post("/admin/ldap/sync", headers=admin).status_code == 202
    run_id = LdapScheduler(Session, queue.r).tick()
    with Session() as s:
        return s.get(LdapSyncRun, run_id)


def _login(ctx, name, password):
    return ctx[0].post("/auth/login", json={"username": name, "password": password}).status_code


@pytest.mark.parametrize("mode,bind", [("ldaps", ac.SVC_DN), ("starttls", ac.SVC_DN), ("ldaps", "svc-theia@essai.lan")])
def test_connection_test_ok(ctx, admin, ad, mode, bind):
    cfg = _cfg(ad, encryption=mode, port=ad["ldaps" if mode == "ldaps" else "plain"], bind_dn=bind)
    out = ctx[0].post("/admin/ldap/test", headers=admin, json={**cfg, "bind_password": ac.SVC_PW}).json()
    assert out["ok"], out
    names = {u["username"] for u in out["sample"]}
    assert {"alice", "jdupont"} <= names and "parti" not in names            # compte désactivé dans AD : exclu


def test_wrong_service_password_explained(ctx, admin, ad):
    out = ctx[0].post("/admin/ldap/test", headers=admin, json={**_cfg(ad), "bind_password": "faux"}).json()
    failed = [s for s in out["steps"] if not s["ok"]]
    assert not out["ok"] and failed[0]["step"] == "bind" and "refusé par l'annuaire" in failed[0]["detail"]


def test_sync_groups_login_move_rename_disable(ctx, admin, ad):
    _, _, Session, _ = ctx
    with Session() as s:
        g = Group(name="Montage")
        s.add(g)
        s.commit()
        gid = g.id
    cfg = _cfg(ad, group_mappings=[{"ldap_dn": f"cn=Monteurs, ou=groupes, {ac.BASE.lower()}", "group_id": str(gid)}])
    run = _sync(ctx, admin, cfg)
    assert (run.status, run.found, run.created) == ("success", 4, 4), run.errors
    with Session() as s:
        users = {u.username: u for u in s.scalars(select(User).where(User.auth_source == "ldap"))}
        assert set(users) == {"alice", "jdupont", "expire", "imbrique"} and users["alice"].email == "alice@essai.lan"
        assert "\\," in users["jdupont"].ldap_dn and not any(u.is_admin for u in users.values())
        ids = {n: (u.id, u.external_id) for n, u in users.items()}
        # Appartenance directe seulement : « imbrique » n'est membre de monteurs que par le groupe stagiaires.
        assert set(s.scalars(select(GroupMember.user_id))) == {users["alice"].id}
    # objectGUID : même identifiant que celui affiché par les outils d'AD.
    shown = ac.tool(ad, "samba-tool user show alice --attributes=objectGUID")
    assert ids["alice"][1] in shown.lower()

    assert _login(ctx, "alice", PW["alice"]) == 200 and _login(ctx, "jdupont", PW["jdupont"]) == 200
    assert _login(ctx, "alice", "faux") == 401 and _login(ctx, "alice", "") in (401, 422)
    assert _login(ctx, "expire", PW["expire"]) == 401                        # mot de passe à changer dans AD d'abord
    assert _login(ctx, "parti", PW["parti"]) == 401

    # Mot de passe changé dans AD : le nouveau marche aussitôt, sans synchronisation.
    ac.tool(ad, "samba-tool user setpassword jdupont --newpassword='Nouveau-Dupont-9'")
    assert _login(ctx, "jdupont", "Nouveau-Dupont-9") == 200

    # Renommé et déplacé dans une autre OU : même compte (objectGUID), aucun doublon.
    wide = {**cfg, "base_dn": ac.BASE, "user_filter": "(&" + cfg["user_filter"] + "(!(cn=svc-theia))(!(cn=Administrator))(!(cn=dns-*)))"}
    ac.tool(ad, "samba-tool user rename alice --samaccountname=alice.martin --surname=Durand && samba-tool user move alice.martin 'OU=Archives'")
    run = _sync(ctx, admin, wide)
    assert run.created == 0 and run.updated == 1 and run.status == "success", (run.errors, run.message)
    with Session() as s:
        moved = s.scalar(select(User).where(User.username == "alice.martin"))
        assert (moved.id, moved.external_id) == ids["alice"] and "OU=Archives" in moved.ldap_dn
    assert _login(ctx, "alice.martin", PW["alice"]) == 200

    # Désactivé dans AD : connexion refusée tout de suite, compte Theia désactivé à la synchronisation, puis réactivé.
    ac.tool(ad, "samba-tool user disable alice.martin")
    assert _login(ctx, "alice.martin", PW["alice"]) == 401
    run = _sync(ctx, admin, wide)
    assert run.disabled == 1 and run.missing == 1
    ac.tool(ad, "samba-tool user enable alice.martin")
    run = _sync(ctx, admin, wide)
    assert run.reactivated == 1 and _login(ctx, "alice.martin", PW["alice"]) == 200


def test_more_than_a_thousand_accounts_read_by_pages(ctx, admin, ad):
    """AD ne rend que 1 000 entrées par réponse (MaxPageSize) : la lecture paginée doit toutes les trouver."""
    _, _, Session, _ = ctx
    ou = f"OU=Masse,{ac.BASE}"
    ad["admin"].add(ou, "organizationalUnit")
    ad["admin"].raise_exceptions = True
    for i in range(MANY):
        ad["admin"].add(f"CN=Compte {i:04d},{ou}", ["user"], {"sAMAccountName": f"masse{i:04d}", "userAccountControl": 544})
    cfg = _cfg(ad, base_dn=ou, missing_rule="flag")
    t = time.monotonic()
    run = _sync(ctx, admin, cfg)
    took = time.monotonic() - t
    assert (run.found, run.created, run.status) == (MANY, MANY, "success"), run.errors
    run = LdapScheduler(Session, ctx[3].r)._run(validate(cfg), None)
    with Session() as s:
        again = s.get(LdapSyncRun, run)
        assert (again.created, again.unchanged) == (0, MANY)
        assert s.scalar(select(func.count()).select_from(User).where(User.auth_source == "ldap")) == MANY
    print(f"{MANY} comptes synchronisés en {took:.1f} s")
