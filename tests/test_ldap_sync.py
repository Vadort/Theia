"""Synchronisation AD/LDAP : configuration (validation, secret chiffré jamais renvoyé), moteur (création, mise à jour,
pas de doublon, comptes locaux intouchables, absents signalés ou désactivés avec seuil de protection, groupes),
reprise après interruption, planification (une par jour par défaut, demande manuelle unique), connexion avec le
mot de passe de l'annuaire et droits d'accès. Annuaire simulé ici ; annuaire réel : tests/test_ldap_real.py."""
import json
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from mam import secretbox
from mam.auth import hash_password
from mam.ldapsync import (LOCK_KEY, PASSWORD_MARKER, REQUEST_KEY, SECRET_KEY, SETTINGS_KEY, ConfigError, norm_dn,
                          validate)
from mam.ldapsync.directory import DirectoryError, DirectoryUnavailable, DirUser, stable_id
from mam.ldapsync.scheduler import LdapScheduler, is_due, mark_stale
from mam.ldapsync.sync import run_sync, utcnow
from mam.models import AppSetting, AuditEvent, Group, GroupMember, LdapSyncRun, User, UserSession

KEY = "k" * 48
ADMIN_PW = "mot de passe administrateur 1"
GRP = "CN=Régie,OU=Groupes,DC=exemple,DC=local"
BASE_CFG = {"enabled": True, "host": "dc1.exemple.local", "port": 636, "encryption": "ldaps", "ca_cert": "",
            "base_dn": "DC=exemple,DC=local", "bind_dn": "CN=svc-theia,OU=Services,DC=exemple,DC=local",
            "user_filter": "(objectClass=user)",
            "attributes": {"id": "objectGUID", "username": "sAMAccountName", "email": "mail", "groups": "memberOf"},
            "interval_minutes": 1440, "missing_rule": "flag", "missing_max_percent": 20, "group_mappings": []}


def du(name, ext=None, email=None, groups=()):
    return DirUser(external_id=ext or f"id-{name}", dn=f"CN={name},OU=Users,DC=exemple,DC=local", username=name,
                   email=email, groups={norm_dn(g) for g in groups})


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setenv("MAM_SECRET_KEY", KEY)


def new_run(Session, trigger="auto"):
    with Session() as s:
        r = LdapSyncRun(trigger=trigger, status="running", started_at=utcnow(), heartbeat_at=utcnow(), errors=[])
        s.add(r)
        s.commit()
        return r.id


def sync(Session, users, **cfg):
    run_id = new_run(Session)
    rep = run_sync(Session, validate({**BASE_CFG, **cfg}), lambda: iter(users), run_id)
    with Session() as s:
        return rep, s.get(LdapSyncRun, run_id)


def accounts(Session):
    with Session() as s:
        return {u.username: u for u in s.scalars(select(User))}


# --- Configuration -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("field,value", [
    ("host", "ldap://dc1"), ("host", "dc1.local:636"), ("port", 0), ("encryption", "none"), ("base_dn", "pas un dn"),
    ("bind_dn", "svc-theia"), ("user_filter", "objectClass=user"), ("user_filter", "(&(a=b)"),
    ("interval_minutes", 5), ("interval_minutes", 20000), ("missing_rule", "delete"), ("missing_max_percent", 0),
    ("ca_cert", "-----BEGIN CERTIFICATE-----\nabc\n-----END CERTIFICATE-----"),
])
def test_invalid_config_rejected_with_field(field, value):
    with pytest.raises(ConfigError) as e:
        validate({**BASE_CFG, field: value})
    assert e.value.field == field


def test_valid_config_defaults_daily_and_upn_bind():
    cfg = validate({**BASE_CFG, "bind_dn": "svc-theia@exemple.local", "interval_minutes": 1440})
    assert cfg["interval_minutes"] == 1440 and cfg["encryption"] == "ldaps"
    from mam.ldapsync import DEFAULTS
    assert DEFAULTS["interval_minutes"] == 1440 and DEFAULTS["missing_rule"] == "flag"   # une fois par jour, signaler
    with pytest.raises(ConfigError) as e:   # correspondances sans attribut de groupes
        validate({**BASE_CFG, "attributes": {**BASE_CFG["attributes"], "groups": ""},
                  "group_mappings": [{"ldap_dn": GRP, "group_id": str(uuid.uuid4())}]})
    assert e.value.field == "attributes.groups"


