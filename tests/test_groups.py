"""Groupes d'utilisateurs : gestion, appartenance, droits hérités, conflits et contrôle d'accès.

Règles testées (mam.permissions) :
1. sources = accès directs + chaque groupe ; 2. par source, l'accès le plus proche du dossier s'applique ;
3. cumul : le rôle le plus permissif parmi les sources, jamais davantage ; 4. un Interdit direct prime sur les
groupes ; un Interdit de groupe n'annule que ce groupe ; 5. un groupe ne rend jamais administrateur global ;
les tokens restent limités à leurs permissions."""
import uuid

import pytest
from sqlalchemy import select

from mam.auth import hash_password
from mam.models import (Asset, AssetStatus, AuditEvent, FolderGrant, FolderRole, Group, GroupFolderGrant, GroupMember,
                        User)
from mam.permissions import ROLE_RIGHTS, combined_role, create_folder

PASSWORD = "mot-de-passe-solide-123"


@pytest.fixture
def world(ctx):
    """Arborescence : Actualités / Confidentiel, Sport. Utilisateurs : admin, alice, bob, chef (gère Sport)."""
    client, _, Session, _ = ctx
    with Session() as s:
        users = {n: User(email=f"{n}@example.org", password_hash=hash_password(PASSWORD), is_active=True, is_admin=n == "admin")
                 for n in ("admin", "alice", "bob", "chef")}
        s.add_all(users.values())
        s.flush()
        actu = create_folder(s, "Actualités", None)
        s.flush()
        conf = create_folder(s, "Confidentiel", actu)
        sport = create_folder(s, "Sport", None)
        s.flush()
        s.add(FolderGrant(folder_id=sport.id, user_id=users["chef"].id, role=FolderRole.MANAGER))
        assets = {}
        for name, folder in (("actu", actu), ("conf", conf), ("sport", sport)):
            a = Asset(title=f"média {name}", filename=f"{name}.mp4", mime_type="video/mp4", size_bytes=1, storage_key=f"o/{name}",
                      folder_id=folder.id, status=AssetStatus.INDEXED)
            s.add(a)
            s.flush()
            assets[name] = a.id
        s.commit()
        ids = {n: u.id for n, u in users.items()}
        folders = {"actu": actu.id, "conf": conf.id, "sport": sport.id}

    def login(n):
        r = client.post("/auth/login", json={"email": f"{n}@example.org", "password": PASSWORD})
        return {"Authorization": f"Bearer {r.json()['access_token']}"}
    return client, Session, login, ids, folders, assets


def new_group(client, h, name, description=None):
    r = client.post("/groups", headers=h, json={"name": name, "description": description})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def level_of(client, h, folder_id):
    """Niveau vu par l'utilisateur : 404 (interdit), sinon ses droits sur le dossier."""
    r = client.get(f"/folders/{folder_id}", headers=h)
    return None if r.status_code == 404 else set(r.json()["rights"])


# --- Gestion des groupes ---------------------------------------------------------------------------------

def test_admin_creates_updates_and_deletes_groups(world):
    client, Session, login, ids, folders, _ = world
    h = login("admin")
    gid = new_group(client, h, "  Rédaction   JT ", "Journalistes du JT")
    assert client.get(f"/groups/{gid}", headers=h).json()["name"] == "Rédaction JT"
    assert client.post("/groups", headers=h, json={"name": "rédaction jt"}).status_code in (201, 409)   # casse : SGBD
    assert client.post("/groups", headers=h, json={"name": "Rédaction JT"}).status_code == 409
    assert client.post("/groups", headers=h, json={"name": "   "}).status_code == 422
    r = client.patch(f"/groups/{gid}", headers=h, json={"name": "Rédaction", "description": ""})
    assert r.status_code == 200 and r.json()["name"] == "Rédaction" and r.json()["description"] is None
    other = new_group(client, h, "Sport")
    assert client.patch(f"/groups/{other}", headers=h, json={"name": "Rédaction"}).status_code == 409
    listing = client.get("/groups", headers=h).json()
    assert [g["name"] for g in listing][:2] == ["Rédaction", "Sport"] or "Rédaction" in [g["name"] for g in listing]
    # suppression : appartenances et accès supprimés, droits perdus aussitôt
    client.put(f"/groups/{gid}/members/{ids['alice']}", headers=h)
    client.put(f"/folders/{folders['actu']}/group-grants/{gid}", headers=h, json={"level": "read_only"})
    ha = login("alice")
    assert level_of(client, ha, folders["actu"]) == {"read"}
    assert client.delete(f"/groups/{gid}", headers=h).status_code == 204
    assert level_of(client, ha, folders["actu"]) is None
    with Session() as s:
        assert s.scalar(select(GroupMember).where(GroupMember.group_id == uuid.UUID(gid))) is None
        assert s.scalar(select(GroupFolderGrant).where(GroupFolderGrant.group_id == uuid.UUID(gid))) is None
        actions = [a for a, in s.execute(select(AuditEvent.action).where(AuditEvent.target_type == "group"))]
    assert {"group_created", "group_updated", "group_member_added", "group_deleted"} <= set(actions)
    assert client.get(f"/groups/{gid}", headers=h).status_code == 404


