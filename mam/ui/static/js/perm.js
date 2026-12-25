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

/** Peut-on classer cet asset dans ce dossier ? Droit « modifier » sur l'origine ; sur la cible, « modifier », ou
 *  « lecture » avec le droit « Classer en lecture seule » (assets.classify) ; cible différente.
 *  Sert à l'affichage (cibles acceptées ou refusées) ; l'API refait le contrôle. */
export function canMoveTo(asset, target, folders, me = null) {
  if (!asset || !target || asset.folder_id === target.id) return false;
  const source = folders.find((f) => f.id === asset.folder_id);
  if (!source || !can(source.rights, 'edit')) return false;
  return can(target.rights, 'edit') || (hasCap(me, 'assets.classify') && can(target.rights, 'read'));
}

export const movableTargets = (asset, folders, me = null) => folders.filter((f) => canMoveTo(asset, f, folders, me));

/** Droit sur un outil ou une action (GET /auth/me → capabilities ; administrateur : tous). L'API refait le contrôle. */
export const hasCap = (me, cap) => Boolean(me) && (me.is_admin || (Array.isArray(me.capabilities) && me.capabilities.includes(cap)));

/** Lancer un workflow sur un média : droit « Lancer », ou « Gérer » qui le comprend. */
export const canRunWorkflows = (me) => hasCap(me, 'workflows.run') || hasCap(me, 'workflows.manage');

/** Libellés courts (messages « droit requis ») ; le catalogue complet vient de GET /capabilities. */
export const CAP_LABELS = {
  'ingest.view': 'Ingest : voir', 'ingest.manage': 'Ingest : gérer', 'mxl.view': 'MXL : voir', 'mxl.manage': 'MXL : gérer',
  'storages.view': 'Stockage : voir', 'storages.scan': 'Stockage : lancer un scan', 'storages.manage': 'Stockage : gérer',
  'settings.manage': 'Paramètres : gérer', 'users.manage': 'Utilisateurs : gérer les comptes',
  'groups.manage': 'Utilisateurs : gérer les groupes', 'directory.manage': 'Annuaire : gérer', 'activity.view': 'Activité : voir', 'stats.view': 'Statistiques : voir',
  'rundowns.view': 'Conduites : voir', 'rundowns.edit': 'Conduites : associer un média',
  'audit.view': 'Audit : consulter', 'assets.download': 'Télécharger l’original', 'assets.send': 'Send to',
  'assets.classify': 'Classer en lecture seule', 'jobs.retry': 'Relancer les traitements', 'jobs.remove': 'Retirer des jobs', 'assets.archive': 'Archiver et restaurer', 'assets.delete': 'Supprimer des médias',
  'workflows.view': 'Workflows : voir', 'workflows.manage': 'Workflows : gérer', 'workflows.run': 'Workflows : lancer', 'workflows.approve': 'Workflows : valider',
};
export const capLabel = (cap) => CAP_LABELS[cap] || cap;

/** Navigation principale, organisée autour des médias, des dossiers et des jobs (la recherche est dans
 *  l'en-tête, sur toutes les pages). « Dossiers » : explorateur pour tous (actions selon les droits).
 *  Outils (Ingest, MXL, Stockage, Activité) : selon les droits sur les outils. */
export function navFor(me, folders) {
  const items = [
    { href: '#/', label: 'Accueil', id: 'dashboard' },
    { href: '#/library', label: 'Médias', id: 'library' },
    { href: '#/jobs', label: 'Jobs', id: 'jobs' },
  ];
  // Ingest : gestionnaires (configuration), ou droit de voir + un dossier où déposer (adresse de connexion, suivi).
  if (hasCap(me, 'ingest.manage') || (hasCap(me, 'ingest.view') && uploadableFolders(folders).length)) {
    items.push({ href: '#/ingest', label: 'Ingest', id: 'ingest' });
  }
  if (hasCap(me, 'mxl.view')) items.push({ href: '#/mxl', label: 'MXL (bêta)', id: 'mxl' });
  if (hasCap(me, 'workflows.view')) items.push({ href: '#/workflows', label: 'Workflows', id: 'workflows' });
  if (me.rundowns && hasCap(me, 'rundowns.view')) items.push({ href: '#/rundowns', label: 'Conduites', id: 'rundowns' });
  if (hasCap(me, 'storages.view')) items.push({ href: '#/storages', label: 'Stockage', id: 'storages' });
  items.push({ href: '#/folders', label: 'Dossiers', id: 'folders' });   // explorateur, pour tous (actions selon les droits)
  if (hasCap(me, 'activity.view') || hasCap(me, 'stats.view')) items.push({ href: '#/activity', label: 'Activité', id: 'activity' });
  return items;
}

/** Liens du compte, regroupés avec la déconnexion (hors navigation principale), selon les droits sur les outils. */
export function accountLinks(me) {
  const links = [{ href: '#/account', label: 'Mon compte', id: 'account' }];
  if (hasCap(me, 'users.manage')) links.push({ href: '#/admin/users', label: 'Utilisateurs', id: 'users' });
  if (hasCap(me, 'groups.manage')) links.push({ href: '#/admin/groups', label: 'Groupes', id: 'groups' });
  if (hasCap(me, 'directory.manage')) links.push({ href: '#/admin/directory', label: 'Annuaire AD/LDAP', id: 'directory' });
  if (hasCap(me, 'settings.manage')) links.push({ href: '#/admin/settings', label: 'Paramètres', id: 'settings' });
  return links;
}

/** Bloc de cases « Droits sur les outils et actions » : une ligne par outil, une case par droit.
 *  catalog : GET /capabilities ; selected : droits attribués ; inherited : clé → libellé d'origine (« via le groupe X »),
 *  affichés cochés et grisés ; editable : droits que la personne qui édite peut attribuer (null : tous).
 *  Renvoie des lignes de données, rendues par la vue (fonction pure, testée). */
export function capabilityRows(catalog, { selected = [], inherited = {}, editable = null } = {}) {
  const rows = [];
  for (const c of catalog) {
    let row = rows.find((r) => r.category === c.category);
    if (!row) { row = { category: c.category, kind: c.kind, items: [] }; rows.push(row); }
    const via = inherited[c.key] || null;
    const allowed = editable === null || editable.includes(c.key);
    row.items.push({ key: c.key, label: c.label, description: c.description, checked: selected.includes(c.key),
      via, disabled: !allowed, reason: allowed ? null : 'vous n’avez pas ce droit : seul un administrateur peut l’attribuer' });
  }
  return rows;
}

export const canUpload = (folders) => uploadableFolders(folders).length > 0;
