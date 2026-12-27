// Stockage : partages SMB et exports NFS (administrateurs). Liste à gauche (connexion, espace), stockage choisi à droite
// (connexion, droits, nœuds, indexation avec progression, surveillance), parcours guidé « Ajouter un stockage » en trois étapes
// (type, connexion avec test avant d'enregistrer, utilisation), indexation lancée / mise en pause / reprise,
// parcours des fichiers, surveillance (watch folder) activable par stockage avec son état. Le mot de passe SMB
// n'est jamais réaffiché. L'API revérifie tout.
import { announce, busy, confirmDialog, errorState, formMessage, h, loadingState, markInvalid, menuAnchor, openContextMenu, pageHeader, replace, stateBox, typedConfirmDialog } from '../dom.js';
import { formatBytes, formatDate } from '../format.js';
import { folderPath } from '../perm.js';
import { icon } from '../icons.js';
import { LOCALE } from '../i18n.js';

// État de la connexion (montage) tel que vu par l'utilisateur.
export const STORAGE_STATES = {
  mounted: ['Connecté', 'ok'], unmounted: ['Connexion en cours…', 'processing'], error: ['Erreur de connexion', 'failed'],
  offline: ['Service de montage injoignable', 'warn'], disabled: ['Déconnecté', 'pending'],
};
export const SCAN_STATES = {
  pending: ['En attente', 'pending'], running: ['En cours', 'processing'], completed: ['Terminée', 'ready'],
  failed: ['En échec', 'failed'], cancelled: ['Interrompue', 'warn'], paused: ['En pause', 'warn'], never: ['Jamais indexé', 'pending'],
};
export const PROTOCOLS = {
  smb: { label: 'SMB', title: 'Partage SMB', hint: 'Partage Windows ou NAS (Synology, QNAP, serveur de fichiers…)' },
  nfs: { label: 'NFS', title: 'Export NFS', hint: 'Export Linux ou NAS, accès autorisé selon l’adresse du serveur Theia' },
};
const VERSIONS = { smb: [['3.1.1', 'SMB 3.1.1 (recommandé)'], ['3.0', 'SMB 3.0'], ['2.1', 'SMB 2.1 (anciens NAS)']],
  nfs: [['4.2', 'NFS 4.2 (recommandé)'], ['4.1', 'NFS 4.1'], ['4', 'NFS 4.0'], ['3', 'NFS 3 (anciens serveurs)']] };
const INTERVALS = [[0, 'Manuelle (bouton « Indexer maintenant »)'], [15, 'Toutes les 15 minutes'], [60, 'Toutes les heures'],
  [360, 'Toutes les 6 heures'], [1440, 'Une fois par jour']];
// Surveillance (watch folder) : état calculé par l'API (mam.api.storage_routes._watch).
export const WATCH_STATES = {
  off: ['Désactivée', 'pending'], active: ['Active', 'ok'], scanning: ['Scan en cours', 'processing'],
  paused: ['En pause', 'warn'], interrupted: ['Interrompue', 'failed'],
};
const WATCH_INTERVALS = [[60, 'Toutes les minutes'], [120, 'Toutes les 2 minutes (recommandé)'], [300, 'Toutes les 5 minutes'],
  [900, 'Toutes les 15 minutes'], [1800, 'Toutes les 30 minutes']];
const badge = (map, key) => { const [label, cls] = map[key] || [key, 'pending']; return h('span', { class: `badge badge-${cls}` }, label); };
const plural = (n, one, many = `${one}s`) => `${n.toLocaleString(LOCALE)} ${n > 1 ? many : one}`;

/** Adresse lisible d'un stockage : //serveur/partage (SMB) ou serveur:/export (NFS). */
export function storageAddress(protocol, host, share) {
  const h_ = (host || '').trim() || 'serveur';
  const s = (share || '').trim().replace(/^[/\\]+|[/\\]+$/g, '');
  return protocol === 'smb' ? `//${h_}/${s || 'partage'}` : `${h_}:/${s || 'export'}`;
}

/** État de connexion affiché (un stockage désactivé est « Déconnecté », quel que soit le dernier état connu). */
export const connectionState = (st) => (st.enabled ? st.state : 'disabled');

/** État d'indexation affiché : scan en cours/en attente, pause, sinon résultat du dernier scan. */
export function indexState(st) {
  const scan = st.last_scan;
  if (scan && (scan.status === 'pending' || scan.status === 'running')) return scan.status;
  if (st.scan_paused) return 'paused';
  return scan ? scan.status : 'never';
}

/** Actions d'indexation proposées, sans ambiguïté : une action principale selon l'état. */
export function indexActions(st) {
  const state = indexState(st);
  const connected = st.enabled && st.state === 'mounted';
  if (state === 'pending' || state === 'running') return [{ id: 'pause', label: 'Mettre en pause l’indexation' }];
  if (state === 'paused') return [{ id: 'resume', label: 'Reprendre l’indexation', disabled: !connected }];
  const retry = state === 'failed' || state === 'cancelled';
  return [{ id: 'scan', label: retry ? 'Relancer l’indexation' : 'Indexer maintenant', disabled: !connected },
    ...(st.scan_interval_minutes ? [{ id: 'pause', label: 'Mettre en pause l’indexation automatique' }] : [])];
}

/** Intervalle lisible : « 2 min », « 1 h 30 min », « 45 s ». */
export function intervalText(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  if (s < 60) return `${s} s`;
  const h = Math.floor(s / 3600);
  const m = Math.round((s % 3600) / 60);
  return h ? `${h} h${m ? ` ${m} min` : ''}` : `${m} min`;
}

/** Détails de la surveillance : fréquence, fichiers en attente de fin de copie, fichiers illisibles. */
export function watchDetails(st) {
  const w = st.watch;
  if (!w || w.state === 'off') return [];
  const out = [`Scan toutes les ${intervalText(w.interval_seconds)}`];
  if (w.pending_files) out.push(`${plural(w.pending_files, 'fichier en attente', 'fichiers en attente')} de fin de copie (indexé${w.pending_files > 1 ? 's' : ''} dès que taille et date ne changent plus)`);
  if (w.unreadable?.length) out.push(`${plural(w.unreadable.length, 'fichier illisible', 'fichiers illisibles')} (droits du partage ou verrou d’écriture)`);
  return out;
}

/** Part occupée d'un stockage : { percent, level } (level : ok, warn dès 80 %, full dès 90 %), ou null si l'espace est inconnu. */
export function spaceUse(st) {
  if (!st.total_bytes || st.free_bytes === null || st.free_bytes === undefined) return null;
  const percent = Math.min(100, Math.max(0, Math.round((1 - st.free_bytes / st.total_bytes) * 100)));
  return { percent, level: percent >= 90 ? 'full' : percent >= 80 ? 'warn' : 'ok' };
}

