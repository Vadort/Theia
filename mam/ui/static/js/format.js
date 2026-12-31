// Formats et libellés uniformes (langue de l'interface : i18n.js). Fonctions pures.
import { LANG, LOCALE } from './i18n.js';

const nf = new Intl.NumberFormat(LOCALE, { maximumFractionDigits: 1 });
const dtf = new Intl.DateTimeFormat(LOCALE, { dateStyle: 'short', timeStyle: 'short' });

export function formatBytes(n) {
  if (n === null || n === undefined) return '—';
  const units = LANG === 'en' ? ['B', 'KB', 'MB', 'GB', 'TB'] : ['o', 'Ko', 'Mo', 'Go', 'To'];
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

/** Date de l'API : sans fuseau indiqué (base SQLite de démonstration), c'est de l'UTC. */
export function parseApiDate(iso) {
  if (!iso) return new Date(NaN);
  const s = String(iso);
  return new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(s) || !s.includes('T') ? s : `${s}Z`);
}

export function formatDate(iso) {
  if (!iso) return '—';
  const d = parseApiDate(iso);
  return Number.isNaN(d.getTime()) ? '—' : dtf.format(d);
}

export const STATUS_LABELS = {
  pending: 'En attente', processing: 'En cours', indexed: 'Indexé', failed: 'En échec',
  ready: 'Prêt', running: 'En action', succeeded: 'Réussi', cancelled: 'Abandonné', waiting: 'En attente', on_hold: 'En pause', joining: 'En attente des branches',
};
export const statusLabel = (s) => STATUS_LABELS[s] || s || '—';

export const KIND_LABELS = { thumbnail: 'Vignette', proxy: 'Proxy vidéo', pivot: 'Format pivot', waveform: 'Forme d’onde' };
export const MEDIA_TYPE_LABELS = { video: 'Vidéo', audio: 'Audio', image: 'Image', application: 'Document', text: 'Texte' };
const PROJECT_TYPES = { 'application/x-premiere-project': 'Premiere Pro', 'application/x-aftereffects-project': 'After Effects',
  'application/x-davinci-resolve-project': 'DaVinci Resolve' };
export const mediaTypeLabel = (mime) => PROJECT_TYPES[mime] || (mime === 'application/mxf' && 'Vidéo') || MEDIA_TYPE_LABELS[(mime || '').split('/')[0]] || 'Autre';

// Trois niveaux d'accès : Interdit (none), Lecture seule (reader), Modification (editor).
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
// Identifiant de connexion (mêmes règles que l'API, mam/auth.py) ; l'e-mail est facultatif et distinct.
export const USERNAME_HELP = '2 à 64 caractères : lettres sans accent, chiffres, . _ - @ ; commence par une lettre ou un chiffre. Pas besoin d’adresse e-mail.';
/** Message d'erreur pour un identifiant, ou null s'il est valide. */
export function usernameError(value) {
  const v = (value || '').trim().toLowerCase();
  if (!v) return 'Saisissez un identifiant.';
  if (v.length < 2 || v.length > 64) return 'Entre 2 et 64 caractères.';
  if (!/^[a-z0-9][a-z0-9._@-]*$/.test(v)) return 'Lettres sans accent, chiffres, . _ - @, en commençant par une lettre ou un chiffre.';
  return null;
}
export const isEmail = (value) => /^[^@\s]+@[^@\s]+\.[^@\s]+$/.test((value || '').trim());

export const SCOPE_LABELS = { read: 'Lire', upload: 'Déposer', edit: 'Modifier', delete: 'Supprimer', users: 'Gérer les utilisateurs' };
/** Permissions réservées aux administrateurs (proposées seulement à eux ; l'API le vérifie aussi). */
export const ADMIN_SCOPES = ['users'];