def test_stable_id_formats():
    g = uuid.uuid4()
    assert stable_id(g.bytes_le) == str(g)                        # objectGUID (AD, binaire)
    assert stable_id(str(g).upper().encode()) == str(g)           # entryUUID (texte)
    assert stable_id(b"\x01\x02") == "0102"


def test_secretbox_roundtrip_and_key_change(monkeypatch):
    token = secretbox.encrypt("S3cret!")
    assert token.startswith("fernet1:") and "S3cret" not in token
    assert secretbox.decrypt(token) == "S3cret!"
    monkeypatch.setenv("MAM_SECRET_KEY", "z" * 48)
    with pytest.raises(secretbox.SecretUnreadable):
        secretbox.decrypt(token)
    monkeypatch.setenv("MAM_SECRET_KEY", "")
    with pytest.raises(secretbox.SecretKeyMissing):
        secretbox.encrypt("x")


# --- Moteur ----------------------------------------------------------------------------------------------------------

def test_create_update_rename_no_duplicate(ctx):
    _, _, Session, _ = ctx
    rep, run = sync(Session, [du("jdupont", email="j.dupont@exemple.local"), du("mmartin")])
    assert (run.status, run.created, run.found) == ("success", 2, 2)
    u = accounts(Session)["jdupont"]
    assert u.auth_source == "ldap" and u.password_hash == PASSWORD_MARKER and not u.is_admin and u.email == "j.dupont@exemple.local"
    rep, run = sync(Session, [du("jdupont", email="j.dupont@exemple.local"), du("mmartin")])     # relance : identique
    assert (run.created, run.updated, run.unchanged) == (0, 0, 2)
    rep, run = sync(Session, [du("jean.dupont", ext="id-jdupont"), du("mmartin")])                # renommé dans l'AD
    assert (run.created, run.updated) == (0, 1)
    acc = accounts(Session)
    assert "jean.dupont" in acc and "jdupont" not in acc and len(acc) == 2


def test_local_accounts_never_touched(ctx):
    _, _, Session, _ = ctx
    with Session() as s:
        s.add(User(username="admin", password_hash=hash_password(ADMIN_PW), is_admin=True, is_active=True))
        s.add(User(username="regie", email="regie@exemple.local", password_hash=hash_password(ADMIN_PW), is_active=True))
        s.commit()
    rep, run = sync(Session, [du("admin"), du("autre", email="regie@exemple.local")], missing_rule="disable")
    acc = accounts(Session)
    assert acc["admin"].auth_source == "local" and acc["admin"].is_admin and acc["admin"].is_active   # intouché
    assert acc["admin"].password_hash != PASSWORD_MARKER
    assert acc["autre"].email is None                                         # e-mail d'un compte local : laissé vide
    assert run.status == "partial" and any("déjà utilisé par un compte local" in e["message"] for e in run.errors)
    sync(Session, [du("autre")], missing_rule="disable")                       # comptes locaux jamais « absents »
    assert accounts(Session)["admin"].is_active and accounts(Session)["regie"].is_active


def test_missing_flag_then_disable_then_reactivate(ctx):
    _, _, Session, _ = ctx
    users = [du(f"u{i}") for i in range(10)]
    sync(Session, users)
    rep, run = sync(Session, users[1:])                                       # règle par défaut : signaler
    u0 = accounts(Session)["u0"]
    assert run.missing == 1 and u0.ldap_missing_since is not None and u0.is_active
    with Session() as s:                                                     # session ouverte du compte
        s.add(UserSession(user_id=u0.id, token_hash="h" * 64, expires_at=utcnow() + timedelta(hours=1),
                          last_seen_at=utcnow()))
        s.commit()
    rep, run = sync(Session, users[1:], missing_rule="disable")
    u0 = accounts(Session)["u0"]
    assert run.disabled == 1 and not u0.is_active and u0.ldap_disabled
    with Session() as s:
        assert s.scalar(select(UserSession).where(UserSession.user_id == u0.id)).revoked_at is not None
        assert s.scalar(select(AuditEvent).where(AuditEvent.action == "ldap_user_disabled")) is not None
    rep, run = sync(Session, users, missing_rule="disable")                  # réapparaît : réactivé
    u0 = accounts(Session)["u0"]
    assert run.reactivated == 1 and u0.is_active and not u0.ldap_disabled and u0.ldap_missing_since is None
    assert len(accounts(Session)) == 10                                      # jamais supprimé ni dupliqué


