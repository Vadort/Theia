"""Droits par dossier.

Règles :
- droits : read, upload, edit, delete, admin ;
- rôles : reader ⊂ contributor ⊂ editor ⊂ manager ; `none` = aucun droit ;
- trois niveaux d'accès : **Interdit** = `none`, **Lecture seule** = `reader`,
  **Modification** = `editor` (lire, déposer, modifier) ; `contributor` (dépôt) et `manager`
  (gestion du dossier : supprimer, administrer) restent des rôles avancés ;
- héritage : le grant le plus proche du dossier (lui-même, puis ses ancêtres) l'emporte ;
  un `none` sur un sous-dossier est une exception aux droits hérités ;
- `is_admin` : tous les droits partout (avec une session ; jamais via un token) ;
- token : droits ∩ permissions du token (jamais admin) ∩ sous-arbre de son dossier racine.

Groupes (droits hérités des groupes, en plus des droits directs) — règles appliquées dans cet ordre :
1. **Sources** : les grants directs de l'utilisateur, et ceux de chacun de ses groupes.
2. **Par source**, le grant le plus proche du dossier s'applique (règle d'héritage ci-dessus) : un « Interdit »
   d'un groupe sur un sous-dossier annule seulement ce que ce groupe donnait par héritage.
3. **Cumul** : les droits des sources s'additionnent ; comme les rôles sont emboîtés, le résultat est le rôle le
   plus permissif parmi les sources — jamais plus qu'une source ne donne à elle seule.
4. **Conflit avec un Interdit direct** : si le grant direct le plus proche de l'utilisateur est « Interdit »,
   il n'a aucun accès à ce sous-arbre, quels que soient ses groupes (exclusion individuelle explicite).
5. Un groupe ne donne jamais le rôle d'administrateur global (attribut du compte seulement) ; il peut donner
   « Gestion du dossier » sur un dossier. Les tokens restent limités à leurs permissions et à leur sous-arbre.
"""
import enum
import uuid
from collections.abc import Iterable

from sqlalchemy import any_, bindparam, or_, select
from sqlalchemy.types import UserDefinedType
from sqlalchemy.orm import Session

from mam import rights_cache
from mam.auth import Principal
from mam.models import Folder, FolderGrant, FolderRole, Group, GroupFolderGrant, GroupMember


class Right(str, enum.Enum):
    READ = "read"
    UPLOAD = "upload"
    EDIT = "edit"
    DELETE = "delete"
    ADMIN = "admin"


ALL_RIGHTS = frozenset(Right)
ROLE_RIGHTS: dict[FolderRole, frozenset[Right]] = {
    FolderRole.READER: frozenset({Right.READ}),
    FolderRole.CONTRIBUTOR: frozenset({Right.READ, Right.UPLOAD}),
    FolderRole.EDITOR: frozenset({Right.READ, Right.UPLOAD, Right.EDIT}),
    FolderRole.MANAGER: ALL_RIGHTS,
    FolderRole.NONE: frozenset(),
}
DEFAULT_FOLDER_NAME = "Médias"
INGEST_FOLDER_NAME = "INGEST"                  # dépôts de l'agent d'ingest (ingest-agent/)


class AccessLevel(str, enum.Enum):
    """Niveaux d'accès présentés aux utilisateurs ; chacun correspond à un rôle."""
    FORBIDDEN = "forbidden"
    READ_ONLY = "read_only"
    MODIFY = "modify"


LEVEL_ROLES: dict[AccessLevel, FolderRole] = {
    AccessLevel.FORBIDDEN: FolderRole.NONE,
    AccessLevel.READ_ONLY: FolderRole.READER,
    AccessLevel.MODIFY: FolderRole.EDITOR,
}
_ROLE_LEVELS = {role: level for level, role in LEVEL_ROLES.items()}


def role_level(role: FolderRole) -> AccessLevel | None:
    """Niveau correspondant à un rôle ; None pour un rôle avancé (dépôt, gestion)."""
    return _ROLE_LEVELS.get(role)


def access_level(rights: frozenset[Right] | set[Right]) -> AccessLevel:
    """Niveau effectif : sans lecture → Interdit ; avec modification → Modification ; sinon Lecture seule."""
    if Right.READ not in rights:
        return AccessLevel.FORBIDDEN
    return AccessLevel.MODIFY if Right.EDIT in rights else AccessLevel.READ_ONLY