/** Stockage affiché : celui choisi s'il existe encore, sinon le premier en erreur, sinon le premier. */
export function pickStorage(items, id) {
  return items.find((s) => s.id === id) || items.find((s) => ['error', 'offline'].includes(connectionState(s))) || items[0] || null;
}

/** Résumé lisible d'un scan. */
export function scanSummary(scan) {
  if (!scan) return 'Jamais indexé';
  if (scan.status === 'pending') return 'Indexation en attente…';
  if (scan.status === 'running') {
    return scan.files_seen ? `Indexation en cours : ${plural(scan.files_seen, 'fichier média examiné', 'fichiers média examinés')}${scan.added ? `, ${plural(scan.added, 'ajouté')}` : ''}…`
      : 'Indexation en cours…';
  }
  if (scan.status === 'failed') return `Échec : ${scan.error || 'erreur inconnue'}`;
  const parts = [`${scan.files_seen} fichier${scan.files_seen > 1 ? 's' : ''} média vu${scan.files_seen > 1 ? 's' : ''}`];
  if (scan.added) parts.push(`${scan.added} ajouté${scan.added > 1 ? 's' : ''}`);
  if (scan.updated) parts.push(`${scan.updated} modifié${scan.updated > 1 ? 's' : ''}`);
  if (scan.missing) parts.push(`${scan.missing} absent${scan.missing > 1 ? 's' : ''}`);
  if (scan.restored) parts.push(`${scan.restored} retrouvé${scan.restored > 1 ? 's' : ''}`);
  if (scan.pending) parts.push(`${scan.pending} en attente de fin de copie`);
  if (scan.skipped) parts.push(`${scan.skipped} ignoré${scan.skipped > 1 ? 's' : ''} (illisible, chemin trop long…)`);
  if (scan.status === 'cancelled') parts.unshift('Interrompue (pause)');
  return parts.join(' · ');
}

/** Contrôles de saisie (l'API refait tous les contrôles). `account` : accès par compte (SMB). */
export function validateStorage(v, { creating, account = Boolean((v.username || '').trim()), keepPassword = !creating }) {
  const e = {};
  if (!v.name.trim()) e.name = 'Saisissez un nom, par exemple « NAS rédaction ».';
  if (!v.host.trim()) e.host = 'Saisissez l’adresse IP ou le nom du serveur, par exemple 192.168.1.20 ou nas.local.';
  else if (/[\s,=/\\]/.test(v.host.trim())) e.host = 'Adresse sans espace, virgule, « = » ni barre oblique (ex. nas.local).';
  if (v.protocol === 'smb') {
    if (!/^[A-Za-z0-9][A-Za-z0-9 _.$-]{0,79}$/.test(v.share.trim().replace(/^[/\\]+|[/\\]+$/g, ''))) e.share = 'Nom du partage seul, sans le serveur (ex. « videos »).';
    if (account) {
      if (!v.username.trim()) e.username = 'Saisissez l’identifiant du compte, ou choisissez l’accès invité.';
      else if (!/^[A-Za-z0-9][A-Za-z0-9 _.@-]{0,63}$/.test(v.username.trim())) e.username = 'Identifiant invalide (lettres, chiffres, _ . @ -).';
      if (!v.password && !keepPassword) e.password = 'Saisissez le mot de passe du compte.';
    }
  } else if (!/^\/[A-Za-z0-9 _./-]{0,254}$/.test(v.share.trim()) || /(^|\/)\.\.(\/|$)/.test(v.share)) {
    e.share = 'Chemin d’export absolu, commençant par « / » (ex. « /exports/videos »).';
  }
  if (!v.folder_id) e.folder_id = 'Choisissez le dossier de la médiathèque où classer les médias trouvés.';
  const n = Number(v.scan_interval_minutes);
  if (!Number.isInteger(n) || n < 0 || n > 10080) e.scan_interval_minutes = 'Entre 0 (manuelle) et 10 080 minutes (une semaine).';
  return e;
}

// Modes d'utilisation d'un stockage (formulaire) : lecture seule, écriture (ingest), playout (étiquette ply).
export const MODES = [
  ['ro', 'Lecture seule — indexer les médias présents (recommandé)'],
  ['rw', 'Lecture et écriture — un ingest peut y enregistrer'],
  ['ply', 'Playout (étiquette ply) — destination de « Send to », jamais indexé ni surveillé'],
];

const ACCESS_LABELS = { rw: 'lecture et écriture', ro: 'lecture seule', wo: 'écriture sans lecture', none: 'aucun accès' };

/** Droits réellement constatés par le service de montage (fonction pure, testée). */
export function accessText(st) {
  if (!st.access) return 'non confirmés (stockage non monté ou vérification en attente)';
  const when = st.access_checked_at ? ` · vérifiés le ${formatDate(st.access_checked_at)}` : '';
  const ingest = st.ingest_target ? ' · peut recevoir un ingest'
    : (st.ingest_problem && !st.read_only && !st.playout ? ` · ingest impossible : ${st.ingest_problem}` : '');
  return `${ACCESS_LABELS[st.access] || st.access}${when}${ingest}`;
}

const NODE_ROLES = { app: 'API, indexation', media: 'FFmpeg', ingest: 'ingest' };
const NODE_STATES = { mounted: 'monté', error: 'erreur', unmounted: 'non monté', offline: 'sans nouvelles' };

/** État par nœud (Swarm à plusieurs nœuds) : une ligne par service de montage (fonction pure, testée). */
export function nodeLines(st) {
  return (st.nodes || []).map((n) => {
    const roles = (n.role || '').split(',').map((r) => NODE_ROLES[r]).filter(Boolean).join(', ');
    const rights = n.state === 'mounted' ? ` · ${ACCESS_LABELS[n.access] || 'droits non confirmés'}` : '';
    const why = n.state !== 'mounted' && n.state_message ? ` — ${n.state_message}` : '';
    return { node: n.node, ok: n.state === 'mounted',
      text: `${n.node}${roles ? ` (${roles})` : ''} : ${NODE_STATES[n.state] || n.state}${rights}${why}` };
  });
}

/** Conséquences affichées avant de supprimer un stockage (fonction pure, testée) ; en tête, l'avertissement s'il contient des archives. */
export function deleteConsequences(st) {
  const out = [];
  if (st.archives) {
    out.push(`ATTENTION : ce stockage contient ${plural(st.archives, 'original archivé', 'originaux archivés')}. Une fois le stockage supprimé, « Restaurer » ne pourra plus les faire revenir. Pour les garder dans Theia, restaurez-les d’abord.`);
  }
  if (st.playout) out.push('Stockage de playout : l’historique des envois « Send to » vers ce stockage est effacé.');
  else if (st.assets) out.push(`${plural(st.assets, 'média indexé depuis ce stockage est retiré', 'médias indexés depuis ce stockage sont retirés')} de Theia (fiches, vignettes, proxys, pivots, métadonnées).`);
  else out.push('Aucun média n’est indexé depuis ce stockage.');
  out.push('Aucun fichier n’est supprimé sur le serveur SMB/NFS : les originaux restent sur le partage.');
  out.push('Les identifiants enregistrés pour ce stockage sont effacés.');
  return out;
}

