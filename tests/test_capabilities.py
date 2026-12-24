"""Droits sur les outils et les actions (mam.capabilities) : attribution directe et par groupe, contrôle côté API,
cumul avec les droits du dossier, tokens d'API, garde-fous contre l'élévation de privilège, audit."""
import uuid

import pytest
from sqlalchemy import select

from mam.auth import hash_password
from mam.capabilities import DEFAULT_CAPABILITIES, KEYS
from mam.models import Asset, AssetStatus, AuditEvent, FolderGrant, FolderRole, User, UserCapability
from mam.permissions import create_folder

PASSWORD = "mot-de-passe-solide-123"


@pytest.fixture
def world(ctx):
    """admin ; op et op2 : comptes ordinaires, responsables (tous les droits) du dossier Rushs."""
    client, storage, Session, _ = ctx
    with Session() as s:
        users = {n: User(email=f"{n}@example.org", password_hash=hash_password(PASSWORD), is_active=True,
                         is_admin=n == "admin") for n in ("admin", "op", "op2")}
        s.add_all(users.values())
        s.flush()
        rushs = create_folder(s, "Rushs", None)
        s.flush()
        for n in ("op", "op2"):
            s.add(FolderGrant(folder_id=rushs.id, user_id=users[n].id, role=FolderRole.MANAGER))
        asset = Asset(title="interview", filename="itw.mp4", mime_type="video/mp4", size_bytes=3, storage_key="o/itw",
                      folder_id=rushs.id, status=AssetStatus.FAILED)
        s.add(asset)
        s.commit()
        ids = {n: u.id for n, u in users.items()}
        asset_id, folder_id = asset.id, rushs.id
    storage.objects["o/itw"] = (b"abc", "video/mp4")

    def login(n):
        r = client.post("/auth/login", json={"email": f"{n}@example.org", "password": PASSWORD})
        return {"Authorization": f"Bearer {r.json()['access_token']}"}
    return client, Session, login, ids, asset_id, folder_id


def caps_of(Session, user_id):
    with Session() as s:
        return set(s.scalars(select(UserCapability.capability).where(UserCapability.user_id == uuid.UUID(str(user_id)))))


def set_caps(client, h, user_id, caps):
    return client.put(f"/users/{user_id}/capabilities", headers=h, json={"capabilities": sorted(caps)})


def denied(Session, reason):
    with Session() as s:
        return s.scalars(select(AuditEvent).where(AuditEvent.action == "access_denied")).all()[-1].details["reason"] == reason


# --- Attribution ----------------------------------------------------------------------------------------------

def test_new_accounts_get_default_capabilities_admins_none(world):
    client, Session, login, ids, *_ = world
    assert caps_of(Session, ids["op"]) == DEFAULT_CAPABILITIES
    assert caps_of(Session, ids["admin"]) == set()
    me = client.get("/auth/me", headers=login("op")).json()
    assert set(me["capabilities"]) == DEFAULT_CAPABILITIES
    assert set(client.get("/auth/me", headers=login("admin")).json()["capabilities"]) == KEYS
    r = client.post("/users", headers=login("admin"), json={"username": "neo", "password": PASSWORD})
    assert r.status_code == 201 and caps_of(Session, r.json()["id"]) == DEFAULT_CAPABILITIES


def test_catalog_lists_every_capability(world):
    client, _, login, *_ = world
    cat = client.get("/capabilities", headers=login("op")).json()
    assert {c["key"] for c in cat} == KEYS and all(c["kind"] in ("tool", "action") for c in cat)


def test_direct_and_group_capabilities_add_up_with_sources(world):
    client, Session, login, ids, *_ = world
    admin = login("admin")
    assert set_caps(client, admin, ids["op"], DEFAULT_CAPABILITIES | {"ingest.manage"}).status_code == 200
    gid = client.post("/groups", headers=admin, json={"name": "Stockage"}).json()["id"]
    assert client.put(f"/groups/{gid}/capabilities", headers=admin, json={"capabilities": ["storages.view"]}).status_code == 200
    client.put(f"/groups/{gid}/members/{ids['op']}", headers=admin)
    assert client.get(f"/groups/{gid}", headers=admin).json()["capabilities"] == ["storages.view"]
    me = set(client.get("/auth/me", headers=login("op")).json()["capabilities"])
    assert {"ingest.manage", "storages.view"} <= me
    access = {c["key"]: c["sources"] for c in client.get(f"/users/{ids['op']}/access", headers=admin).json()["capabilities"]}
    assert access["ingest.manage"] == [{"type": "direct", "id": None, "name": None}]
    assert access["storages.view"] == [{"type": "group", "id": gid, "name": "Stockage"}]
    with Session() as s:
        ev = s.scalars(select(AuditEvent).where(AuditEvent.action == "capabilities_changed")).all()
    assert ev[0].details["added"] == ["ingest.manage"] and ev[1].target_type == "group"


