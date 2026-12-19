"""Données de droits à grande échelle (base jetable) : python /bench/seed_scale.py NB_DOSSIERS

Ajoute à la base de mesure : dossiers jusqu'à N_FOLDERS, 200 comptes, 20 groupes, droits directs et de groupe.
L'opérateur du banc (bench-operateur) devient membre de 3 groupes, comme un utilisateur ordinaire."""
import os, random, sys, uuid
assert os.environ.get("MAM_BENCH") == "1"
from sqlalchemy import select, func
from mam.auth import hash_password
from mam.db import get_session
from mam.models import Folder, FolderGrant, FolderRole, Group, GroupFolderGrant, GroupMember, User
from mam.permissions import create_folder
N_FOLDERS, N_USERS, N_GROUPS = int(sys.argv[1]), 200, 20
rng = random.Random(7)
with get_session() as db:
    folders = list(db.scalars(select(Folder)))
    while len(folders) < N_FOLDERS:                       # arborescence de 2 à 4 niveaux
        parent = rng.choice(folders) if rng.random() < .85 else None
        if parent is not None and parent.path.count("/") > 4: parent = None
        f = create_folder(db, f"Dossier {len(folders)}", parent); db.flush(); folders.append(f)
    if db.scalar(select(func.count()).select_from(Group)):    # comptes et groupes déjà créés : dossiers seulement
        db.commit(); print("dossiers", len(folders), "(comptes et droits inchangés)"); sys.exit(0)
    pw = hash_password(os.environ["BENCH_PASSWORD"])
    users = [User(email=f"u{i}@example.invalid", password_hash=pw) for i in range(N_USERS)]
    db.add_all(users); db.flush()
    groups = [Group(name=f"Groupe {i}") for i in range(N_GROUPS)]; db.add_all(groups); db.flush()
    roles = [FolderRole.READER, FolderRole.READER, FolderRole.CONTRIBUTOR, FolderRole.EDITOR]
    for g in groups:
        for f in rng.sample(folders, 25):
            db.add(GroupFolderGrant(group_id=g.id, folder_id=f.id, role=rng.choice(roles)))
    op = db.scalar(select(User).where(User.email == "bench-operateur@example.invalid"))
    for u in users + [op]:
        for g in rng.sample(groups, rng.choice((2, 3)) if u is not op else 3):
            db.add(GroupMember(group_id=g.id, user_id=u.id))
        for f in rng.sample(folders, 5):
            db.add(FolderGrant(folder_id=f.id, user_id=u.id, role=rng.choice(roles + [FolderRole.NONE])))
    db.commit()
    print("dossiers", db.scalar(select(func.count()).select_from(Folder)), "comptes", db.scalar(select(func.count()).select_from(User)),
          "droits directs", db.scalar(select(func.count()).select_from(FolderGrant)), "droits de groupe", db.scalar(select(func.count()).select_from(GroupFolderGrant)))