def test_disable_protection_threshold_and_empty_or_failed_search(ctx):
    _, _, Session, _ = ctx
    users = [du(f"u{i}") for i in range(10)]
    sync(Session, users)
    rep, run = sync(Session, users[:5], missing_rule="disable")              # 50 % > 20 % : aucun désactivé
    assert run.disabled == 0 and run.status == "partial" and "protection" in run.errors[0]["message"]
    assert all(u.is_active for u in accounts(Session).values())
    rep, run = sync(Session, [], missing_rule="disable")                     # annuaire vide : rien n'est touché
    assert run.status == "partial" and run.missing == 0 and "aucun compte" in run.message

    def broken():
        yield users[0]
        raise DirectoryUnavailable("search", "l'annuaire a cessé de répondre pendant la recherche")
    run_id = new_run(Session)
    run_sync(Session, validate({**BASE_CFG, "missing_rule": "disable"}), broken, run_id)
    with Session() as s:
        run = s.get(LdapSyncRun, run_id)
        assert run.status == "failed" and "cessé de répondre" in run.message and run.disabled == 0
    assert all(u.is_active for u in accounts(Session).values())


def test_admin_synced_account_flagged_never_disabled(ctx):
    _, _, Session, _ = ctx
    users = [du(f"u{i}") for i in range(10)]
    sync(Session, users)
    with Session() as s:
        s.scalar(select(User).where(User.username == "u0")).is_admin = True
        s.commit()
    rep, run = sync(Session, users[1:], missing_rule="disable")
    assert accounts(Session)["u0"].is_active and run.disabled == 0
    assert any("jamais désactivé" in e["message"] for e in run.errors)


def test_group_mappings_add_remove_keep_manual(ctx):
    _, _, Session, _ = ctx
    with Session() as s:
        g = Group(name="Régie")
        other = Group(name="Archives")
        s.add_all([g, other])
        s.commit()
        gid, oid = str(g.id), str(other.id)
    maps = [{"ldap_dn": GRP, "group_id": gid}]
    rep, run = sync(Session, [du("aa", groups=[GRP.upper().replace(",", ", ")]), du("bb")], group_mappings=maps)
    with Session() as s:
        members = {(m.user_id, m.source) for m in s.scalars(select(GroupMember).where(GroupMember.group_id == uuid.UUID(gid)))}
    a, b = accounts(Session)["aa"], accounts(Session)["bb"]
    assert members == {(a.id, "ldap")} and run.memberships == 1                # DN comparé sans casse ni espaces
    with Session() as s:                                                      # ajout manuel par un administrateur
        s.add(GroupMember(group_id=uuid.UUID(gid), user_id=b.id, source="manual"))
        s.add(GroupMember(group_id=uuid.UUID(oid), user_id=a.id, source="ldap"))   # ancienne correspondance supprimée
        s.commit()
    rep, run = sync(Session, [du("aa"), du("bb")], group_mappings=maps)          # a n'est plus membre dans l'AD
    with Session() as s:
        left = {(m.group_id, m.user_id, m.source) for m in s.scalars(select(GroupMember))}
    assert left == {(uuid.UUID(gid), b.id, "manual")}                         # ajout manuel conservé


def test_interrupted_run_resumes_without_duplicates(ctx):
    _, _, Session, _ = ctx
    users = [du(f"u{i}") for i in range(6)]

    def crash():
        yield from users[:3]
        raise KeyboardInterrupt          # arrêt brutal du service en pleine lecture
    run_id = new_run(Session)
    with pytest.raises(KeyboardInterrupt):
        run_sync(Session, validate(BASE_CFG), crash, run_id)
    assert len(accounts(Session)) == 3                                        # comptes déjà validés : cohérents
    with Session() as s:
        run = s.get(LdapSyncRun, run_id)
        run.heartbeat_at = run.started_at = utcnow() - timedelta(hours=1)
        s.commit()
        assert mark_stale(s) == 1 and s.get(LdapSyncRun, run_id).status == "interrupted"
    rep, run = sync(Session, users)
    assert (run.created, run.unchanged) == (3, 3) and len(accounts(Session)) == 6


# --- Planification ---------------------------------------------------------------------------------------------------

def _store(Session, cfg=None, password="motdepasse-svc"):
    with Session() as s:
        s.merge(AppSetting(key=SETTINGS_KEY, value=validate({**BASE_CFG, **(cfg or {})})))
        if password:
            s.merge(AppSetting(key=SECRET_KEY, value={"token": secretbox.encrypt(password)}))
        s.commit()