def test_unknown_capability_rejected_and_admin_target_400(world):
    client, _, login, ids, *_ = world
    admin = login("admin")
    assert set_caps(client, admin, ids["op"], ["n_importe.quoi"]).status_code == 422
    assert set_caps(client, admin, ids["admin"], ["ingest.view"]).status_code == 400


def test_demoted_admin_gets_default_capabilities(world):
    client, Session, login, ids, *_ = world
    admin = login("admin")
    client.patch(f"/users/{ids['op']}", headers=admin, json={"is_admin": True})
    assert client.patch(f"/users/{ids['op']}", headers=admin, json={"is_admin": False}).status_code == 200
    assert DEFAULT_CAPABILITIES <= caps_of(Session, ids["op"])


# --- Outils : refus sans le droit, accès avec ----------------------------------------------------------------

TOOLS = [
    ("ingest.manage", "post", "/ingest/sources", {}),
    ("mxl.view", "get", "/mxl", None),
    ("storages.manage", "post", "/storages", {}),
    ("settings.manage", "put", "/settings/pivot", {"profile": "?"}),
    ("settings.manage", "get", "/settings/pad-qc", None),
    ("settings.manage", "post", "/settings/pad-qc/gpu-check", None),
    ("directory.manage", "get", "/admin/ldap", None),
    ("audit.view", "get", "/audit", None),
    ("users.manage", "get", "/users", None),
    ("groups.manage", "post", "/groups", {"name": "Équipe"}),
    ("activity.view", "get", "/system/workers", None),
]


@pytest.mark.parametrize("cap, method, path, body", TOOLS, ids=[t[0] for t in TOOLS])
def test_tool_requires_capability_direct_or_group(world, cap, method, path, body):
    client, Session, login, ids, *_ = world
    admin = login("admin")
    set_caps(client, admin, ids["op"], DEFAULT_CAPABILITIES - {cap})
    call = lambda h: getattr(client, method)(path, headers=h, **({"json": body} if body is not None else {}))  # noqa: E731
    r = call(login("op"))
    assert r.status_code == 403, r.text
    assert denied(Session, "capability_missing")
    set_caps(client, admin, ids["op"], DEFAULT_CAPABILITIES | {cap})
    assert call(login("op")).status_code != 403
    set_caps(client, admin, ids["op"], DEFAULT_CAPABILITIES - {cap})        # par un groupe
    gid = client.post("/groups", headers=admin, json={"name": f"g-{cap}"}).json()["id"]
    client.put(f"/groups/{gid}/capabilities", headers=admin, json={"capabilities": [cap]})
    client.put(f"/groups/{gid}/members/{ids['op']}", headers=admin)
    assert call(login("op")).status_code != 403
    assert call(admin).status_code != 403                                     # administrateur : toujours


def test_ingest_view_required_and_manager_sees_retry(world):
    client, _, login, ids, *_ = world
    set_caps(client, login("admin"), ids["op"], DEFAULT_CAPABILITIES - {"ingest.view"})
    assert client.get("/ingest/sources", headers=login("op")).status_code == 403
    assert client.get("/ingest/recordings", headers=login("op")).status_code == 403


def test_ingest_manager_needs_upload_right_on_target_folder(world):
    client, Session, login, ids, _, folder_id = world
    set_caps(client, login("admin"), ids["op"], DEFAULT_CAPABILITIES | {"ingest.manage"})
    with Session() as s:
        other = create_folder(s, "Privé", None)
        s.commit()
        other_id = other.id
    body = {"name": "cam", "protocol": "srt", "folder_id": str(other_id), "config": {}}
    r = client.post("/ingest/sources", headers=login("op"), json=body)
    assert r.status_code == 403 and r.json()["detail"][0]["loc"] == ["body", "folder_id"]


def test_storage_view_lists_all_and_scan_flag(world):
    client, Session, login, ids, *_ = world
    h = login("op")
    assert client.get("/storages", headers=h).status_code == 200            # listes de choix : toujours
    set_caps(client, login("admin"), ids["op"], DEFAULT_CAPABILITIES | {"storages.view", "storages.scan"})
    assert client.get("/storages", headers=login("op")).status_code == 200