def test_members_added_and_removed(world):
    client, Session, login, ids, folders, _ = world
    h = login("admin")
    g1, g2 = new_group(client, h, "Rédaction"), new_group(client, h, "Montage")
    for g in (g1, g2):                                    # un utilisateur dans plusieurs groupes
        r = client.put(f"/groups/{g}/members/{ids['alice']}", headers=h)
        assert r.status_code == 200 and [m["email"] for m in r.json()["member_list"]] == ["alice@example.org"]
    assert client.put(f"/groups/{g1}/members/{ids['alice']}", headers=h).json()["members"] == 1   # sans doublon
    assert client.put(f"/groups/{g1}/members/00000000-0000-0000-0000-000000000000", headers=h).status_code == 404
    users = {u["email"]: u for u in client.get("/users", headers=h).json()}
    assert sorted(g["name"] for g in users["alice@example.org"]["groups"]) == ["Montage", "Rédaction"]
    assert [g["name"] for g in client.get("/auth/me", headers=login("alice")).json()["groups"]] == ["Montage", "Rédaction"]
    r = client.delete(f"/groups/{g1}/members/{ids['alice']}", headers=h)
    assert r.status_code == 200 and r.json()["members"] == 0
    assert client.delete(f"/groups/{g1}/members/{ids['alice']}", headers=h).status_code == 404


# --- Héritage ---------------------------------------------------------------------------------------------

def test_members_inherit_group_access_including_subfolders_and_search(world):
    client, Session, login, ids, folders, assets = world
    h = login("admin")
    g = new_group(client, h, "Rédaction")
    client.put(f"/groups/{g}/members/{ids['alice']}", headers=h)
    client.put(f"/folders/{folders['actu']}/group-grants/{g}", headers=h, json={"level": "modify"})
    ha, hb = login("alice"), login("bob")
    assert level_of(client, ha, folders["conf"]) == {"read", "upload", "edit"}          # sous-dossier : hérité
    assert level_of(client, hb, folders["conf"]) is None                                # non-membre : rien
    titles = sorted(i["title"] for i in client.get("/assets", headers=ha).json()["items"])
    assert titles == ["média actu", "média conf"]
    assert client.get(f"/assets/{assets['sport']}", headers=ha).status_code == 404
    # retrait du groupe : perte immédiate
    client.delete(f"/groups/{g}/members/{ids['alice']}", headers=h)
    assert level_of(client, ha, folders["actu"]) is None


def test_union_of_direct_and_group_rights_takes_most_permissive_never_more(world):
    client, Session, login, ids, folders, _ = world
    h = login("admin")
    lecture, modif = new_group(client, h, "Lecteurs"), new_group(client, h, "Monteurs")
    for g in (lecture, modif):
        client.put(f"/groups/{g}/members/{ids['alice']}", headers=h)
    client.put(f"/folders/{folders['actu']}/group-grants/{lecture}", headers=h, json={"level": "read_only"})
    client.put(f"/folders/{folders['actu']}/group-grants/{modif}", headers=h, json={"role": "contributor"})
    client.put(f"/folders/{folders['actu']}/grants/{ids['alice']}", headers=h, json={"level": "read_only"})
    ha = login("alice")
    assert level_of(client, ha, folders["actu"]) == {"read", "upload"}                  # contributor : le plus permissif
    assert "delete" not in level_of(client, ha, folders["actu"]) and "edit" not in level_of(client, ha, folders["actu"])
    client.put(f"/folders/{folders['actu']}/grants/{ids['alice']}", headers=h, json={"level": "modify"})
    assert level_of(client, ha, folders["actu"]) == {"read", "upload", "edit"}          # direct plus permissif