/** Mode d'un stockage existant (fonction pure, testée). */
export function storageMode(st) {
  if (!st) return 'ro';
  if (st.playout || st.tags?.includes('ply')) return 'ply';
  return st.read_only ? 'ro' : 'rw';
}

/** Étiquettes à enregistrer : celles déjà présentes, avec ou sans « ply » (fonction pure, testée). */
export function storageTags(current, ply) {
  const tags = (current || []).filter((t) => t !== 'ply');
  return ply ? [...tags, 'ply'] : tags;
}

/** Texte du résultat d'un test de connexion. */
export function testResultText(r) {
  if (!r.ok) return `Connexion impossible : ${r.message}`;
  const parts = ['Connexion réussie'];
  if (r.entries !== null && r.entries !== undefined) parts.push(`${plural(r.entries, 'élément')} à la racine`);
  if (r.total_bytes) parts.push(`${formatBytes(r.free_bytes)} libres sur ${formatBytes(r.total_bytes)}`);
  if (r.writable) parts.push('écriture vérifiée');
  return parts.join(' · ');
}

export async function render({ api, state, params, main, signal }) {
  const msg = h('div', { 'aria-live': 'polite' });
  const formHost = h('div');
  const live = h('div');
  let timer = null;
  let focusKey = null;
  let formOpen = false;
  let selected = params.browse || sessionStorage.getItem('mam.storage.selected');
  let shown = null;              // dernière réponse de l'API
  const folderLabel = (id) => folderPath(state.folders, id).map((f) => f.name).join(' › ') || 'Dossier inaccessible';
  const sortedFolders = () => [...state.folders].map((f) => ({ f, label: folderLabel(f.id) })).sort((a, b) => a.label.localeCompare(b.label, 'fr'));
  const closeForm = (focus = 'new-storage') => { formOpen = false; replace(formHost); document.getElementById(focus)?.focus(); };

  // --- Parcours guidé : ajouter / modifier un stockage ---------------------------------------------------
  const openForm = (st = null) => {
    formOpen = true;
    const creating = !st;
    const id = (n) => `sto-${n}`;
    const req = (text) => [text, h('span', { class: 'req', 'aria-hidden': 'true' }, ' *'), h('span', { class: 'visually-hidden' }, ' (obligatoire)')];
    const fld = (label, control, help, { required = false } = {}) => {
      if (help) control.setAttribute('aria-describedby', `${control.id}-help`);
      if (required) control.setAttribute('aria-required', 'true');
      return h('div', { class: 'field' }, h('label', { for: control.id }, required ? req(label) : label), control,
        help ? h('p', { class: 'help', id: `${control.id}-help` }, help) : null);
    };
    const input = (n, attrs) => h('input', { id: id(n), name: n, autocomplete: 'off', ...attrs });

    // Étape 1 : type de stockage
    let protocol = st?.protocol ?? 'smb';
    const protoChoice = h('fieldset', { class: 'choice-cards', id: id('protocol') },
      h('legend', { class: 'visually-hidden' }, 'Type de stockage'),
      Object.entries(PROTOCOLS).map(([key, p]) => h('label', { class: 'choice-card' },
        h('input', { type: 'radio', name: 'sto-protocol', value: key, checked: key === protocol, disabled: !creating,
          onchange: () => { protocol = key; sync(); } }),
        h('span', { class: 'choice-title' }, p.title), h('span', { class: 'choice-hint' }, p.hint))));

    // Étape 2 : connexion
    const host = input('host', { type: 'text', maxlength: '253', value: st?.host ?? '', placeholder: '192.168.1.20 ou nas.local' });
    const share = input('share', { type: 'text', maxlength: '255', value: st?.share ?? '' });
    const shareLabel = h('label', { for: share.id });
    const shareHelp = h('p', { class: 'help', id: `${share.id}-help` });
    share.setAttribute('aria-describedby', shareHelp.id);
    share.setAttribute('aria-required', 'true');
    const shareField = h('div', { class: 'field' }, shareLabel, share, shareHelp);
    const version = h('select', { id: id('version') });
    const account = st?.options?.username ? 'account' : 'guest';
    const accessChoice = h('fieldset', { class: 'inline-choice' }, h('legend', {}, 'Accès au partage'),
      [['guest', 'Invité (sans identifiant)'], ['account', 'Compte utilisateur']].map(([v, l]) => h('label', {},
        h('input', { type: 'radio', name: 'sto-access', value: v, id: id(`access-${v}`), checked: v === account, onchange: () => sync() }), ` ${l}`)));
    const username = input('username', { type: 'text', maxlength: '64', value: st?.options?.username ?? '', placeholder: 'mam-lecture' });
    const domain = input('domain', { type: 'text', maxlength: '63', value: st?.options?.domain ?? '', placeholder: 'REDACTION' });
    const password = input('password', { type: 'password', maxlength: '256', autocomplete: 'new-password' });
    let replacingPassword = creating || !st?.credentials_set;
    const passwordSlot = h('div');
    const drawPassword = () => {
      if (replacingPassword) {
        replace(passwordSlot, fld('Mot de passe', password, creating || !st?.credentials_set
          ? 'Transmis au seul service de montage : jamais enregistré en base, jamais réaffiché.'
          : 'Nouveau mot de passe (l’ancien est remplacé à l’enregistrement).', { required: true }));
      } else {
        replace(passwordSlot, h('div', { class: 'field' }, h('span', { class: 'field-label' }, 'Mot de passe'),
          h('p', { class: 'secret-set' }, icon('lock', { size: 15 }), ' Enregistré — masqué ',
            h('button', { type: 'button', class: 'btn btn-small', id: id('replace-password'),
              onclick: () => { replacingPassword = true; drawPassword(); password.focus(); } }, 'Remplacer le mot de passe'))));
      }
    };
    drawPassword();
    const smbAccount = h('div', { class: 'form-grid' }, fld('Identifiant', username, 'Compte dédié en lecture seule recommandé.', { required: true }),
      fld('Domaine (facultatif)', domain, 'Seulement pour un compte de domaine Windows.'), passwordSlot);
    const smbBlock = h('div', {}, accessChoice, smbAccount);
    const address = h('p', { class: 'address-preview', 'aria-live': 'polite' });
    const testBtn = h('button', { type: 'button', class: 'btn requires-online', id: id('test') }, icon('check', { size: 15 }), 'Tester la connexion');
    const testResult = h('div', { class: 'test-result', 'aria-live': 'polite' });

    // Étape 3 : utilisation
    const name = input('name', { type: 'text', maxlength: '100', value: st?.name ?? '', placeholder: 'NAS rédaction' });
    const folder = h('select', { id: id('folder_id') }, h('option', { value: '' }, '— Choisir un dossier —'),
      sortedFolders().map(({ f, label }) => h('option', { value: f.id, selected: st?.folder_id === f.id }, label)));
    const current = st?.scan_interval_minutes ?? 60;
    const interval = h('select', { id: id('scan_interval_minutes') },
      [...INTERVALS, ...(INTERVALS.some(([m]) => m === current) ? [] : [[current, `Toutes les ${current} minutes`]])]
        .map(([m, l]) => h('option', { value: String(m), selected: m === current }, l)));
    const mode = storageMode(st);
    const modeChoice = h('fieldset', { class: 'inline-choice' }, h('legend', {}, 'Utilisation'),
      MODES.map(([v, l]) => h('label', {}, h('input', { type: 'radio', name: 'sto-mode', value: v, id: id(`mode-${v}`), checked: v === mode }), ` ${l}`)));
    const enabled = h('input', { type: 'checkbox', id: id('enabled'), checked: st ? st.enabled : true });
    const watch = h('input', { type: 'checkbox', id: id('watch_enabled'), checked: Boolean(st?.watch_enabled), 'aria-describedby': id('watch-help') });
    const archived = h('input', { type: 'checkbox', id: id('archived'), checked: Boolean(st?.archived), 'aria-describedby': id('archived-help') });
    const curWatch = st?.watch_interval_seconds ?? 120;
    const watchInterval = h('select', { id: id('watch_interval_seconds') },
      [...WATCH_INTERVALS, ...(WATCH_INTERVALS.some(([v]) => v === curWatch) ? [] : [[curWatch, `Toutes les ${intervalText(curWatch)}`]])]
        .map(([v, l]) => h('option', { value: String(v), selected: v === curWatch }, l)));

    // Playout (ply) : ni indexation ni surveillance ; le dossier définit qui peut envoyer vers ce stockage.
    const folderField = fld('Dossier de la médiathèque', folder, 'Les médias trouvés y sont classés ; les droits de ce dossier s’appliquent.', { required: true });
    const intervalField = fld('Indexation automatique', interval, 'Détecte régulièrement les fichiers ajoutés, modifiés ou supprimés hors de Theia.');
    const plyHelp = h('p', { class: 'notice', id: id('ply-help') }, 'Stockage de playout : destination de « Send to » depuis la fiche d’un média. ',
      'Theia y écrit les fichiers envoyés, mais ne l’indexe jamais et ne le surveille jamais. ',
      'Les personnes autorisées à déposer dans le dossier choisi peuvent envoyer vers ce stockage.');
    const watchFields = h('div', { class: 'field' },
      h('div', { class: 'field field-check' }, watch, h('label', { for: watch.id }, 'Surveiller ce stockage (watch folder)')),
      h('p', { class: 'help', id: id('watch-help') }, 'Indexe les médias déjà présents, puis chaque nouveau fichier ou fichier modifié, une fois sa copie terminée. Les fichiers du partage ne sont jamais modifiés.'),
      h('div', { class: 'form-grid' }, fld('Fréquence de surveillance', watchInterval, 'Un scan léger du partage ; un intervalle court augmente la charge sur le serveur de fichiers.')));
    const archivedFields = h('div', { class: 'field' },
      h('div', { class: 'field field-check' }, archived, h('label', { for: archived.id }, 'Médias déjà archivés')),
      h('p', { class: 'help', id: id('archived-help') }, 'Pour reprendre une archive existante : les médias trouvés ici apparaissent comme archivés et l’original ne bouge pas. « Restaurer » le copie dans Theia.',
        creating ? '' : ' Les médias déjà indexés ne changent pas.'));
    const syncMode = () => {
      const ply = form.querySelector('input[name="sto-mode"]:checked')?.value === 'ply';
      plyHelp.hidden = !ply;
      watchFields.hidden = ply;
      archivedFields.hidden = ply;
      intervalField.hidden = ply;
      folderField.querySelector('label').firstChild.textContent = ply ? 'Dossier des droits d’envoi' : 'Dossier de la médiathèque';
      folderField.querySelector('.help').textContent = ply ? 'Droit de dépôt dans ce dossier requis pour envoyer vers ce stockage (aucun média n’y est classé).'
        : 'Les médias trouvés y sont classés ; les droits de ce dossier s’appliquent.';
    };
    modeChoice.addEventListener('change', syncMode);

    const sync = () => {
      const smb = protocol === 'smb';
      replace(shareLabel, ...req(smb ? 'Nom du partage' : 'Chemin d’export'));
      share.placeholder = smb ? 'videos' : '/exports/videos';
      shareHelp.textContent = smb ? 'Le nom du partage seul, sans le serveur. Exemple : videos.'
        : 'Chemin absolu sur le serveur NFS. Exemple : /exports/videos. Le serveur doit autoriser l’adresse du serveur Theia ; fichiers lisibles par l’utilisateur 10001 (ou par tous).';
      smbBlock.hidden = !smb;
      smbAccount.hidden = !smb || form.querySelector('input[name="sto-access"]:checked')?.value !== 'account';
      const cur = version.value || st?.options?.version;
      replace(version, VERSIONS[protocol].map(([v, l]) => h('option', { value: v, selected: v === cur }, l)));
      replace(address, 'Adresse : ', h('span', { class: 'mono' }, storageAddress(protocol, host.value, share.value)));
    };

    const formMsg = h('div', { 'aria-live': 'polite' });
    const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, creating ? 'Enregistrer et connecter' : 'Enregistrer les modifications');
    const step = (n, title, ...content) => h('section', { class: 'wizard-step', 'aria-labelledby': `sto-step-${n}` },
      h('h3', { id: `sto-step-${n}` }, h('span', { class: 'step-num', 'aria-hidden': 'true' }, String(n)), title), ...content);
    const form = h('form', { class: 'card ingest-form wizard', novalidate: true, 'aria-labelledby': 'h-sto-form' },
      h('h2', { id: 'h-sto-form' }, creating ? 'Ajouter un stockage' : `Modifier « ${st.name} »`),
      h('p', { class: 'help' }, 'Les champs marqués ', h('span', { class: 'req' }, '*'), ' sont obligatoires. Testez la connexion avant d’enregistrer.'),
      formMsg,
      step(1, 'Type de stockage', protoChoice, creating ? null : h('p', { class: 'help' }, 'Pour changer de type, ajoutez un autre stockage.')),
      step(2, 'Connexion', h('div', { class: 'form-grid' }, fld('Serveur', host, 'Adresse IP ou nom du serveur. Exemple : 192.168.1.20 ou nas.local.', { required: true }),
        shareField, fld('Version du protocole', version, 'Laisser la valeur recommandée, sauf ancien serveur.')),
      smbBlock, address, h('div', { class: 'actions' }, testBtn), testResult),
      step(3, 'Utilisation', h('div', { class: 'form-grid' },
        fld('Nom affiché', name, 'Ex. « NAS rédaction » ou « Archives JT ».', { required: true }),
        folderField,
        intervalField),
      modeChoice,
      plyHelp,
      archivedFields,
      watchFields,
      h('div', { class: 'field field-check' }, enabled, h('label', { for: enabled.id }, 'Connecter le stockage dès l’enregistrement'))),
      h('div', { class: 'actions' }, submit, h('button', { type: 'button', class: 'btn', onclick: () => closeForm(st ? `edit-${st.id}` : 'new-storage') }, 'Annuler')));
    const inputs = { name, host, share, username, domain, password, folder_id: folder, scan_interval_minutes: interval, version,
      'options.version': version, 'options.username': username, 'options.domain': domain, read_only: modeChoice };
    host.addEventListener('input', sync);
    share.addEventListener('input', sync);
    const clearErrors = () => {
      formMessage(formMsg, 'ok', '');
      form.querySelectorAll('.field-error').forEach((x) => x.remove());
      form.querySelectorAll('[aria-invalid]').forEach((x) => x.removeAttribute('aria-invalid'));
    };
    const show = (errors, prefix) => {
      if (errors.password && !replacingPassword) { replacingPassword = true; drawPassword(); }   // serveur modifié : à ressaisir
      for (const [f, t] of Object.entries(errors)) { if (inputs[f]) markInvalid(inputs[f], t); }
      const n = Object.keys(errors).length;
      formMessage(formMsg, 'error', `${prefix} : ${n} erreur${n > 1 ? 's' : ''} à corriger (signalée${n > 1 ? 's' : ''} sous chaque champ).`);
      form.querySelector('[aria-invalid="true"]')?.focus();
    };
    const values = () => {
      const isAccount = protocol === 'smb' && form.querySelector('input[name="sto-access"]:checked')?.value === 'account';
      return { isAccount, name: name.value, protocol, host: host.value, share: share.value, username: isAccount ? username.value : '',
        password: replacingPassword ? password.value : '', folder_id: folder.value, scan_interval_minutes: interval.value,
        mode: form.querySelector('input[name="sto-mode"]:checked')?.value || 'ro',
        readOnly: form.querySelector('input[name="sto-mode"]:checked')?.value === 'ro' || !form.querySelector('input[name="sto-mode"]:checked') };
    };
    const connection = (v) => {
      const options = { version: version.value };
      if (v.isAccount) {
        options.username = v.username.trim();
        if (domain.value.trim()) options.domain = domain.value.trim();
      }
      return { host: v.host.trim(), share: v.share.trim(), options, read_only: v.readOnly };
    };
    testBtn.addEventListener('click', async () => {
      clearErrors();
      const v = values();
      const errors = Object.fromEntries(Object.entries(validateStorage({ ...v, name: v.name || 'x', folder_id: v.folder_id || 'x' },
        { creating, account: v.isAccount, keepPassword: !replacingPassword })).filter(([k]) => !['name', 'folder_id'].includes(k)));
      if (Object.keys(errors).length) { show(errors, 'Test impossible'); return; }
      const body = { protocol, ...connection(v) };
      if (v.password) body.password = v.password;
      if (st) body.storage_id = st.id;
      busy(testBtn, true, 'Test en cours (jusqu’à 40 s)…');
      replace(testResult, h('p', { class: 'help' }, 'Montage temporaire du partage, lecture', v.readOnly ? '' : ' et écriture', '…'));
      try {
        const r = await api.testStorage(body);
        replace(testResult, h('p', { class: `form-msg form-msg-${r.ok ? 'ok' : 'error'}`, role: r.ok ? 'status' : 'alert' }, testResultText(r)));
        if (!r.ok && r.field && inputs[r.field]) markInvalid(inputs[r.field], r.message);
        announce(testResultText(r));
      } catch (err) {
        if (err.fields) show(err.fields, 'Test refusé');
        replace(testResult, h('p', { class: 'form-msg form-msg-error', role: 'alert' }, `Test impossible : ${err.message}`));
      }
      busy(testBtn, false);
    });
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      clearErrors();
      const v = values();
      const errors = validateStorage(v, { creating, account: v.isAccount, keepPassword: !replacingPassword });
      if (Object.keys(errors).length) { show(errors, 'Stockage non enregistré'); return; }
      const ply = v.mode === 'ply';
      const body = { name: v.name.trim(), ...connection(v), enabled: enabled.checked, folder_id: v.folder_id,
        scan_interval_minutes: ply ? 0 : Number(v.scan_interval_minutes), watch_enabled: ply ? false : watch.checked, archived: ply ? false : archived.checked,
        watch_interval_seconds: Number(watchInterval.value), tags: storageTags(st?.tags, ply) };
      if (v.password) body.password = v.password;
      busy(submit, true, 'Enregistrement…');
      try {
        const saved = creating ? await api.createStorage({ ...body, protocol }) : await api.updateStorage(st.id, body);
        password.value = '';
        formOpen = false;
        replace(formHost);
        const text = creating ? `Stockage « ${saved.name} » créé : connexion en cours (quelques secondes).` : `Stockage « ${saved.name} » enregistré.`;
        formMessage(msg, 'ok', text);
        announce(text);
        selected = saved.id;
        focusKey = `browse-${saved.id}`;
        await load({ quiet: true });
      } catch (err) {
        busy(submit, false);
        if (err.fields) show(err.fields, 'Stockage refusé par le serveur');
        else formMessage(formMsg, 'error', `Stockage non enregistré : ${err.message}`);
      }
    });
    replace(formHost, form);
    sync();
    syncMode();
    (creating ? form.querySelector('input[name="sto-protocol"]:checked') : host)?.focus();
  };

  // --- Parcours des fichiers ---------------------------------------------------------------------------
  const browser = async (st, path) => {
    formOpen = true;
    const box = h('section', { class: 'card', 'aria-labelledby': 'h-browse' }, h('h2', { id: 'h-browse' }, `Parcourir « ${st.name} »`), loadingState('Lecture du stockage…'));
    replace(formHost, box);
    let data;
    try { data = await api.browseStorage(st.id, path, signal); } catch (err) {
      if (signal.aborted) return;
      replace(box, h('h2', { id: 'h-browse' }, `Parcourir « ${st.name} »`), errorState(err, { onRetry: () => browser(st, path), what: 'le contenu du stockage' }));
      return;
    }
    const parts = data.path ? data.path.split('/') : [];
    const crumbs = h('nav', { class: 'breadcrumb', 'aria-label': 'Emplacement sur le stockage' }, h('ol', {},
      h('li', {}, h('a', { href: '#', onclick: (e) => { e.preventDefault(); browser(st, ''); } }, st.name)),
      parts.map((p, i) => h('li', {}, i === parts.length - 1 ? h('span', { 'aria-current': 'location' }, p)
        : h('a', { href: '#', onclick: (e) => { e.preventDefault(); browser(st, parts.slice(0, i + 1).join('/')); } }, p)))));
    const rows = data.entries.map((e) => h('tr', {},
      h('td', {}, e.type === 'dir'
        ? h('a', { href: '#', class: 'dir-link', onclick: (ev) => { ev.preventDefault(); browser(st, e.path); } }, icon('folder', { size: 15 }), ` ${e.name}`)
        : e.name),
      h('td', {}, e.type === 'dir' ? 'Dossier' : e.media ? 'Média' : 'Autre fichier'),
      h('td', {}, e.type === 'file' ? formatBytes(e.size) : '—'),
      h('td', {}, e.modified ? formatDate(new Date(e.modified * 1000).toISOString()) : '—'),
      h('td', {}, e.asset_id ? h('a', { href: `#/assets/${e.asset_id}` }, e.missing ? 'Média (marqué absent)' : 'Ouvrir le média')
        : e.media ? h('span', { class: 'help' }, 'Pas encore indexé') : '—')));
    replace(box, h('h2', { id: 'h-browse' }, `Parcourir « ${st.name} »`), crumbs,
      data.entries.length ? h('div', { class: 'table-wrap' }, h('table', {},
        h('caption', {}, `${data.entries.length} élément${data.entries.length > 1 ? 's' : ''}${data.truncated ? ' (500 premiers seulement)' : ''}`),
        h('thead', {}, h('tr', {}, ['Nom', 'Type', 'Taille', 'Modifié le', 'Dans Theia'].map((c) => h('th', { scope: 'col' }, c)))),
        h('tbody', {}, rows))) : stateBox({ kind: 'empty', title: 'Dossier vide' }),
      h('div', { class: 'actions' }, h('button', { type: 'button', class: 'btn', onclick: () => closeForm(`browse-${st.id}`) }, 'Fermer')));
    (box.querySelector('.dir-link') || box.querySelector('a'))?.focus();
  };

  // --- Actions -----------------------------------------------------------------------------------------
  const run = async (button, label, fn, key) => {
    busy(button, true, label);
    try { await fn(); } catch (err) { formMessage(msg, 'error', err.message); }
    focusKey = key;
    await load({ quiet: true });
  };
  const indexAction = (st, a) => h('button', { type: 'button', class: `btn btn-small requires-online${a.id === 'pause' ? '' : ' btn-primary'}`,
    'data-key': `${a.id}-${st.id}`, disabled: a.disabled, title: a.disabled ? 'Le stockage doit être connecté.' : null,
    onclick: (e) => run(e.currentTarget, 'Patientez…', async () => {
      if (a.id === 'pause') {
        await api.updateStorage(st.id, { scan_paused: true });
        formMessage(msg, 'ok', `Indexation de « ${st.name} » mise en pause : le scan en cours s’arrête (les médias déjà trouvés sont conservés) et aucun scan automatique ne sera lancé.`);
      } else {
        await api.scanStorage(st.id);
        formMessage(msg, 'ok', `Indexation de « ${st.name} » lancée : les médias trouvés apparaîtront dans « ${folderLabel(st.folder_id)} ».`);
      }
    }, `${a.id === 'pause' ? 'resume' : 'pause'}-${st.id}`) }, a.label);

  const testExisting = (st, button) => run(button, 'Test en cours…', async () => {
    const r = await api.testStorage({ protocol: st.protocol, host: st.host, share: st.share, options: st.options, read_only: st.read_only, storage_id: st.id });
    formMessage(msg, r.ok ? 'ok' : 'error', `« ${st.name} » : ${testResultText(r)}`);
  }, `test-${st.id}`);

  const row = (label, ...value) => [h('dt', {}, label), h('dd', {}, ...value)];
  const spaceBar = (st) => {
    const use = spaceUse(st);
    if (!use) return h('p', { class: 'help sto-space' }, 'Espace inconnu');
    const fill = h('i', { class: `is-${use.level}` });
    fill.style.width = `${use.percent}%`;
    return h('div', { class: 'sto-space' }, h('div', { class: 'sto-space-text' }, h('span', {}, h('strong', {}, formatBytes(st.free_bytes)), ' libres'),
      h('span', { class: 'help' }, `sur ${formatBytes(st.total_bytes)}`)),
    h('div', { class: 'sto-bar', role: 'meter', 'aria-label': 'Espace utilisé', 'aria-valuemin': '0', 'aria-valuemax': '100', 'aria-valuenow': String(use.percent), title: `${use.percent} % utilisés` }, fill));
  };

  // --- Surveillance (watch folder) ----------------------------------------------------------------------
  const watchBlock = (st) => {
    const w = st.watch || { state: st.watch_enabled ? 'active' : 'off', label: '' };
    const on = w.state !== 'off';
    const toggle = st.can_manage ? h('button', { type: 'button', role: 'switch', 'aria-checked': String(on), class: `btn btn-small requires-online${on ? '' : ' btn-primary'}`,
      'data-key': `watch-${st.id}`, onclick: (e) => run(e.currentTarget, 'Patientez…', async () => {
        await api.updateStorage(st.id, { watch_enabled: !on });
        const text = on ? `Surveillance de « ${st.name} » désactivée : les médias déjà indexés restent dans la médiathèque.`
          : `Surveillance de « ${st.name} » activée : scan initial des médias présents, puis toutes les ${intervalText(st.watch_interval_seconds)}.`;
        formMessage(msg, 'ok', text);
        announce(text);
      }, `watch-${st.id}`) }, on ? 'Désactiver la surveillance' : 'Activer la surveillance') : null;
    const details = watchDetails(st);
    return h('section', { class: 'sto-part watch-block', 'aria-labelledby': 'h-sto-watch' },
      h('div', { class: 'sto-part-head' }, h('h3', { id: 'h-sto-watch' }, 'Surveillance (watch folder)')),
      h('dl', { class: 'sto-meta' },
        row('État', [badge(WATCH_STATES, w.state), on && w.label && w.state !== 'active' ? h('span', { class: 'help' }, ` ${w.label}`) : null]),
        on ? row('Fréquence', details.join(' · ')) : null,
        on && w.next_scan_at && w.state === 'active' ? row('Prochain scan', `vers ${formatDate(w.next_scan_at)}`) : null,
        on && w.since ? row('Active depuis', `le ${formatDate(w.since)}`) : null),
      w.message ? h('p', { class: w.state === 'interrupted' ? 'field-error' : 'help' }, w.message) : null,
      w.unreadable?.length ? h('details', {}, h('summary', {}, 'Fichiers que le partage refuse de lire'),
        h('ul', {}, w.unreadable.map((x) => h('li', { class: 'mono' }, x)))) : null,
      toggle ? h('div', { class: 'sto-actions' }, toggle) : null);
  };

  // --- Liste -------------------------------------------------------------------------------------------
  const choose = (id) => { selected = id; sessionStorage.setItem('mam.storage.selected', id); draw(); };
  const listItem = (st, on) => {
    const cstate = connectionState(st);
    return h('li', {}, h('button', { type: 'button', class: `sto-item${on ? ' is-on' : ''}`, 'data-key': `pick-${st.id}`, 'data-pick': st.id, 'aria-current': on ? 'true' : null, onclick: () => choose(st.id) },
      h('span', { class: 'sto-item-head' }, h('strong', {}, st.name), h('span', { class: `sto-state is-${cstate}` }, STORAGE_STATES[cstate]?.[0] || cstate)),
      spaceBar(st),
      h('span', { class: 'help' }, [PROTOCOLS[st.protocol]?.label || st.protocol, st.playout ? 'Playout · ply' : plural(st.assets, 'média'), st.archived ? 'déjà archivé' : null,
        st.missing ? `${st.missing} absent${st.missing > 1 ? 's' : ''}` : null].filter(Boolean).join(' · '))));
  };
  const card = (st) => {
    const act = (label, key, fn, cls = 'btn btn-small') => h('button', { type: 'button', class: cls, 'data-key': `${key}-${st.id}`, id: key === 'edit' ? `edit-${st.id}` : null, onclick: fn }, label);
    const scan = st.last_scan;
    const istate = indexState(st);
    const cstate = connectionState(st);
    const toggleStorage = async (btn) => {
      if (st.enabled) {
        const ok = await confirmDialog({ title: `Déconnecter « ${st.name} » ?`, message: 'Le partage est démonté du serveur Theia.',
          consequences: [`Les ${plural(st.assets, 'média indexé', 'médias indexés')} restent dans la médiathèque, mais leurs originaux deviennent inaccessibles (aperçus conservés).`,
            'L’indexation s’arrête ; un ingest qui écrit sur ce stockage met ses enregistrements en attente.', 'Aucun fichier n’est supprimé sur le serveur.', 'Une fois déconnecté, le stockage pourra être supprimé.'],
          confirmLabel: 'Déconnecter' });
        if (!ok) return;
      }
      await run(btn, 'Patientez…', async () => {
        await api.updateStorage(st.id, { enabled: !st.enabled });
        formMessage(msg, 'ok', st.enabled ? `« ${st.name} » déconnecté.` : `« ${st.name} » sera connecté dans quelques secondes.`);
      }, `${st.enabled ? 'toggle' : 'menu'}-${st.id}`);
    };
    const connected = st.enabled;
    const commands = st.can_manage ? h('div', { class: 'sto-actions' },
      connected ? null : act('Connecter', 'toggle', (e) => toggleStorage(e.currentTarget), 'btn btn-small btn-primary requires-online'),
      act('Tester la connexion', 'test', (e) => testExisting(st, e.currentTarget), 'btn btn-small requires-online'),
      act('Modifier', 'edit', () => openForm(st)),
      act('Parcourir', 'browse', () => browser(st, '')),
      // Suppression : seulement une fois déconnecté, et après saisie du mot « Supprimer » (revérifié par l'API).
      st.enabled ? null : act('Supprimer', 'delete', async () => {
        const word = await typedConfirmDialog({ title: `Supprimer le stockage « ${st.name} » ?`,
          message: 'La configuration du stockage est effacée. Cette action est irréversible.',
          consequences: deleteConsequences(st).map((c, i) => (st.archives && i === 0 ? h('strong', { class: 'field-error' }, c) : c)), confirmLabel: 'Supprimer le stockage' });
        if (!word) return;
        try {
          await api.deleteStorage(st.id, word);
          formMessage(msg, 'ok', `Stockage « ${st.name} » supprimé.`);
          announce(`Stockage ${st.name} supprimé.`);
        } catch (err) { formMessage(msg, 'error', `Suppression impossible : ${err.message}`); }
        await load({ quiet: true });
      }, 'btn btn-small btn-danger requires-online'),
      connected ? h('button', { type: 'button', class: 'btn btn-small btn-quiet', 'data-key': `menu-${st.id}`, 'aria-haspopup': 'menu', title: 'Autres actions', 'aria-label': `Autres actions pour « ${st.name} »`,
        onclick: (e) => { const b = e.currentTarget; openContextMenu({ ...menuAnchor(b), label: `Actions pour « ${st.name} »`, returnFocus: b, items: [
          { label: 'Déconnecter…', action: () => toggleStorage(b) },
          { label: 'Supprimer…', danger: true, disabled: true, hint: 'Déconnectez d’abord ce stockage.', action: () => {} }] }); } }, '⋯') : null) : null;
    const smbAccount = st.protocol === 'smb' && st.options?.username;
    return h('section', { class: 'storage-card sto-detail', 'data-storage': st.id, 'aria-labelledby': 'h-sto-detail' },
      h('div', { class: 'sto-head' }, h('div', {}, h('h2', { id: 'h-sto-detail' }, st.name), h('p', { class: 'sto-tags' }, badge(STORAGE_STATES, cstate),
        st.playout ? h('span', { class: 'badge badge-plain badge-ply', title: 'Étiquette ply : stockage de playout' }, 'Playout · ply') : null,
        st.archived ? h('span', { class: 'badge badge-plain', title: 'Les médias trouvés ici apparaissent comme archivés' }, 'Déjà archivé') : null)), commands),
      st.enabled && st.state_message ? h('p', { class: st.state === 'error' || st.state === 'offline' ? 'field-error' : 'help', role: st.state === 'error' ? 'alert' : null }, st.state_message) : null,
      spaceBar(st),
      h('div', { class: 'sto-grid' },
        h('section', { class: 'sto-part', 'aria-labelledby': 'h-sto-conn' }, h('div', { class: 'sto-part-head' }, h('h3', { id: 'h-sto-conn' }, 'Connexion')),
          h('dl', { class: 'sto-meta' },
            row('Emplacement', h('span', { class: 'mono' }, storageAddress(st.protocol, st.host, st.share))),
            row('Accès', st.protocol !== 'smb' ? 'Selon l’adresse du serveur Theia' : smbAccount ? `Compte ${st.options.domain ? `${st.options.domain}\\` : ''}${st.options.username}` : 'Invité'),
            smbAccount ? row('Mot de passe', st.credentials_set ? 'enregistré (masqué)' : h('strong', { class: 'field-error' }, 'absent')) : null,
            row('Version', `${PROTOCOLS[st.protocol]?.label || st.protocol} ${st.options?.version ?? '—'}`),
            row('Mode', st.read_only ? 'Lecture seule' : 'Lecture et écriture'),
            row('Droits constatés', accessText(st)),
            st.nodes?.length ? row('Par nœud', h('ul', { class: 'node-states' }, nodeLines(st).map((l) => h('li', { class: l.ok ? null : 'field-error', 'data-node': l.node }, l.text)))) : null,
            st.playout ? row('Droits d’envoi', `dépôt dans « ${folderLabel(st.folder_id)} »`) : null)),
        h('div', {}, st.playout ? h('section', { class: 'sto-part', 'aria-labelledby': 'h-sto-send' }, h('div', { class: 'sto-part-head' }, h('h3', { id: 'h-sto-send' }, 'Destination « Send to »')),
          h('p', { class: 'help' }, 'Reçoit les médias envoyés depuis leur fiche (format pivot). Jamais indexé ni surveillé par Theia : les fichiers déposés ici n’apparaissent pas dans la médiathèque.'))
          : h('section', { class: 'sto-part index-part', 'aria-labelledby': 'h-sto-index' },
            h('div', { class: 'sto-part-head' }, h('h3', { id: 'h-sto-index' }, 'Indexation')),
            istate === 'running' || istate === 'pending' ? h('progress', { 'aria-label': 'Indexation en cours' }) : null,
            h('dl', { class: 'sto-meta' },
              row('État', badge(SCAN_STATES, istate)),
              row('Fréquence', st.scan_paused ? 'automatique suspendue' : st.watch_enabled ? `surveillance toutes les ${intervalText(st.watch_interval_seconds)}`
                : st.scan_interval_minutes ? `automatique toutes les ${st.scan_interval_minutes} min` : 'manuelle'),
              row('Dernier scan', h('span', { class: istate === 'failed' ? 'field-error' : null, role: istate === 'running' ? 'status' : null }, scanSummary(scan),
                scan?.ended_at && istate !== 'running' ? ` (${formatDate(scan.ended_at)})` : '')),
              row('Médias', plural(st.assets, 'média indexé', 'médias indexés'), st.archives ? ` · dont ${plural(st.archives, 'archivé')}` : '', st.missing ? h('strong', { class: 'field-error' }, ` · ${st.missing} absent${st.missing > 1 ? 's' : ''} du stockage`) : ''),
              row('Dossier', h('a', { href: `#/library?folder=${st.folder_id}` }, folderLabel(st.folder_id)))),
            scan?.errors?.length ? h('details', {}, h('summary', {}, `${scan.errors.length} fichier(s) ignoré(s) ou en erreur`),
              h('ul', {}, scan.errors.map((x) => h('li', { class: 'mono' }, x)))) : null,
            st.can_manage || st.can_scan ? h('div', { class: 'sto-actions' }, indexActions(st)
              .filter((a) => st.can_manage || a.id === 'scan')        // droit « lancer un scan » seul : pas de pause
              .map((a) => indexAction(st, a))) : null),
        st.playout ? null : watchBlock(st))));
  };

  const schedule = (items) => {
    clearTimeout(timer);
    if (signal.aborted) return;
    const busyNow = items.some((s) => ['pending', 'running'].includes(s.last_scan?.status) || (s.enabled && s.state === 'unmounted')
      || s.watch?.pending_files);
    timer = setTimeout(() => { if (document.hidden) { schedule(items); return; } load({ quiet: true }); }, busyNow ? 2000 : 10000);
  };

  /** Liste à gauche, stockage choisi à droite. */
  function draw() {
    const data = shown;
    const children = [];
    if (!data.service_online && data.items.length) {
      children.push(stateBox({ kind: 'offline', title: 'Service de montage injoignable',
        message: 'Les stockages déjà connectés restent utilisables, mais aucun ne peut être connecté, reconnecté ni testé. Vérifiez le service « storage-mounter ».' }));
    }
    const counts = { ok: data.items.filter((s) => connectionState(s) === 'mounted').length, err: data.items.filter((s) => ['error', 'offline'].includes(connectionState(s))).length };
    const current = pickStorage(data.items, selected);
    children.push(data.items.length ? h('section', { 'aria-labelledby': 'h-storages' },
      h('h2', { id: 'h-storages', class: 'visually-hidden' }, 'Stockages configurés'),
      h('p', { class: 'help sto-count', role: 'status' }, `${plural(data.items.length, 'stockage')} · ${counts.ok} connecté${counts.ok > 1 ? 's' : ''}`,
        counts.err ? h('strong', { class: 'field-error' }, ` · ${counts.err} en erreur`) : ''),
      h('div', { class: 'sto-layout' }, h('ul', { class: 'sto-list' }, data.items.map((st) => listItem(st, st === current))), card(current)))
      : stateBox({ kind: 'empty', title: 'Aucun stockage connecté',
        message: 'Utilisez « Ajouter un stockage » en haut de la page pour connecter un partage SMB ou un export NFS : ses vidéos seront indexées sur place, sans copie.' }));
    const active = document.activeElement;
    const keep = focusKey || (live.contains(active) ? active?.dataset?.key : null);
    replace(live, ...children);
    if (keep) { live.querySelector(`[data-key="${keep}"]`)?.focus({ preventScroll: true }); focusKey = null; }
  }

  async function load({ quiet = false } = {}) {
    if (!quiet) replace(live, loadingState('Chargement des stockages…'));
    let data;
    try { data = await api.storages(signal); } catch (err) {
      if (err.name === 'AbortError' || signal.aborted) return;
      if (quiet) { formMessage(msg, 'error', `Actualisation interrompue : ${err.message}`); schedule([]); return; }
      replace(live, errorState(err, { onRetry: () => load(), what: 'les stockages' }));
      return;
    }
    if (signal.aborted) return;
    shown = data;
    draw();
    schedule(data.items);
  }

  replace(main, pageHeader('Stockage', h('button', { type: 'button', class: 'btn btn-primary', id: 'new-storage', onclick: () => openForm() }, icon('storage'), 'Ajouter un stockage')),
    h('p', { class: 'help' }, 'Partages SMB et exports NFS connectés à Theia. Les vidéos présentes sont indexées sur place : l’original reste sur le stockage, vignette et proxy sont produits par Theia. Supprimer un média de Theia ne supprime jamais le fichier du stockage.'),
    msg, formHost, live);
  await load();
  if (params.browse && !formOpen) {
    const st = (await api.storages(signal).catch(() => ({ items: [] }))).items.find((x) => x.id === params.browse);
    if (st) browser(st, params.path || '');
  }
  return () => clearTimeout(timer);
}