# --- Actions sur les médias : droit d'action ET droit du dossier ---------------------------------------------

ACTIONS = [
    ("assets.download", "get", "/assets/{a}/original"),
    ("jobs.retry", "post", "/assets/{a}/retry"),
    ("assets.delete", "delete", "/assets/{a}"),
]


@pytest.mark.parametrize("cap, method, path", ACTIONS, ids=[a[0] for a in ACTIONS])
def test_action_requires_capability_and_folder_right(world, cap, method, path):
    client, Session, login, ids, asset_id, _ = world
    url = path.format(a=asset_id)
    set_caps(client, login("admin"), ids["op"], DEFAULT_CAPABILITIES - {cap})
    r = getattr(client, method)(url, headers=login("op"))
    assert r.status_code == 403 and denied(Session, "capability_missing")
    assert getattr(client, method)(url, headers=login("op2")).status_code not in (401, 403)  # droit + dossier : OK


def test_capability_alone_does_not_open_a_forbidden_folder(world):
    client, Session, login, ids, asset_id, folder_id = world
    with Session() as s:
        s.query(FolderGrant).filter_by(user_id=ids["op"]).delete()
        s.commit()
    assert client.get(f"/assets/{asset_id}/original", headers=login("op")).status_code == 404


def test_job_flags_follow_capabilities(world):
    client, _, login, ids, *_ = world
    set_caps(client, login("admin"), ids["op"], DEFAULT_CAPABILITIES - {"jobs.retry", "jobs.remove"})
    for job in client.get("/jobs", headers=login("op")).json()["items"]:
        assert not job["can_retry"] and not job["can_delete"]


def test_send_targets_empty_without_send_capability(world):
    client, _, login, ids, asset_id, _ = world
    set_caps(client, login("admin"), ids["op"], DEFAULT_CAPABILITIES - {"assets.send"})
    r = client.post(f"/assets/{asset_id}/sends", headers=login("op"), json={"storage_id": str(asset_id)})
    assert r.status_code == 403


# --- Tokens d'API ---------------------------------------------------------------------------------------------

def test_token_actions_limited_by_scope_and_tools_need_session(world):
    client, _, login, ids, asset_id, _ = world
    h = login("op")
    set_caps(client, login("admin"), ids["op"], DEFAULT_CAPABILITIES | {"storages.manage"})
    tok = client.post("/tokens", headers=h, json={"name": "s", "scopes": ["read"], "expires_in_days": 7}).json()["token"]
    t = {"Authorization": f"Bearer {tok}"}
    assert client.get(f"/assets/{asset_id}/original", headers=t).status_code == 200    # action + read
    assert client.post(f"/assets/{asset_id}/retry", headers=t).status_code == 403      # scope edit absent
    assert client.post("/storages", headers=t, json={}).status_code == 403             # outil : session requise


def test_users_scope_token_needs_users_manage(world):
    client, _, login, ids, *_ = world
    body = {"name": "s", "scopes": ["users"], "expires_in_days": 7}
    assert client.post("/tokens", headers=login("op"), json=body).status_code == 403
    set_caps(client, login("admin"), ids["op"], DEFAULT_CAPABILITIES | {"users.manage"})
    tok = client.post("/tokens", headers=login("op"), json=body).json()["token"]
    assert client.get("/users", headers={"Authorization": f"Bearer {tok}"}).status_code == 200


# --- Élévation de privilège -----------------------------------------------------------------------------------

@pytest.fixture
def manager(world):
    """op : gère les comptes et les groupes, sans être administrateur."""
    client, _, login, ids, *_ = world
    set_caps(client, login("admin"), ids["op"], DEFAULT_CAPABILITIES | {"users.manage", "groups.manage"})
    return login("op")


def test_cannot_grant_a_capability_not_held(world, manager):
    client, Session, _, ids, *_ = world
    assert set_caps(client, manager, ids["op2"], DEFAULT_CAPABILITIES | {"storages.manage"}).status_code == 403
    assert denied(Session, "capability_not_held")
    assert set_caps(client, manager, ids["op2"], DEFAULT_CAPABILITIES | {"users.manage"}).status_code == 200


def test_cannot_edit_own_capabilities_admins_or_stronger_accounts(world, manager):
    client, Session, login, ids, *_ = world
    assert set_caps(client, manager, ids["op"], DEFAULT_CAPABILITIES).status_code == 403
    assert client.patch(f"/users/{ids['admin']}", headers=manager, json={"password": "nouveau-mot-de-passe-42"}).status_code == 403
    assert client.delete(f"/users/{ids['admin']}", headers=manager).status_code == 403
    set_caps(client, login("admin"), ids["op2"], DEFAULT_CAPABILITIES | {"storages.manage"})
    assert client.patch(f"/users/{ids['op2']}", headers=manager, json={"is_active": False}).status_code == 403
    assert denied(Session, "target_more_privileged")


