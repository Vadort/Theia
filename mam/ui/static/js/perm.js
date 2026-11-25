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

/** Navigation visible selon le profil. */
export function navFor(me, folders) {
  const items = [
    { href: '#/', label: 'Tableau de bord', id: 'dashboard' },
    { href: '#/library', label: 'Bibliothèque', id: 'library' },
    { href: '#/jobs', label: 'Jobs', id: 'jobs' },
  ];
  if (uploadableFolders(folders).length) items.push({ href: '#/upload', label: 'Déposer', id: 'upload' });
  items.push({ href: '#/activity', label: 'Activité', id: 'activity' });
  if (me.is_admin || managedFolders(folders).length) items.push({ href: '#/admin/folders', label: 'Dossiers et droits', id: 'folders' });
  if (me.is_admin) items.push({ href: '#/admin/users', label: 'Utilisateurs', id: 'users' });
  items.push({ href: '#/account', label: 'Mon compte', id: 'account' });
  return items;
}