def _role_for(chain: list[uuid.UUID], grants: dict[uuid.UUID, FolderRole]) -> FolderRole | None:
    """Grant le plus proche : on remonte du dossier vers la racine."""
    for folder_id in reversed(chain):
        if folder_id in grants:
            return grants[folder_id]
    return None


def _apply_principal(principal: Principal, chain: list[uuid.UUID], rights: frozenset[Right]) -> frozenset[Right]:
    token = principal.token
    if token is None:
        return rights
    if token.root_folder_id is not None and token.root_folder_id not in chain:
        return frozenset()
    # Seules les permissions de dossier comptent ici (« users » ne concerne que la gestion des comptes).
    folder_scopes = {Right(s) for s in token.scopes if s in Right._value2member_map_}
    return rights & folder_scopes - {Right.ADMIN}


def _user_grants(db: Session, user_id: uuid.UUID, folder_ids: Iterable[uuid.UUID] | None = None) -> dict:
    query = select(FolderGrant.folder_id, FolderGrant.role).where(FolderGrant.user_id == user_id)
    if folder_ids is not None:
        query = query.where(FolderGrant.folder_id.in_(list(folder_ids)))
    return dict(db.execute(query).all())


def _group_grants(db: Session, user_id: uuid.UUID, folder_ids: Iterable[uuid.UUID] | None = None) -> dict:
    """{groupe: {dossier: rôle}} pour les groupes dont l'utilisateur est membre."""
    query = (select(GroupFolderGrant.group_id, GroupFolderGrant.folder_id, GroupFolderGrant.role)
             .join(GroupMember, GroupMember.group_id == GroupFolderGrant.group_id).where(GroupMember.user_id == user_id))
    if folder_ids is not None:
        query = query.where(GroupFolderGrant.folder_id.in_(list(folder_ids)))
    out: dict[uuid.UUID, dict[uuid.UUID, FolderRole]] = {}
    for group_id, folder_id, role in db.execute(query):
        out.setdefault(group_id, {})[folder_id] = role
    return out


ROLE_RANK = {FolderRole.NONE: 0, FolderRole.READER: 1, FolderRole.CONTRIBUTOR: 2, FolderRole.EDITOR: 3, FolderRole.MANAGER: 4}


def combined_role(chain: list[uuid.UUID], direct: dict, groups: dict) -> FolderRole | None:
    """Rôle effectif selon les règles du module (sources, proximité par source, cumul, Interdit direct).
    None : aucune source ne s'applique (aucun accès)."""
    own = _role_for(chain, direct)
    if own is FolderRole.NONE:
        return FolderRole.NONE                                   # règle 4 : exclusion individuelle explicite
    roles = [r for r in [own, *(_role_for(chain, g) for g in groups.values())] if r is not None]
    return max(roles, key=ROLE_RANK.__getitem__) if roles else None   # règle 3 : le plus permissif


def effective_rights(db: Session, principal: Principal, folder: Folder) -> frozenset[Right]:
    chain = folder.chain()
    if principal.user.is_admin:
        base = ALL_RIGHTS
    else:
        role = combined_role(chain, _user_grants(db, principal.user.id, chain), _group_grants(db, principal.user.id, chain))
        base = ROLE_RIGHTS[role] if role else frozenset()
    return _apply_principal(principal, chain, base)


def folder_rights_map(db: Session, principal: Principal) -> dict[uuid.UUID, frozenset[Right]]:
    """Droits effectifs sur chaque dossier (dossiers sans aucun droit exclus). Sessions : cache par compte
    (mam.rights_cache), invalidé à chaque changement de dossier, de droit, de groupe ou de compte."""
    version = None
    if principal.token is None:
        version = rights_cache.current_version(db)    # lue AVANT les droits (voir mam.rights_cache)
        if version is not None:
            cached = rights_cache.get(principal.user.id, version)
            if cached is not None:
                return cached
    result = _compute_folder_rights_map(db, principal)
    if version is not None:
        rights_cache.put(principal.user.id, version, result)
    return result


