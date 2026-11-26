"""Droits par dossier.

Règles (CLAUDE.md, « Modèle d'accès ») :
- droits : read, upload, edit, delete, admin ;
- rôles : reader ⊂ contributor ⊂ editor ⊂ manager ; `none` = aucun droit ;
- trois niveaux d'accès (CLAUDE.md) : **Interdit** = `none`, **Lecture seule** = `reader`,
  **Modification** = `editor` (lire, déposer, modifier) ; `contributor` (dépôt) et `manager`
  (gestion du dossier : supprimer, administrer) restent des rôles avancés ;
- héritage : le grant le plus proche du dossier (lui-même, puis ses ancêtres) l'emporte ;
  un `none` sur un sous-dossier est une exception aux droits hérités ;
- `is_admin` : tous les droits partout (avec une session ; jamais via un token) ;
- token : droits ∩ permissions du token (jamais admin) ∩ sous-arbre de son dossier racine.
"""
import enum
import uuid
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from mam.auth import Principal
from mam.models import Folder, FolderGrant, FolderRole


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
    return rights & {Right(s) for s in token.scopes} - {Right.ADMIN}


def _user_grants(db: Session, user_id: uuid.UUID, folder_ids: Iterable[uuid.UUID] | None = None) -> dict:
    query = select(FolderGrant.folder_id, FolderGrant.role).where(FolderGrant.user_id == user_id)
    if folder_ids is not None:
        query = query.where(FolderGrant.folder_id.in_(list(folder_ids)))
    return dict(db.execute(query).all())


def effective_rights(db: Session, principal: Principal, folder: Folder) -> frozenset[Right]:
    chain = folder.chain()
    if principal.user.is_admin:
        base = ALL_RIGHTS
    else:
        role = _role_for(chain, _user_grants(db, principal.user.id, chain))
        base = ROLE_RIGHTS[role] if role else frozenset()
    return _apply_principal(principal, chain, base)


def folder_rights_map(db: Session, principal: Principal) -> dict[uuid.UUID, frozenset[Right]]:
    """Droits effectifs sur chaque dossier (dossiers sans aucun droit exclus).
    MVP : calcul en mémoire sur tous les dossiers ; à mettre en cache (Redis) si le nombre grandit."""
    folders = db.execute(select(Folder.id, Folder.path)).all()
    grants = {} if principal.user.is_admin else _user_grants(db, principal.user.id)
    result = {}
    for folder_id, path in folders:
        chain = [uuid.UUID(p) for p in path.strip("/").split("/")]
        if principal.user.is_admin:
            base = ALL_RIGHTS
        else:
            role = _role_for(chain, grants)
            base = ROLE_RIGHTS[role] if role else frozenset()
        rights = _apply_principal(principal, chain, base)
        if rights:
            result[folder_id] = rights
    return result


def readable_folder_ids(db: Session, principal: Principal) -> set[uuid.UUID]:
    return {fid for fid, rights in folder_rights_map(db, principal).items() if Right.READ in rights}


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
    out = {}
    for user_id, grants in per_user.items():
        role = _role_for(chain, grants)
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