def test_group_forbidden_only_cancels_that_group(world):
    """Rédaction : Modification sur Actualités, Interdit sur Confidentiel ; Direction : Lecture seule sur Actualités.
    Membre des deux : Confidentiel reste en lecture (Direction), l'exception de Rédaction ne s'applique qu'à elle."""
    client, Session, login, ids, folders, _ = world
    h = login("admin")
    redac, direction = new_group(client, h, "Rédaction"), new_group(client, h, "Direction")
    client.put(f"/folders/{folders['actu']}/group-grants/{redac}", headers=h, json={"level": "modify"})
    client.put(f"/folders/{folders['conf']}/group-grants/{redac}", headers=h, json={"level": "forbidden"})
    client.put(f"/folders/{folders['actu']}/group-grants/{direction}", headers=h, json={"level": "read_only"})
    client.put(f"/groups/{redac}/members/{ids['alice']}", headers=h)
    client.put(f"/groups/{redac}/members/{ids['bob']}", headers=h)
    client.put(f"/groups/{direction}/members/{ids['bob']}", headers=h)
    ha, hb = login("alice"), login("bob")
    assert level_of(client, ha, folders["conf"]) is None                                # Rédaction seule : exception
    assert level_of(client, ha, folders["actu"]) == {"read", "upload", "edit"}
    assert level_of(client, hb, folders["conf"]) == {"read"}                            # Direction s'applique encore
    assert level_of(client, hb, folders["actu"]) == {"read", "upload", "edit"}


def test_direct_forbidden_wins_over_groups(world):
    client, Session, login, ids, folders, assets = world
    h = login("admin")
    g = new_group(client, h, "Rédaction")
    client.put(f"/groups/{g}/members/{ids['alice']}", headers=h)
    client.put(f"/folders/{folders['actu']}/group-grants/{g}", headers=h, json={"role": "manager"})
    client.put(f"/folders/{folders['conf']}/grants/{ids['alice']}", headers=h, json={"level": "forbidden"})
    ha = login("alice")
    assert level_of(client, ha, folders["conf"]) is None
    assert client.get(f"/assets/{assets['conf']}", headers=ha).status_code == 404
    assert [i["title"] for i in client.get("/assets", headers=ha).json()["items"]] == ["média actu"]
    access = {f["folder_name"]: f for f in client.get(f"/users/{ids['alice']}/access", headers=h).json()["folders"]}
    assert access["Confidentiel"]["rule"] == "direct_forbidden" and access["Confidentiel"]["level"] == "forbidden"


def test_combined_role_rules_directly():
    a, b, c = "a", "b", "c"
    chain = [a, b, c]
    assert combined_role(chain, {}, {}) is None
    assert combined_role(chain, {a: FolderRole.READER}, {"g": {b: FolderRole.EDITOR}}) is FolderRole.EDITOR
    assert combined_role(chain, {b: FolderRole.NONE}, {"g": {c: FolderRole.MANAGER}}) is FolderRole.NONE     # direct Interdit
    assert combined_role(chain, {}, {"g1": {a: FolderRole.EDITOR, b: FolderRole.NONE}, "g2": {a: FolderRole.READER}}) is FolderRole.READER
    assert combined_role(chain, {}, {"g1": {a: FolderRole.NONE}}) is FolderRole.NONE
    for roles in ([FolderRole.READER, FolderRole.CONTRIBUTOR], [FolderRole.EDITOR, FolderRole.READER]):
        got = combined_role(chain, {}, {f"g{i}": {a: r} for i, r in enumerate(roles)})
        assert ROLE_RIGHTS[got] == frozenset().union(*(ROLE_RIGHTS[r] for r in roles))   # jamais plus que l'union


def test_group_never_makes_global_admin_and_tokens_stay_limited(world):
    client, Session, login, ids, folders, _ = world
    h = login("admin")
    g = new_group(client, h, "Responsables")
    client.put(f"/groups/{g}/members/{ids['alice']}", headers=h)
    client.put(f"/folders/{folders['actu']}/group-grants/{g}", headers=h, json={"role": "manager"})
    ha = login("alice")
    assert "admin" in level_of(client, ha, folders["actu"])                             # gestion du dossier
    assert client.get("/users", headers=ha).status_code == 403                           # pas admin global
    assert client.post("/groups", headers=ha, json={"name": "x"}).status_code == 403
    tok = client.post("/tokens", headers=ha, json={"name": "lecture", "scopes": ["read"], "expires_in_days": 1}).json()["token"]
    ht = {"Authorization": f"Bearer {tok}"}
    assert level_of(client, ht, folders["actu"]) == {"read"}                             # token : permission read seule
    r = client.post("/assets", headers=ht, data={"title": "x", "folder_id": str(folders["actu"])},
                    files={"file": ("x.mp4", b"x", "video/mp4")})
    assert r.status_code == 403