def _compute_folder_rights_map(db: Session, principal: Principal) -> dict[uuid.UUID, frozenset[Right]]:
    folders = db.execute(select(Folder.id, Folder.path)).all()
    grants = {} if principal.user.is_admin else _user_grants(db, principal.user.id)
    groups = {} if principal.user.is_admin else _group_grants(db, principal.user.id)
    # Un dossier sans droit propre a exactement les droits de son parent : calcul complet pour les seuls dossiers où
    # une source (droit direct, groupe, racine d'un token) s'applique, repris tel quel pour leurs descendants.
    own = {str(f) for f in grants} | {str(f) for g in groups.values() for f in g}
    if principal.token is not None and principal.token.root_folder_id is not None:
        own.add(str(principal.token.root_folder_id))
    by_path: dict[str, frozenset[Right]] = {}

    def rights_at(path: str) -> frozenset[Right]:
        parts = path.strip("/").split("/")
        while len(parts) > 1 and parts[-1] not in own:
            parts.pop()
        key = "/".join(parts)
        rights = by_path.get(key)
        if rights is None:
            chain = [uuid.UUID(p) for p in parts]
            if principal.user.is_admin:
                base = ALL_RIGHTS
            else:
                role = combined_role(chain, grants, groups)
                base = ROLE_RIGHTS[role] if role else frozenset()
            rights = by_path[key] = _apply_principal(principal, chain, base)
        return rights

    return {folder_id: rights for folder_id, path in folders if (rights := rights_at(path))}


def explain_access(db: Session, user) -> list[dict]:
    """Droits effectifs d'un utilisateur, dossier par dossier, avec leur origine (affichage « droits hérités »).
    Un élément par dossier où une source s'applique : rôle effectif, règle appliquée et sources
    [{kind: direct|group, group_id, group_name, role, granted_on (dossier du grant), inherited}]."""
    folders = db.execute(select(Folder.id, Folder.name, Folder.path)).all()
    names = {fid: name for fid, name, _ in folders}
    if user.is_admin:
        return [{"folder_id": fid, "role": FolderRole.MANAGER, "rule": "admin", "sources": []} for fid, _, _ in folders]
    direct = _user_grants(db, user.id)
    groups = _group_grants(db, user.id)
    group_names = dict(db.execute(select(Group.id, Group.name).where(Group.id.in_(list(groups)))).all()) if groups else {}
    out = []
    for fid, _, path in folders:
        chain = [uuid.UUID(p) for p in path.strip("/").split("/")]
        sources = []
        for kind, gid, grants in [("direct", None, direct), *(("group", g, gr) for g, gr in groups.items())]:
            on = next((f for f in reversed(chain) if f in grants), None)
            if on is not None:
                sources.append({"kind": kind, "group_id": gid, "group_name": group_names.get(gid) if gid else None,
                                "role": grants[on], "granted_on": on, "granted_on_name": names.get(on), "inherited": on != fid})
        if not sources:
            continue
        role = combined_role(chain, direct, groups)
        own = next((x for x in sources if x["kind"] == "direct"), None)
        if len(sources) == 1:
            rule = "single"
        else:                                                    # plusieurs sources : Interdit direct, sinon cumul
            rule = "direct_forbidden" if own and own["role"] is FolderRole.NONE else "union"
        out.append({"folder_id": fid, "role": role, "rule": rule, "sources": sources})
    return out


def folders_beyond(db: Session, holder, *, user=None, group_id: uuid.UUID | None = None) -> list[uuid.UUID]:
    """Dossiers où ce compte (`user`) ou ce groupe (`group_id`) a des droits que `holder` n'a pas : garde-fou contre
    l'élévation de privilège (mot de passe d'autrui, ajout dans un groupe)."""
    mine = folder_rights_map(db, Principal(holder))
    if user is not None:
        theirs = folder_rights_map(db, Principal(user))
    else:
        grants = dict(db.execute(select(GroupFolderGrant.folder_id, GroupFolderGrant.role)
                                 .where(GroupFolderGrant.group_id == group_id)).all())
        theirs = {}
        for fid, path in db.execute(select(Folder.id, Folder.path)) if grants else ():
            role = _role_for([uuid.UUID(p) for p in path.strip("/").split("/")], grants)
            if role:
                theirs[fid] = ROLE_RIGHTS[role]
    return [fid for fid, rights in theirs.items() if rights - mine.get(fid, frozenset())]


