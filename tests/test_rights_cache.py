"""Cache des droits par dossier (mam.rights_cache) : un droit retiré disparaît à la requête suivante, quel que soit
le chemin d'écriture ; une requête servie par le cache ne relit pas les droits ; token et Valkey en panne sûrs."""
import pytest
import redis
from sqlalchemy import delete, event, select
from sqlalchemy.engine import Engine

from mam import rights_cache
from mam.auth import Principal, hash_password
from mam.models import (Folder, FolderGrant, FolderRole, Group, GroupFolderGrant, GroupMember, RightsVersion, User)
from mam.permissions import create_folder, default_folder, folder_rights_map, readable_folder_ids

PASSWORD = "mot de passe solide"


@pytest.fixture
def world(ctx):
    client, _, Session, queue = ctx
    with Session() as s:
        media = default_folder(s)
        news = create_folder(s, "Info", None)
        s.flush()
        sub = create_folder(s, "Info/Archives", news)
        u = User(email="op@example.org", password_hash=hash_password(PASSWORD), is_active=True)
        admin = User(email="admin@example.org", password_hash=hash_password(PASSWORD), is_active=True, is_admin=True)
        s.add_all([u, admin])
        s.flush()
        s.add(FolderGrant(folder_id=media.id, user_id=u.id, role=FolderRole.READER))
        s.add(FolderGrant(folder_id=news.id, user_id=u.id, role=FolderRole.EDITOR))
        s.commit()
        ids = {"media": media.id, "news": news.id, "sub": sub.id, "user": u.id}
    return client, Session, queue, ids


def version(Session):
    with Session() as s:
        return s.scalar(select(RightsVersion.version))


def rights(Session, user_id):
    with Session() as s:
        return readable_folder_ids(s, Principal(s.get(User, user_id)))


def login(client, email):
    r = client.post("/auth/login", json={"email": email, "password": PASSWORD})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_cached_call_does_not_read_grants(world):
    _, Session, _, ids = world
    first = rights(Session, ids["user"])
    statements = []

    def count(_c, _cur, statement, *_a):
        statements.append(statement)

    event.listen(Engine, "before_cursor_execute", count)
    try:
        assert rights(Session, ids["user"]) == first == {ids["media"], ids["news"], ids["sub"]}
    finally:
        event.remove(Engine, "before_cursor_execute", count)
    reads = [s for s in statements if "folder_grants" in s or "FROM folders" in s]
    assert reads == [], "une requête servie par le cache ne relit ni les dossiers ni les droits"


def test_revoked_grant_by_api_is_gone_on_next_request(world):
    client, Session, _, ids = world
    h = login(client, "op@example.org")
    assert {f["id"] for f in client.get("/folders", headers=h).json()} >= {str(ids["news"]), str(ids["sub"])}
    v = version(Session)
    admin = login(client, "admin@example.org")
    assert version(Session) == v, "une connexion (date de dernier login) ne vide pas le cache des droits"
    assert client.delete(f"/folders/{ids['news']}/grants/{ids['user']}", headers=admin).status_code == 204
    assert version(Session) == v + 1
    seen = {f["id"] for f in client.get("/folders", headers=h).json()}
    assert str(ids["news"]) not in seen and str(ids["sub"]) not in seen


def test_bulk_delete_and_group_paths_invalidate(world):
    _, Session, _, ids = world
    assert ids["news"] in rights(Session, ids["user"])
    with Session() as s:                                 # suppression en masse, sans objet ORM chargé
        s.execute(delete(FolderGrant).where(FolderGrant.user_id == ids["user"], FolderGrant.folder_id == ids["news"]))
        s.commit()
    assert ids["news"] not in rights(Session, ids["user"])
    with Session() as s:                                 # droit par un groupe : ajout puis retrait du membre
        g = Group(name="Rédaction")
        s.add(g)
        s.flush()
        s.add(GroupFolderGrant(group_id=g.id, folder_id=ids["news"], role=FolderRole.READER))
        s.add(GroupMember(group_id=g.id, user_id=ids["user"]))
        s.commit()
        gid = g.id
    assert ids["news"] in rights(Session, ids["user"])
    with Session() as s:
        s.execute(delete(GroupMember).where(GroupMember.group_id == gid))
        s.commit()
    assert ids["news"] not in rights(Session, ids["user"])


def test_folder_move_and_rollback(world):
    _, Session, _, ids = world
    assert ids["sub"] in rights(Session, ids["user"])     # hérité de « Info »
    with Session() as s:                                   # changement annulé : version inchangée, droits inchangés
        v = s.scalar(select(RightsVersion.version))
        s.execute(delete(FolderGrant).where(FolderGrant.user_id == ids["user"]))
        s.rollback()
    assert version(Session) == v and ids["sub"] in rights(Session, ids["user"])
    with Session() as s:                                   # déplacement hors de « Info » : héritage perdu
        sub = s.get(Folder, ids["sub"])
        private = create_folder(s, "Privé", None)
        s.flush()
        sub.parent_id, sub.path = private.id, private.path + f"{sub.id}/"
        s.commit()
    assert ids["sub"] not in rights(Session, ids["user"])