def test_scheduler_daily_manual_lock_and_missing_secret(ctx):
    _, _, Session, queue = ctx
    seen = []

    def factory(cfg, password):
        seen.append(password)
        return lambda: iter([du("a")])
    sch = LdapScheduler(Session, queue.r, fetch_factory=factory)
    assert sch.tick() is None                                                  # non configurée
    _store(Session)
    first = sch.tick()
    assert first is not None and seen == ["motdepasse-svc"]                    # jamais exécutée : tout de suite
    assert sch.tick() is None                                                  # pas avant 24 h
    with Session() as s:
        s.get(LdapSyncRun, first).started_at = utcnow() - timedelta(hours=25)
        s.commit()
        assert is_due(s, validate(BASE_CFG))
    assert sch.tick() is not None                                              # échéance passée
    queue.r.set(REQUEST_KEY, json.dumps({"by": str(uuid.uuid4())}))
    queue.r.set(LOCK_KEY, "autre-worker")                                      # un autre worker synchronise
    assert sch.tick() is None and queue.r.exists(REQUEST_KEY)
    queue.r.delete(LOCK_KEY)
    manual = sch.tick()
    with Session() as s:
        assert s.get(LdapSyncRun, manual).trigger == "manual" and not queue.r.exists(REQUEST_KEY)
    with Session() as s:
        s.delete(s.get(AppSetting, SECRET_KEY))
        s.commit()
    queue.r.set(REQUEST_KEY, "{}")
    failed = sch.tick()
    with Session() as s:
        run = s.get(LdapSyncRun, failed)
        assert run.status == "failed" and "mot de passe du compte de service" in run.message


# --- API -------------------------------------------------------------------------------------------------------------

@pytest.fixture
def admin(ctx):
    client, _, Session, _ = ctx
    with Session() as s:
        s.add(User(username="admin", password_hash=hash_password(ADMIN_PW), is_admin=True, is_active=True))
        s.add(User(username="lecteur", password_hash=hash_password(ADMIN_PW), is_active=True))
        s.commit()
    tok = client.post("/auth/login", json={"username": "admin", "password": ADMIN_PW}).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def _body(**over):
    b = {k: v for k, v in BASE_CFG.items()}
    b.update(over)
    return b


def test_api_config_secret_never_returned_and_audited(ctx, admin):
    client, _, Session, _ = ctx
    r = client.get("/admin/ldap", headers=admin)
    assert r.status_code == 200 and r.json()["config"]["interval_minutes"] == 1440 and not r.json()["secret_set"]
    r = client.put("/admin/ldap", headers=admin, json=_body())                 # activation sans mot de passe
    assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "bind_password"
    r = client.put("/admin/ldap", headers=admin, json=_body(bind_password="Tr3s-Secret!"))
    assert r.status_code == 200 and r.json()["secret_set"] and r.json()["config"]["enabled"]
    assert "Tr3s-Secret" not in r.text
    with Session() as s:
        stored = s.get(AppSetting, SECRET_KEY).value["token"]
        assert "Tr3s-Secret" not in json.dumps(s.get(AppSetting, SETTINGS_KEY).value) and "Tr3s" not in stored
        assert secretbox.decrypt(stored) == "Tr3s-Secret!"
        ev = s.scalars(select(AuditEvent).where(AuditEvent.action == "ldap_config_updated")).all()[-1]
        assert "bind_password" in ev.details["changes"] and "Tr3s" not in json.dumps(ev.details)
    r = client.put("/admin/ldap", headers=admin, json=_body(interval_minutes=60))        # mot de passe conservé
    assert r.status_code == 200 and r.json()["secret_set"] and r.json()["config"]["interval_minutes"] == 60
    for call in (client.put, client.post):                                               # autre serveur : à ressaisir
        path = "/admin/ldap" if call == client.put else "/admin/ldap/test"
        r = call(path, headers=admin, json=_body(host="dc2.exemple.local"))
        assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "bind_password", path
    r = client.put("/admin/ldap", headers=admin, json=_body(host="dc2.exemple.local", bind_password="Tr3s-Secret!"))
    assert r.status_code == 200 and r.json()["config"]["host"] == "dc2.exemple.local"
    r = client.put("/admin/ldap", headers=admin, json=_body(host="ldap://dc2"))
    assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "host"
    r = client.put("/admin/ldap", headers=admin, json=_body(group_mappings=[{"ldap_dn": GRP, "group_id": str(uuid.uuid4())}]))
    assert r.status_code == 422 and "groupe Theia inconnu" in r.json()["detail"][0]["msg"]