def readable_folder_ids(db: Session, principal: Principal) -> set[uuid.UUID]:
    return {fid for fid, rights in folder_rights_map(db, principal).items() if Right.READ in rights}


class _UuidArrayText(UserDefinedType):
    """Tableau d'UUID envoyé en un texte, typé dès la lecture de la requête (« $1::UUID[] »). Surtout pas CAST(texte AS UUID[]) :
    PostgreSQL refait alors la conversion de toute la liste pour CHAQUE ligne lue (page Jobs : 20 s avec 800 dossiers)."""
    cache_ok = True
    render_bind_cast = True

    def get_col_spec(self, **_kw) -> str:
        return "UUID[]"


def in_folders(db: Session | str, column, folder_ids: Iterable[uuid.UUID]):
    """Condition « column est l'un de ces dossiers ». PostgreSQL : la liste part en UN paramètre (texte d'un tableau) ; avec IN,
    chaque dossier est un paramètre et sa préparation coûte plus que la requête elle-même (milliers de dossiers). `db` : session, ou nom du dialecte."""
    ids = list(folder_ids)
    if (db if isinstance(db, str) else db.get_bind().dialect.name) != "postgresql":
        return column.in_(ids)
    return column == any_(bindparam(None, "{" + ",".join(map(str, ids)) + "}", type_=_UuidArrayText(), unique=True))


def create_folder(db: Session, name: str, parent: Folder | None) -> Folder:
    """Crée un dossier et calcule son chemin. Ne valide pas la transaction."""
    folder = Folder(id=uuid.uuid4(), name=name, parent=parent)
    folder.path = (parent.path if parent else "/") + f"{folder.id}/"
    db.add(folder)
    return folder


def default_folder(db: Session) -> Folder:
    """Dossier racine par défaut des imports (créé par la migration 0006, ou ici si absent)."""
    folder = db.scalar(select(Folder).where(Folder.parent_id.is_(None), Folder.name == DEFAULT_FOLDER_NAME))
    if folder is None:
        folder = create_folder(db, DEFAULT_FOLDER_NAME, None)
        db.flush()
    return folder


def ingest_folder(db: Session) -> tuple[list[Folder], Folder]:
    """Dossiers « INGEST » existants (racine d'abord, puis dans le dossier par défaut), et le dossier par défaut où le créer sinon : il y
    hérite des droits, alors qu'à la racine personne ne pourrait y déposer."""
    home = default_folder(db)
    rows = db.scalars(select(Folder).where(or_(Folder.parent_id.is_(None), Folder.parent_id == home.id)))
    found = [f for f in rows if f.name.casefold() == INGEST_FOLDER_NAME.casefold()]
    return sorted(found, key=lambda f: f.parent_id is not None), home


# --- Gestion des sous-dossiers et impact d'un déplacement ------------------------------------------

def can_create_child(rights: frozenset[Right]) -> bool:
    """Créer un sous-dossier : « Modification » ou « Gestion du dossier » sur le dossier parent."""
    return Right.EDIT in rights or Right.ADMIN in rights


def can_rename_or_delete(rights: frozenset[Right], parent_rights: frozenset[Right] | None) -> bool:
    """Renommer ou supprimer : « Gestion » du dossier, ou « Modification » sur le dossier ET sur son parent
    (un sous-dossier en exception « Lecture seule » reste protégé). Dossier racine : administrateurs."""
    if Right.ADMIN in rights:
        return True
    return parent_rights is not None and Right.EDIT in rights and Right.EDIT in parent_rights