export const AUDIT_LABELS = {
  login: 'Connexion', login_failed: 'Connexion refusée', login_blocked: 'Connexion bloquée', login_unblocked: 'Connexion débloquée', logout: 'Déconnexion',
  session_revoked: 'Session révoquée', password_changed: 'Mot de passe modifié',
  password_change_failed: 'Changement de mot de passe refusé', user_created: 'Utilisateur créé', user_deleted: 'Utilisateur supprimé',
  user_updated: 'Utilisateur modifié', token_created: 'Token créé', token_revoked: 'Token révoqué',
  folder_created: 'Dossier créé', folder_renamed: 'Dossier renommé', folder_deleted: 'Dossier supprimé',
  grant_set: 'Droit attribué', grant_removed: 'Droit retiré', asset_uploaded: 'Média déposé',
  asset_retried: 'Traitement relancé', asset_deleted: 'Média supprimé', access_denied: 'Accès refusé', capabilities_changed: 'Droits (pages et actions) modifiés',
  db_backup_requested: 'Sauvegarde de la base demandée', db_backup_deleted: 'Sauvegarde de la base supprimée',
  db_restore_prepared: 'Restauration de la base préparée', db_restore_confirmed: 'Restauration de la base confirmée',
  db_restored: 'Base restaurée', db_previous_deleted: 'Ancienne base supprimée', media_check_requested: 'Contrôle d’un fichier demandé',
  login_directory_unavailable: 'Connexion impossible : annuaire injoignable', initial_admin_created: 'Premier administrateur créé',
  group_created: 'Groupe créé', group_updated: 'Groupe modifié', group_deleted: 'Groupe supprimé', group_member_added: 'Membre ajouté au groupe',
  group_member_removed: 'Membre retiré du groupe', group_grant_set: 'Accès d’un groupe attribué', group_grant_removed: 'Accès d’un groupe retiré',
  folder_moved: 'Dossier déplacé', asset_created: 'Média créé', asset_deposited: 'Média déposé sur un stockage', asset_renamed: 'Média renommé',
  asset_moved: 'Média déplacé', asset_downloaded: 'Original téléchargé', asset_fields_updated: 'Fiche modifiée',
  asset_metadata_updated: 'Métadonnées modifiées', asset_version_added: 'Nouvelle version ajoutée',
  asset_attachment_deleted: 'Fichier joint supprimé', asset_linked: 'Projet rattaché', asset_lut_added: 'LUT ajoutée', asset_unlinked: 'Lien retiré', asset_markers_cleared: 'Marqueurs effacés', asset_pivot_requested: 'Format pivot demandé',
  derivative_regenerated: 'Proxy ou vignette régénéré', asset_send_requested: 'Envoi demandé (Send to)', asset_send_retried: 'Envoi relancé',
  asset_send_forced_pivot: 'Envoi forcé avec le format pivot', send_deleted: 'Envoi retiré de la liste',
  send_report_downloaded: 'Rapport d’envoi téléchargé', subclip_created: 'Sous-clip créé', subclip_updated: 'Sous-clip modifié',
  subclip_deleted: 'Sous-clip supprimé', job_retried: 'Job relancé', job_deleted: 'Job supprimé', job_priority_changed: 'Priorité d’un job modifiée',
  workflow_script_tested: 'Script de workflow testé',
  workflow_created: 'Workflow créé', workflow_updated: 'Workflow modifié', workflow_deleted: 'Workflow supprimé',
  workflows_reordered: 'Ordre des workflows modifié', workflow_run_started: 'Workflow lancé', workflow_run_retried: 'Job de workflow relancé',
  workflow_run_cancelled: 'Job de workflow annulé', workflow_run_deleted: 'Job de workflow supprimé',
  workflow_runs_deleted: 'Jobs de workflow supprimés', workflow_step_decided: 'Validation donnée ou refusée',
  workflow_report_downloaded: 'Rapport de workflow téléchargé', workflow_webhook_triggered: 'Workflow déclenché par un webhook',
  workflow_hook_received: 'Rappel externe reçu', delivery_target_tested: 'Destination testée', ingest_source_created: 'Source d’ingest créée',
  ingest_source_updated: 'Source d’ingest modifiée', ingest_source_deleted: 'Source d’ingest supprimée',
  ingest_agent_added: 'Poste d’ingest ajouté', ingest_agent_connected: 'Poste d’ingest connecté', ingest_agent_killed: 'Connexion d’un poste d’ingest coupée',
  ingest_agent_removed: 'Poste d’ingest retiré', ingest_offload_started: 'Déchargement d’une carte commencé', ingest_offload_copied: 'Carte copiée et vérifiée',
  ingest_offload_sent: 'Clips d’une carte envoyés', ingest_offload_failed: 'Déchargement d’une carte en échec', ingest_offload_cancelled: 'Déchargement d’une carte annulé',
  ingest_source_restarted: 'Source d’ingest redémarrée', ingest_rec_started: 'Enregistrement démarré', ingest_rec_stopped: 'Enregistrement arrêté',
  ingest_recording_retried: 'Enregistrement relancé', ingest_schedule_created: 'Enregistrement planifié',
  ingest_schedule_updated: 'Planification modifiée', ingest_schedule_deleted: 'Planification supprimée',
  ingest_schedule_skipped: 'Occurrence planifiée ignorée', mxl_recording_started: 'Enregistrement MXL démarré',
  mxl_recording_stop_requested: 'Arrêt d’un enregistrement MXL demandé', mxl_domain_change_requested: 'Changement de domaine MXL demandé',
  mxl_domain_applied: 'Domaine MXL appliqué', mxl_domain_apply_failed: 'Domaine MXL non appliqué', storage_created: 'Stockage ajouté',
  storage_updated: 'Stockage modifié', storage_deleted: 'Stockage supprimé', storage_scan_requested: 'Scan d’un stockage demandé',
  settings_updated: 'Paramètres modifiés', asset_archive_requested: 'Archivage demandé', asset_restore_requested: 'Restauration demandée', asset_restore_part_requested: 'Restauration d’un extrait demandée',
  airlog_imported: 'Journal de diffusion lu', rundown_video_linked: 'Média associé à une vidéo attendue', rundown_video_removed: 'Vidéo attendue retirée', metadata_field_created: 'Champ de métadonnées créé',
  metadata_field_updated: 'Champ de métadonnées modifié', metadata_field_deleted: 'Champ de métadonnées supprimé',
  saved_search_created: 'Recherche enregistrée créée', saved_search_updated: 'Recherche enregistrée modifiée',
  saved_search_deleted: 'Recherche enregistrée supprimée', ldap_config_updated: 'Annuaire : réglages modifiés',
  ldap_test: 'Annuaire : test de connexion', ldap_sync_requested: 'Annuaire : synchronisation demandée', ldap_sync: 'Annuaire : synchronisation',
  ldap_user_created: 'Annuaire : compte créé', ldap_user_updated: 'Annuaire : compte modifié', ldap_user_disabled: 'Annuaire : compte désactivé',
  two_factor_enabled: 'Double authentification activée', two_factor_disabled: 'Double authentification désactivée',
  two_factor_recovery_renewed: 'Codes de secours renouvelés', two_factor_reset: 'Double authentification réinitialisée',
  loadtest_prepared: 'Test de charge préparé', loadtest_purged: 'Test de charge nettoyé',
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

/** Durée compacte façon horloge (0:03, 12:05, 1:02:03), pour les listes de médias. */
export function formatClock(seconds) {
  if (seconds === null || seconds === undefined || !Number.isFinite(Number(seconds))) return '—';
  const s = Math.round(Number(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = String(s % 60).padStart(2, '0');
  return h ? `${h}:${String(m).padStart(2, '0')}:${sec}` : `${m}:${sec}`;
}

const rtf = new Intl.RelativeTimeFormat(LOCALE, { numeric: 'auto' });
/** Date relative (« il y a 3 minutes »), pour le suivi en direct ; la date exacte reste en infobulle. */
export function formatRelative(iso, now = Date.now()) {
  if (!iso) return '—';
  const t = parseApiDate(iso).getTime();
  if (Number.isNaN(t)) return '—';
  const diff = Math.round((t - now) / 1000);
  const abs = Math.abs(diff);
  if (abs < 45) return 'à l’instant';
  if (abs < 3600) return rtf.format(Math.round(diff / 60), 'minute');
  if (abs < 86400) return rtf.format(Math.round(diff / 3600), 'hour');
  if (abs < 86400 * 7) return rtf.format(Math.round(diff / 86400), 'day');
  return formatDate(iso);
}

/** Durée courte (« 42 s », « 3 min 10 s », « 2 h 05 », « 3 j 4 h ») : temps passé dans une brique, durée moyenne d'un job… */
export function shortDuration(seconds) {
  if (seconds === null || seconds === undefined) return '—';
  const s = Math.round(seconds);
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min${s % 60 ? ` ${s % 60} s` : ''}`;
  if (s >= 172800) return `${Math.floor(s / 86400)} j ${Math.floor((s % 86400) / 3600)} h`;
  return `${Math.floor(s / 3600)} h ${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}`;
}

/** Temps écoulé depuis une date (« 4 min »), à écrire après « depuis » ; `formatRelative` donne « il y a 4 minutes ». Les
 *  secondes ne sont pas montrées au-delà d'une minute. */
export function formatElapsed(iso, now = Date.now()) {
  const t = parseApiDate(iso).getTime();
  if (Number.isNaN(t)) return '—';
  const s = Math.max(0, Math.round((now - t) / 1000));
  return shortDuration(s < 60 ? s : s - (s % 60));
}

/** Services essentiels (GET /ready) : Accueil et Activité. */
export const SERVICE_LABELS = { postgres: 'Base de données', redis: 'File de tâches', storage: 'Stockage des médias' };

export function progressLabel(run) {
  if (run.steps_left > 0) return `${run.steps_left} étape${run.steps_left > 1 ? 's' : ''} avant la fin`;
  const s = run.steps_done > 1 ? 's' : '';           // fini : l'issue (réussi, en échec, abandonné) est dans l'état affiché à côté
  return ['failed', 'cancelled'].includes(run.status) ? `arrêté après ${run.steps_done} étape${s}` : `${run.steps_done} étape${s} faite${s}`;
}

/** « il y a 8 s », « il y a 3 min », « jamais » (secondes écoulées, ou null). */
export function formatAgo(seconds) {
  if (seconds === null || seconds === undefined) return 'jamais';
  if (seconds < 60) return `il y a ${Math.round(seconds)} s`;
  if (seconds < 3600) return `il y a ${Math.round(seconds / 60)} min`;
  return `il y a ${Math.round(seconds / 3600)} h`;
}
