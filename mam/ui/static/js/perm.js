// Droits et arborescence côté interface. Ne remplace jamais le contrôle de l'API :
// sert seulement à n'afficher que les actions possibles. Fonctions pures.

export const can = (rights, right) => Array.isArray(rights) && rights.includes(right);

/** Construit l'arbre à partir de GET /folders (liste plate avec parent_id et droits).
 *  Un dossier dont le parent n'est pas visible devient une racine de l'arbre affiché. */
export function buildTree(folders) {
  const byId = new Map(folders.map((f) => [f.id, { ...f, children: [] }]));
  const roots = [];
  for (const node of byId.values()) {
    const parent = node.parent_id && byId.get(node.parent_id);
    if (parent) parent.children.push(node); else roots.push(node);
  }
  const sort = (list) => { list.sort((a, b) => a.name.localeCompare(b.name, 'fr')); list.forEach((n) => sort(n.children)); };
  sort(roots);
  return roots;
}

/** Chemin (liste de dossiers) de la racine visible jusqu'au dossier. */
export function folderPath(folders, id) {
  const byId = new Map(folders.map((f) => [f.id, f]));
  const path = [];
  let cur = byId.get(id);
  while (cur) { path.unshift(cur); cur = cur.parent_id ? byId.get(cur.parent_id) : null; }
  return path;
}

export const uploadableFolders = (folders) => folders.filter((f) => can(f.rights, 'upload'));
export const managedFolders = (folders) => folders.filter((f) => can(f.rights, 'admin'));

/** Peut-on classer cet asset dans ce dossier ? Droit « modifier » sur l'origine et sur la cible, cible différente.
 *  Sert à l'affichage (cibles acceptées ou refusées) ; l'API refait le contrôle. */
export function canMoveTo(asset, target, folders) {
  if (!asset || !target || asset.folder_id === target.id) return false;
  const source = folders.find((f) => f.id === asset.folder_id);
  return Boolean(source) && can(source.rights, 'edit') && can(target.rights, 'edit');
}

export const movableTargets = (asset, folders) => folders.filter((f) => canMoveTo(asset, f, folders));

/** Navigation principale, organisée autour des médias, des dossiers et des jobs (la recherche est dans
 *  l'en-tête, sur toutes les pages). « Dossiers » : explorateur pour tous (actions selon les droits). */
export function navFor(me, folders) {
  const items = [
    { href: '#/', label: 'Accueil', id: 'dashboard' },
    { href: '#/library', label: 'Médias', id: 'library' },
    { href: '#/jobs', label: 'Jobs', id: 'jobs' },
  ];
  // Ingest : administrateurs (configuration) et personnes pouvant déposer (adresse de connexion, suivi).
  if (me.is_admin || uploadableFolders(folders).length) items.push({ href: '#/ingest', label: 'Ingest', id: 'ingest' });
  if (me.is_admin) items.push({ href: '#/mxl', label: 'MXL (bêta)', id: 'mxl' });
  if (me.is_admin) items.push({ href: '#/storages', label: 'Stockage', id: 'storages' });
  items.push({ href: '#/folders', label: 'Dossiers', id: 'folders' });   // explorateur, pour tous (actions selon les droits)
  items.push({ href: '#/activity', label: 'Activité', id: 'activity' });
  return items;
}

/** Liens du compte, regroupés avec la déconnexion (hors navigation principale). */
export function accountLinks(me) {
  const links = [{ href: '#/account', label: 'Mon compte', id: 'account' }];
  if (me.is_admin) links.push({ href: '#/admin/users', label: 'Utilisateurs', id: 'users' });
  if (me.is_admin) links.push({ href: '#/admin/groups', label: 'Groupes', id: 'groups' });
  if (me.is_admin) links.push({ href: '#/admin/directory', label: 'Annuaire AD/LDAP', id: 'directory' });
  if (me.is_admin) links.push({ href: '#/admin/settings', label: 'Paramètres', id: 'settings' });
  return links;
}

export const canUpload = (folders) => uploadableFolders(folders).length > 0;