def test_api_secret_requires_key(ctx, admin, monkeypatch):
    client, _, _, _ = ctx
    monkeypatch.setenv("MAM_SECRET_KEY", "")
    r = client.put("/admin/ldap", headers=admin, json=_body(enabled=False, bind_password="x"))
    assert r.status_code == 422 and "MAM_SECRET_KEY" in r.json()["detail"][0]["msg"]
    assert "MAM_SECRET_KEY" in client.get("/admin/ldap", headers=admin).json()["secret_problem"]


def test_api_sync_now_single_request(ctx, admin):
    client, _, _, queue = ctx
    assert client.post("/admin/ldap/sync", headers=admin).status_code == 409         # désactivée
    client.put("/admin/ldap", headers=admin, json=_body(bind_password="secret-svc"))
    r = client.post("/admin/ldap/sync", headers=admin)
    assert r.status_code == 202 and r.json()["requested"]
    r = client.post("/admin/ldap/sync", headers=admin)                                 # double clic
    assert r.status_code == 409 and "déjà demandée" in r.json()["detail"]
    assert queue.r.exists(REQUEST_KEY)


def test_api_test_endpoint_reports_steps(ctx, admin, monkeypatch):
    client, _, _, _ = ctx
    import mam.api.ldap_routes as routes

    def refused(cfg, user, password):
        raise DirectoryUnavailable("tls", "certificat du serveur dc1.exemple.local:636 refusé (autorité inconnue ou expirée)")
    monkeypatch.setattr(routes, "connect", refused)
    r = client.post("/admin/ldap/test", headers=admin, json=_body(bind_password="x"))
    steps = r.json()["steps"]
    assert r.status_code == 200 and not r.json()["ok"]
    assert [s["ok"] for s in steps] == [True, False] and "certificat" in steps[1]["detail"]

    class Conn:
        def unbind(self):
            pass
    monkeypatch.setattr(routes, "connect", lambda cfg, user, password: Conn())
    monkeypatch.setattr(routes, "iter_users", lambda conn, cfg, limit=None: iter([du("a", email="a@x.fr", groups=[GRP])]))
    r = client.post("/admin/ldap/test", headers=admin, json=_body(bind_password="x"))
    assert r.json()["ok"] and r.json()["sample"] == [{"username": "a", "email": "a@x.fr", "groups": 1}]
    r = client.post("/admin/ldap/test", headers=admin, json=_body())                   # sans mot de passe enregistré
    assert not r.json()["ok"] and r.json()["steps"][0]["step"] == "secret"


def test_api_admin_only(ctx, admin):
    client, _, _, _ = ctx
    tok = client.post("/auth/login", json={"username": "lecteur", "password": ADMIN_PW}).json()["access_token"]
    h = {"Authorization": f"Bearer {tok}"}
    for method, path in (("get", "/admin/ldap"), ("put", "/admin/ldap"), ("post", "/admin/ldap/test"),
                         ("post", "/admin/ldap/sync"), ("get", "/admin/ldap/runs"), ("get", "/admin/ldap/missing"),
                         ("delete", "/admin/ldap/secret")):
        kw = {"json": _body()} if method in ("put", "post") else {}
        assert getattr(client, method)(path, headers=h, **kw).status_code == 403, path
        assert getattr(client, method)(path, **kw).status_code == 401, path


def test_delegated_manager_cannot_redirect_directory_nor_map_stronger_group(ctx, admin):
    from mam.models import Group, GroupCapability, User, UserCapability
    client, _, Session, _ = ctx
    assert client.put("/admin/ldap", headers=admin, json=_body(bind_password="Tr3s-Secret!")).status_code == 200
    with Session() as s:
        s.add(UserCapability(user_id=s.query(User).filter_by(username="lecteur").one().id, capability="directory.manage"))
        weak, strong = Group(name="Simple"), Group(name="Fort")
        s.add_all([weak, strong])
        s.flush()
        s.add(GroupCapability(group_id=strong.id, capability="storages.manage"))
        s.commit()
        weak_id, strong_id = str(weak.id), str(strong.id)
    tok = client.post("/auth/login", json={"username": "lecteur", "password": ADMIN_PW}).json()["access_token"]
    h = {"Authorization": f"Bearer {tok}"}
    for over in ({"host": "pirate.example"}, {"port": 1636}, {"user_filter": "(cn=*)"}, {"base_dn": "DC=pirate"},
                 {"attributes": {**_body()["attributes"], "username": "description"}}):
        assert client.put("/admin/ldap", headers=h, json=_body(bind_password="x", **over)).status_code == 403, over
        assert client.post("/admin/ldap/test", headers=h, json=_body(bind_password="x", **over)).status_code == 403, over
    assert client.put("/admin/ldap", headers=h, json=_body(interval_minutes=120)).status_code == 200
    grp = lambda gid: _body(group_mappings=[{"ldap_dn": GRP, "group_id": gid}])  # noqa: E731
    assert client.put("/admin/ldap", headers=h, json=grp(strong_id)).status_code == 403
    assert client.put("/admin/ldap", headers=h, json=grp(weak_id)).status_code == 200
    assert client.put("/admin/ldap", headers=admin, json=grp(strong_id)).status_code == 200
    assert client.put("/admin/ldap", headers=h, json=grp(strong_id)).status_code == 200      # déjà choisie par un administrateur