def folder_audience(db: Session, folder: Folder) -> dict[uuid.UUID, AccessLevel]:
    """Niveau d'accès de chaque utilisateur actif non administrateur ayant un accès à ce dossier (les
    administrateurs voient tout, partout : ils ne changent rien à la comparaison)."""
    from mam.models import User
    chain = folder.chain()
    rows = db.execute(select(FolderGrant.user_id, FolderGrant.folder_id, FolderGrant.role)
                      .join(User, User.id == FolderGrant.user_id)
                      .where(FolderGrant.folder_id.in_(chain), User.is_active.is_(True), User.is_admin.is_(False))).all()
    per_user: dict[uuid.UUID, dict[uuid.UUID, FolderRole]] = {}
    for user_id, folder_id, role in rows:
        per_user.setdefault(user_id, {})[folder_id] = role
    per_user_groups: dict[uuid.UUID, dict[uuid.UUID, dict[uuid.UUID, FolderRole]]] = {}
    for user_id, group_id, folder_id, role in db.execute(
            select(GroupMember.user_id, GroupFolderGrant.group_id, GroupFolderGrant.folder_id, GroupFolderGrant.role)
            .join(GroupMember, GroupMember.group_id == GroupFolderGrant.group_id).join(User, User.id == GroupMember.user_id)
            .where(GroupFolderGrant.folder_id.in_(chain), User.is_active.is_(True), User.is_admin.is_(False))):
        per_user_groups.setdefault(user_id, {}).setdefault(group_id, {})[folder_id] = role
    out = {}
    for user_id in set(per_user) | set(per_user_groups):
        role = combined_role(chain, per_user.get(user_id, {}), per_user_groups.get(user_id, {}))
        level = access_level(ROLE_RIGHTS[role]) if role else AccessLevel.FORBIDDEN
        if level is not AccessLevel.FORBIDDEN:
            out[user_id] = level
    return out


def move_impact(db: Session, source: Folder, target: Folder) -> dict[str, int | bool]:
    """Ce que change un déplacement source → cible pour les autres utilisateurs (nombres seulement)."""
    before, after = folder_audience(db, source), folder_audience(db, target)
    gained = sum(1 for u in after if u not in before)
    lost = sum(1 for u in before if u not in after)
    changed = sum(1 for u in after if u in before and after[u] != before[u])
    return {"same_access": not (gained or lost or changed), "newly_visible": gained, "no_longer_visible": lost,
            "level_changed": changed}


# --- Droits sur les outils et les actions (mam.capabilities) ------------------------------------------------

def explain_capabilities(db: Session, user) -> dict[str, list[dict]]:
    """Droit → origines ([{"type": "direct"}, {"type": "group", "id", "name"}…]). Administrateur : tous, origine
    « admin »."""
    from mam.capabilities import CATALOG
    from mam.models import GroupCapability, UserCapability
    if user.is_admin:
        return {c.key: [{"type": "admin"}] for c in CATALOG}
    out: dict[str, list[dict]] = {}
    for (cap,) in db.execute(select(UserCapability.capability).where(UserCapability.user_id == user.id)):
        out.setdefault(cap, []).append({"type": "direct"})
    rows = db.execute(select(GroupCapability.capability, Group.id, Group.name)
                      .join(Group, Group.id == GroupCapability.group_id)
                      .join(GroupMember, GroupMember.group_id == Group.id)
                      .where(GroupMember.user_id == user.id).order_by(Group.name))
    for cap, gid, name in rows:
        out.setdefault(cap, []).append({"type": "group", "id": str(gid), "name": name})
    return out


def explain_send_targets(db: Session, user) -> dict:
    """Stockages de playout choisis pour « Send to » : id → origines (direct, groupe). Administrateur : {}."""
    from mam.models import GroupSendTarget, UserSendTarget
    out: dict = {}
    if user.is_admin:
        return out
    for (sid,) in db.execute(select(UserSendTarget.storage_id).where(UserSendTarget.user_id == user.id)):
        out.setdefault(sid, []).append({"type": "direct"})
    rows = db.execute(select(GroupSendTarget.storage_id, Group.id, Group.name)
                      .join(Group, Group.id == GroupSendTarget.group_id)
                      .join(GroupMember, GroupMember.group_id == Group.id)
                      .where(GroupMember.user_id == user.id).order_by(Group.name))
    for sid, gid, name in rows:
        out.setdefault(sid, []).append({"type": "group", "id": str(gid), "name": name})
    return out


def effective_capabilities(db: Session, user) -> frozenset[str]:
    """Droits effectifs d'un compte : directs ∪ groupes ; tous pour un administrateur. Clés inconnues ignorées."""
    from mam.capabilities import KEYS
    if user.is_admin:
        return KEYS
    return frozenset(explain_capabilities(db, user)) & KEYS
