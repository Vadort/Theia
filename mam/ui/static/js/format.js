// Formats et libellés uniformes (français). Fonctions pures.

const nf = new Intl.NumberFormat('fr-FR', { maximumFractionDigits: 1 });
const dtf = new Intl.DateTimeFormat('fr-FR', { dateStyle: 'short', timeStyle: 'short' });

export function formatBytes(n) {
  if (n === null || n === undefined) return '—';
  const units = ['o', 'Ko', 'Mo', 'Go', 'To'];
  let v = n;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
  return `${i === 0 ? v : nf.format(v)} ${units[i]}`;
}

export function formatDuration(seconds) {
  if (seconds === null || seconds === undefined) return '—';
  const s = Math.round(seconds);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = String(s % 60).padStart(2, '0');
  return h ? `${h} h ${String(m).padStart(2, '0')} min ${sec} s` : `${m} min ${sec} s`;
}

export function formatDate(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '—' : dtf.format(d);
}

export const STATUS_LABELS = {
  pending: 'En attente', processing: 'En cours', indexed: 'Indexé', failed: 'En échec',
  ready: 'Prêt',
};
export const statusLabel = (s) => STATUS_LABELS[s] || s || '—';

export const KIND_LABELS = { thumbnail: 'Vignette', proxy: 'Proxy vidéo', pivot: 'Format pivot' };
export const MEDIA_TYPE_LABELS = { video: 'Vidéo', audio: 'Audio', image: 'Image', application: 'Document', text: 'Texte' };
export const mediaTypeLabel = (mime) => MEDIA_TYPE_LABELS[(mime || '').split('/')[0]] || 'Autre';

// Trois niveaux d'accès (CLAUDE.md) : Interdit (none), Lecture seule (reader), Modification (editor).
// Rôles avancés : dépôt seul (contributor), gestion du dossier (manager).
export const ROLE_LABELS = {
  none: 'Interdit', reader: 'Lecture seule', editor: 'Modification',
  contributor: 'Dépôt (lecture et dépôt)', manager: 'Gestion du dossier (tous les droits)',
};
export const LEVEL_ROLES = ['none', 'reader', 'editor'];
export const ADVANCED_ROLES = ['contributor', 'manager'];
export const ROLE_HELP = {
  none: 'aucun accès : le dossier et ses médias sont invisibles, y compris en recherche',
  reader: 'consulter, rechercher, lire les médias et télécharger les originaux',
  editor: 'consulter, déposer, modifier et relancer les traitements (sans supprimer)',
  contributor: 'consulter et déposer',
  manager: 'tous les droits, y compris supprimer et gérer les droits du dossier',
};
export const ACCESS_LABELS = { forbidden: 'Interdit', read_only: 'Lecture seule', modify: 'Modification' };
/** Libellé de l'accès effectif à un dossier : le niveau, ou « Gestion du dossier » avec le droit administrer. */
export const accessLabel = (folder) => ((folder.rights || []).includes('admin') ? 'Gestion du dossier (tous les droits)' : ACCESS_LABELS[folder.access] || '—');
export const RIGHT_LABELS = { read: 'lire', upload: 'déposer', edit: 'modifier', delete: 'supprimer', admin: 'administrer' };
/** Droits dans l'ordre croissant (et non l'ordre alphabétique renvoyé par l'API). */
export const rightsText = (rights) => Object.keys(RIGHT_LABELS).filter((r) => rights.includes(r)).map((r) => RIGHT_LABELS[r]).join(', ');
export const SCOPE_LABELS = { read: 'Lire', upload: 'Déposer', edit: 'Modifier', delete: 'Supprimer' };

export const AUDIT_LABELS = {
  login: 'Connexion', login_failed: 'Connexion refusée', login_blocked: 'Connexion bloquée', logout: 'Déconnexion',
  session_revoked: 'Session révoquée', password_changed: 'Mot de passe modifié',
  password_change_failed: 'Changement de mot de passe refusé', user_created: 'Utilisateur créé',
  user_updated: 'Utilisateur modifié', token_created: 'Token créé', token_revoked: 'Token révoqué',
  folder_created: 'Dossier créé', folder_renamed: 'Dossier renommé', folder_deleted: 'Dossier supprimé',
  grant_set: 'Droit attribué', grant_removed: 'Droit retiré', asset_uploaded: 'Média déposé',
  asset_retried: 'Traitement relancé', asset_deleted: 'Média supprimé', access_denied: 'Accès refusé',
};

export function titleFromFilename(name) {
  const base = (name || '').replace(/\.[^./]+$/, '').replace(/[_]+/g, ' ').trim();
  return base || name || 'Sans titre';
}

export function pageInfo(total, limit, offset) {
  const pages = Math.max(1, Math.ceil(total / limit));
  const page = Math.min(pages, Math.floor(offset / limit) + 1);
  return { page, pages, hasPrev: page > 1, hasNext: page < pages };
}