# --- Connexion avec le mot de passe de l'annuaire -------------------------------------------------------------------

def test_login_with_directory_password(ctx, admin, monkeypatch):
    client, _, Session, _ = ctx
    _store(Session)
    sync(Session, [du("jdupont")])
    import mam.ldapsync.directory as d
    calls = []

    def check(cfg, dn, password):
        calls.append((dn, password))
        if password == "panne":
            raise DirectoryUnavailable("connect", "dc1 ne répond pas")
        return password == "bon-mot-de-passe"
    monkeypatch.setattr(d, "check_password", check)
    r = client.post("/auth/login", json={"username": "jdupont", "password": "bon-mot-de-passe"})
    assert r.status_code == 200 and calls[-1][0].startswith("CN=jdupont")
    assert client.post("/auth/login", json={"username": "jdupont", "password": "mauvais"}).status_code == 401
    r = client.post("/auth/login", json={"username": "jdupont", "password": "panne"})
    assert r.status_code == 503 and "comptes locaux restent utilisables" in r.json()["detail"]
    assert client.post("/auth/login", json={"username": "admin", "password": ADMIN_PW}).status_code == 200   # local
    n = len(calls)
    assert client.post("/auth/login", json={"username": "jdupont", "password": PASSWORD_MARKER}).status_code in (401, 429)
    assert all(c[1] != "" for c in calls[n:])
    tok = client.post("/auth/login", json={"username": "admin", "password": ADMIN_PW}).json()["access_token"]
    h = {"Authorization": f"Bearer {tok}"}
    uid = accounts(Session)["jdupont"].id
    r = client.patch(f"/users/{uid}", headers=h, json={"password": "nouveau mot de passe 12"})
    assert r.status_code == 400 and "annuaire" in r.json()["detail"]
    users = client.get("/users", headers=h).json()
    assert {u["username"]: u["auth_source"] for u in users}["jdupont"] == "ldap"
    with Session() as s:                                                     # synchronisation désactivée : refusé
        row = s.get(AppSetting, SETTINGS_KEY)
        row.value = {**row.value, "enabled": False}
        s.commit()
    assert client.post("/auth/login", json={"username": "jdupont", "password": "bon-mot-de-passe"}).status_code in (401, 429)


def test_directory_password_change_refused(ctx, monkeypatch):
    client, _, Session, _ = ctx
    _store(Session)
    sync(Session, [du("jdupont")])
    import mam.ldapsync.directory as d
    monkeypatch.setattr(d, "check_password", lambda cfg, dn, pw: True)
    tok = client.post("/auth/login", json={"username": "jdupont", "password": "x"}).json()["access_token"]
    r = client.post("/auth/password", headers={"Authorization": f"Bearer {tok}"},
                    json={"current_password": "x", "new_password": "nouveau mot de passe 12"})
    assert r.status_code == 400 and "annuaire" in r.json()["detail"]
    assert DirectoryError("bind", "x").step == "bind"


def test_directory_type_saved_and_validated(ctx, admin):
    client, _, _, _ = ctx
    r = client.put("/admin/ldap", headers=admin, json=_body(enabled=False, directory_type="openldap"))
    assert r.status_code == 200 and r.json()["config"]["directory_type"] == "openldap"
    assert client.get("/admin/ldap", headers=admin).json()["config"]["directory_type"] == "openldap"
    assert client.put("/admin/ldap", headers=admin, json=_body(enabled=False, directory_type="novell")).status_code == 422
    with pytest.raises(ConfigError) as e:
        validate({**BASE_CFG, "directory_type": "x"})
    assert e.value.field == "directory_type"
    assert validate(BASE_CFG)["directory_type"] == ""          # configurations antérieures : type à choisir