def test_admin_flag_change_invalidates(world):
    _, Session, _, ids = world
    with Session() as s:
        hidden = create_folder(s, "Direction", None)
        s.commit()
        hid = hidden.id
    assert hid not in rights(Session, ids["user"])
    with Session() as s:
        s.get(User, ids["user"]).is_admin = True
        s.commit()
    assert hid in rights(Session, ids["user"])


def test_token_bypasses_cache(world):
    _, Session, _, ids = world
    rights(Session, ids["user"])                            # met en cache les droits de la session
    with Session() as s:
        user = s.get(User, ids["user"])

        class Token:                                        # token limité à la lecture, sous « Info »
            root_folder_id = ids["news"]
            scopes = ["read"]

        got = folder_rights_map(s, Principal(user, token=Token()))
    assert set(got) == {ids["news"], ids["sub"]}, "les limites du token s'appliquent, jamais le cache de la session"


def test_valkey_down_still_correct(world, monkeypatch):
    _, Session, queue, ids = world

    class Down:
        def get(self, *a, **k):
            raise redis.ConnectionError("injoignable")
        set = get

    rights_cache.set_client(Down())
    assert rights(Session, ids["user"]) == {ids["media"], ids["news"], ids["sub"]}
    with Session() as s:
        s.execute(delete(FolderGrant).where(FolderGrant.user_id == ids["user"], FolderGrant.folder_id == ids["news"]))
        s.commit()
    assert ids["news"] not in rights(Session, ids["user"]), "copie en mémoire liée à la version de PostgreSQL"
    rights_cache.set_client(queue.r)


def test_valkey_memory_is_bounded_one_entry_per_account(world):
    """Une clé par compte, réécrite : 50 changements de droits ne laissent pas 50 entrées mortes dans Valkey
    (1 259 créations de dossiers avaient rempli Valkey au test de charge du 2026-12-19)."""
    client, Session, queue, ids = world
    h = login(client, "admin@example.org")
    for n in range(50):
        assert client.post("/folders", headers=h, json={"name": f"Lot {n}", "parent_id": None}).status_code == 201
        rights_cache._memo.clear()                     # comme un autre processus de l'API : relit Valkey
        rights(Session, ids["user"])
    keys = list(queue.r.scan_iter("mam:rights:*"))
    assert len(keys) <= 2, keys                        # l'opérateur (et l'administrateur, via l'API)
    assert all(k.count(":") == 2 for k in keys)        # mam:rights:{compte}, sans version dans la clé


def first_map(Session, user_id):
    with Session() as s:
        return folder_rights_map(s, Principal(s.get(User, user_id)))


def test_entry_of_another_version_is_ignored(world):
    _, Session, queue, ids = world
    first = rights(Session, ids["user"])
    v = version(Session)
    raw = queue.r.get(f"mam:rights:{ids['user']}")
    assert raw is not None and f'"v":{v}' in (raw if isinstance(raw, str) else raw.decode())
    rights_cache._memo.clear()
    assert rights_cache.get(ids["user"], v + 1) is None             # Valkey : autre version → recalcul
    assert rights_cache.get(ids["user"], v) == first_map(Session, ids["user"])
    assert rights(Session, ids["user"]) == first


def test_map_equals_folder_by_folder_rights(ctx):
    """Le calcul groupé (droits repris du parent) donne exactement les droits calculés dossier par dossier : droits
    directs, groupes, Interdit, administrateur, token limité à un sous-arbre."""
    import random

    from mam.auth import create_api_token
    from mam.permissions import _compute_folder_rights_map, effective_rights
    _, _, Session, _ = ctx
    rnd = random.Random(7)
    with Session() as s:
        folders = [create_folder(s, "R0", None), create_folder(s, "R1", None)]
        for i in range(120):
            folders.append(create_folder(s, f"D{i}", rnd.choice(folders)))
            s.flush()
        users = [User(email=f"u{i}@example.org", password_hash="x", is_active=True, is_admin=i == 0) for i in range(6)]
        groups = [Group(name=f"g{i}") for i in range(3)]
        s.add_all(users + groups)
        s.flush()
        for u in users[1:]:
            for f in rnd.sample(folders, 9):
                s.add(FolderGrant(folder_id=f.id, user_id=u.id, role=rnd.choice(list(FolderRole))))
            for g in rnd.sample(groups, 2):
                s.add(GroupMember(group_id=g.id, user_id=u.id))
        for g in groups:
            for f in rnd.sample(folders, 9):
                s.add(GroupFolderGrant(group_id=g.id, folder_id=f.id, role=rnd.choice(list(FolderRole))))
        s.commit()
        for u in users:
            principals = [Principal(u)]
            for root in (None, folders[5].id, folders[0].id):
                _, token = create_api_token(s, u, "t", ["read", "edit"], 30, root_folder_id=root)
                principals.append(Principal(u, token=token))
            for p in principals:
                expected = {f.id: r for f in folders if (r := effective_rights(s, p, f))}
                got = {k: v for k, v in _compute_folder_rights_map(s, p).items() if k in {f.id for f in folders}}
                assert got == expected