def test_only_admins_grant_admin_role(world, manager):
    client, _, _, ids, *_ = world
    assert client.patch(f"/users/{ids['op2']}", headers=manager, json={"is_admin": True}).status_code == 403
    assert client.post("/users", headers=manager, json={"username": "nouvel.admin", "password": PASSWORD, "is_admin": True}).status_code == 403
    assert client.post("/users", headers=manager, json={"username": "nouvel.operateur", "password": PASSWORD}).status_code == 201


def test_group_joins_guarded(world, manager):
    client, _, login, ids, *_ = world
    admin = login("admin")
    strong = client.post("/groups", headers=admin, json={"name": "Admins stockage"}).json()["id"]
    client.put(f"/groups/{strong}/capabilities", headers=admin, json={"capabilities": ["storages.manage"]})
    weak = client.post("/groups", headers=manager, json={"name": "Lecteurs"}).json()["id"]
    assert client.put(f"/groups/{strong}/members/{ids['op2']}", headers=manager).status_code == 403
    assert client.put(f"/groups/{weak}/members/{ids['op']}", headers=manager).status_code == 403   # soi-même
    assert client.put(f"/groups/{weak}/members/{ids['op2']}", headers=manager).status_code == 200
    assert client.put(f"/groups/{strong}/capabilities", headers=manager,
                      json={"capabilities": []}).status_code == 403                                 # retirer : idem


def test_folder_access_counts_as_privilege(world, manager):
    """Un gestionnaire de comptes n'obtient pas l'accès à un dossier qu'il ne voit pas : ni par un groupe, ni par un
    compte qu'il crée dedans, ni en fixant le mot de passe de quelqu'un qui le voit."""
    from mam.models import FolderRole, GroupFolderGrant
    client, Session, login, ids, _, folder_id = world
    admin = login("admin")
    secret_group = client.post("/groups", headers=admin, json={"name": "Direction"}).json()["id"]
    open_group = client.post("/groups", headers=admin, json={"name": "Montage"}).json()["id"]
    with Session() as s:
        secret = create_folder(s, "Confidentiel", None)
        s.flush()
        s.add_all([GroupFolderGrant(folder_id=secret.id, group_id=uuid.UUID(secret_group), role=FolderRole.READER),
                   GroupFolderGrant(folder_id=folder_id, group_id=uuid.UUID(open_group), role=FolderRole.READER)])
        s.commit()
        secret_id = secret.id
    new = lambda name, gid: client.post("/users", headers=manager, json={  # noqa: E731
        "username": name, "password": PASSWORD, "group_ids": [gid]}).status_code
    assert new("complice", secret_group) == 403 and denied(Session, "group_more_folders")
    assert new("monteur", open_group) == 201
    assert client.put(f"/groups/{secret_group}/members/{ids['op2']}", headers=manager).status_code == 403
    pw = {"password": "nouveau-mot-de-passe-42"}
    assert client.patch(f"/users/{ids['op2']}", headers=manager, json=pw).status_code == 200
    with Session() as s:
        s.add(FolderGrant(folder_id=secret_id, user_id=ids["op2"], role=FolderRole.READER))
        s.commit()
    assert client.patch(f"/users/{ids['op2']}", headers=manager, json=pw).status_code == 403
    assert denied(Session, "target_more_folders")
    assert client.patch(f"/users/{ids['op2']}", headers=manager, json={"is_active": False}).status_code == 200   # sans risque
    assert client.patch(f"/users/{ids['op2']}", headers=admin, json=pw).status_code == 200


# --- Send to : stockages de playout choisis par compte ou par groupe -------------------------------------------

@pytest.fixture
def playout(world):
    """NAS DIFF : stockage de playout rattaché au dossier DIFF, où op n'a aucun droit (cas réel du serveur)."""
    from mam.models import Storage
    client, Session, login, ids, asset_id, _ = world
    with Session() as s:
        diff = create_folder(s, "DIFF", None)
        s.flush()
        st = Storage(name="NAS DIFF", protocol="smb", host="nas", share="diff", folder_id=diff.id, tags=["ply"],
                     enabled=True, read_only=False)
        s.add(st)
        s.commit()
        return st.id


def targets(client, h, asset_id):
    return [t["name"] for t in client.get(f"/assets/{asset_id}/send-options", headers=h).json()["targets"]]