# --- Contrôle d'accès -------------------------------------------------------------------------------------

def test_group_management_reserved_to_admins(world):
    client, Session, login, ids, folders, _ = world
    h, hb = login("admin"), login("bob")
    g = new_group(client, h, "Rédaction")
    for method, path, body in (("post", "/groups", {"name": "x"}), ("patch", f"/groups/{g}", {"name": "y"}),
                               ("delete", f"/groups/{g}", None), ("put", f"/groups/{g}/members/{ids['bob']}", None),
                               ("get", f"/groups/{g}", None), ("get", "/groups", None),
                               ("get", f"/users/{ids['alice']}/access", None)):
        r = client.request(method.upper(), path, headers=hb, json=body)
        assert r.status_code == 403, (method, path, r.status_code)
    with Session() as s:
        assert s.get(Group, uuid.UUID(g)).name == "Rédaction" and s.scalar(select(GroupMember)) is None
        assert s.scalar(select(AuditEvent).where(AuditEvent.action == "access_denied", AuditEvent.actor_user_id == ids["bob"]))
    # token d'API d'un administrateur : refusé (session exigée)
    tok = client.post("/tokens", headers=h, json={"name": "t", "scopes": ["read"], "expires_in_days": 1}).json()["token"]
    assert client.get("/groups", headers={"Authorization": f"Bearer {tok}"}).status_code == 403
    assert client.get("/groups").status_code == 401


def test_folder_manager_sets_group_access_on_own_folder_only(world):
    client, Session, login, ids, folders, _ = world
    h, hc = login("admin"), login("chef")
    g = new_group(client, h, "Sport")
    client.put(f"/groups/{g}/members/{ids['bob']}", headers=h)
    assert [x["name"] for x in client.get("/groups", headers=hc).json()] == ["Sport"]          # responsable : liste
    assert client.get(f"/groups/{g}", headers=hc).status_code == 403                            # mais pas le détail
    r = client.put(f"/folders/{folders['sport']}/group-grants/{g}", headers=hc, json={"level": "read_only"})
    assert r.status_code == 200 and r.json()["members"] == 1 and r.json()["level"] == "read_only"
    assert level_of(client, login("bob"), folders["sport"]) == {"read"}
    assert client.put(f"/folders/{folders['actu']}/group-grants/{g}", headers=hc, json={"level": "modify"}).status_code == 404
    assert [x["group_name"] for x in client.get(f"/folders/{folders['sport']}/group-grants", headers=hc).json()] == ["Sport"]
    assert client.delete(f"/folders/{folders['sport']}/group-grants/{g}", headers=hc).status_code == 204
    assert level_of(client, login("bob"), folders["sport"]) is None
    assert client.delete(f"/folders/{folders['sport']}/group-grants/{g}", headers=hc).status_code == 404
    assert client.get("/groups", headers=login("bob")).status_code == 403                        # simple utilisateur


def test_effective_access_explained_with_origin(world):
    client, Session, login, ids, folders, _ = world
    h = login("admin")
    g = new_group(client, h, "Rédaction")
    client.put(f"/groups/{g}/members/{ids['alice']}", headers=h)
    client.put(f"/folders/{folders['actu']}/group-grants/{g}", headers=h, json={"level": "read_only"})
    client.put(f"/folders/{folders['conf']}/grants/{ids['alice']}", headers=h, json={"level": "modify"})
    data = client.get("/auth/me/access", headers=login("alice")).json()
    assert data["groups"] == [{"id": g, "name": "Rédaction"}]
    by = {f["folder_name"]: f for f in data["folders"]}
    assert set(by) == {"Actualités", "Confidentiel"}
    assert by["Actualités"]["rule"] == "single" and by["Actualités"]["sources"][0]["kind"] == "group"
    conf = by["Confidentiel"]
    assert conf["rule"] == "union" and conf["level"] == "modify" and conf["folder_path"] == ["Actualités", "Confidentiel"]
    kinds = {(s["kind"], s["inherited"], s["granted_on_name"]) for s in conf["sources"]}
    assert kinds == {("direct", False, "Confidentiel"), ("group", True, "Actualités")}
    admin = client.get(f"/users/{ids['admin']}/access", headers=h).json()
    assert admin["is_admin"] and {f["rule"] for f in admin["folders"]} == {"admin"}