def test_send_to_storage_chosen_for_user_without_folder_right(world, playout):
    client, Session, login, ids, asset_id, _ = world
    admin = login("admin")
    assert targets(client, login("op"), asset_id) == []                 # ni dépôt sur DIFF, ni choix : rien
    assert client.get("/capabilities/send-storages", headers=admin).json()[0]["name"] == "NAS DIFF"
    r = client.put(f"/users/{ids['op']}/capabilities", headers=admin,
                   json={"capabilities": sorted(DEFAULT_CAPABILITIES), "send_storages": [str(playout)]})
    assert r.status_code == 200 and r.json()["send_storages_effective"][0]["sources"] == [{"type": "direct", "id": None, "name": None}]
    assert targets(client, login("op"), asset_id) == ["NAS DIFF"]
    assert client.get("/folders", headers=login("op")).json() and all(  # DIFF reste invisible
        f["name"] != "DIFF" for f in client.get("/folders", headers=login("op")).json())
    set_caps(client, admin, ids["op"], DEFAULT_CAPABILITIES - {"assets.send"})   # choix gardé, droit retiré
    assert targets(client, login("op"), asset_id) == []


def test_send_to_storage_chosen_for_group(world, playout):
    client, _, login, ids, asset_id, _ = world
    admin = login("admin")
    gid = client.post("/groups", headers=admin, json={"name": "Exploit"}).json()["id"]
    r = client.put(f"/groups/{gid}/capabilities", headers=admin, json={"capabilities": [], "send_storages": [str(playout)]})
    assert r.status_code == 200 and client.get(f"/groups/{gid}", headers=admin).json()["send_storages"] == [str(playout)]
    client.put(f"/groups/{gid}/members/{ids['op']}", headers=admin)
    assert targets(client, login("op"), asset_id) == ["NAS DIFF"]
    # capabilities seules (send_storages absent) : choix des stockages inchangé
    client.put(f"/groups/{gid}/capabilities", headers=admin, json={"capabilities": ["audit.view"]})
    assert client.get(f"/groups/{gid}", headers=admin).json()["send_storages"] == [str(playout)]


def test_send_storages_validated_and_not_escalated(world, playout, manager):
    client, Session, login, ids, *_ = world
    bad = client.put(f"/users/{ids['op2']}/capabilities", headers=login("admin"),
                     json={"capabilities": [], "send_storages": [str(uuid.uuid4())]})
    assert bad.status_code == 422
    r = client.put(f"/users/{ids['op2']}/capabilities", headers=manager,
                   json={"capabilities": sorted(DEFAULT_CAPABILITIES), "send_storages": [str(playout)]})
    assert r.status_code == 403 and denied(Session, "storage_not_held")


# --- Classer dans un dossier en lecture seule ----------------------------------------------------------------

def test_classify_into_read_only_folder(world):
    client, Session, login, ids, asset_id, _ = world
    with Session() as s:
        arch = create_folder(s, "ARCH", None)
        s.flush()
        s.add(FolderGrant(folder_id=arch.id, user_id=ids["op"], role=FolderRole.READER))
        s.commit()
        arch_id = str(arch.id)
    move = lambda: client.post(f"/assets/{asset_id}/move", headers=login("op"), json={"folder_id": arch_id})  # noqa: E731
    assert move().status_code == 403                                   # Lecture seule, sans le droit : refusé
    set_caps(client, login("admin"), ids["op"], DEFAULT_CAPABILITIES | {"assets.classify"})
    r = move()
    assert r.status_code == 200 and r.json()["folder_id"] == arch_id
    # ressortir de ARCH : il faut Modification sur l'origine, le droit « Classer » ne suffit pas
    with Session() as s:
        back = str(s.scalars(select(FolderGrant.folder_id).where(FolderGrant.user_id == ids["op"],
                                                                FolderGrant.role == FolderRole.MANAGER)).first())
    assert client.post(f"/assets/{asset_id}/move", headers=login("op"), json={"folder_id": back}).status_code == 403


def test_classify_does_not_open_forbidden_folder(world):
    client, Session, login, ids, asset_id, _ = world
    with Session() as s:
        hidden = create_folder(s, "Secret", None)
        s.commit()
        hidden_id = str(hidden.id)
    set_caps(client, login("admin"), ids["op"], DEFAULT_CAPABILITIES | {"assets.classify"})
    assert client.post(f"/assets/{asset_id}/move", headers=login("op"), json={"folder_id": hidden_id}).status_code == 404
