// Mon compte : profil, mot de passe, sessions actives, tokens d'API (valeur affichée une seule fois).
import { busy, confirmDialog, errorState, field, formMessage, h, loadingState, markInvalid, openDialog, pageHeader, replace, stateBox } from '../dom.js';
import { copyText } from '../copy.js';
import { ADMIN_SCOPES, SCOPE_LABELS, formatDate } from '../format.js';
import { folderPath, hasCap } from '../perm.js';
import { capabilityList } from '../capabilities.js';
import { RULES_HELP, accessTable, groupChips } from '../access.js';
import { LOCALE } from '../i18n.js';
import { loadTwoFactor } from '../two-factor.js';
import { agentDownloads } from '../agent-download.js';
import { languageCard } from '../language.js';

export async function render({ api, state, main, navigate }) {
  const sessions = h('section', { 'aria-labelledby': 'h-sessions' }, h('h2', { id: 'h-sessions' }, 'Sessions actives'), loadingState());
  const tokens = h('section', { 'aria-labelledby': 'h-tokens' }, h('h2', { id: 'h-tokens' }, 'Tokens d’API'), loadingState());
  const access = h('section', { 'aria-labelledby': 'h-access' }, h('h2', { id: 'h-access' }, 'Mes groupes et mes droits'), loadingState());
  const twoFactor = h('section', { 'aria-labelledby': 'h-2fa', hidden: true });
  replace(main, pageHeader('Mon compte'),
    h('section', { 'aria-labelledby': 'h-profile' }, h('h2', { id: 'h-profile' }, 'Profil'),
      h('div', { class: 'card' }, h('dl', { class: 'meta' },
        h('dt', {}, 'Identifiant'), h('dd', {}, state.me.username),
        h('dt', {}, 'Adresse e-mail'), h('dd', {}, state.me.email || 'non renseignée'),
        h('dt', {}, 'Rôle global'), h('dd', {}, state.me.is_admin ? 'Administrateur (tous les droits)' : 'Utilisateur (droits attribués par dossier)'),
        h('dt', {}, 'Dernière connexion'), h('dd', {}, formatDate(state.me.last_login_at))))),
    languageCard(), access, state.me.auth_source === 'oidc' ? null : passwordSection(api), twoFactor, sessions, tokens, premiereSection(), agentSection(api));
  await Promise.all([loadAccess(api, access), loadTwoFactor(api, twoFactor), loadSessions(api, sessions, navigate), loadTokens(api, state, tokens)]);
}

async function loadAccess(api, section) {
  const title = h('h2', { id: 'h-access' }, 'Mes groupes et mes droits');
  try {
    const [data, catalog] = await Promise.all([api.myAccess(), api.capabilities()]);
    replace(section, title, h('div', { class: 'card' }, h('p', {}, 'Groupes : ', groupChips(data.groups)),
      accessTable(data, { caption: 'Mes droits effectifs par dossier' }),
      capabilityList(catalog, data.capabilities || []),
      h('details', {}, h('summary', {}, 'Comment ces droits sont calculés'), h('ul', {}, RULES_HELP.map((t) => h('li', {}, t))))));
  } catch (err) { replace(section, title, errorState(err, { onRetry: () => loadAccess(api, section), what: 'vos droits' })); }
}

/** Formulaire de changement de mot de passe ; `onChanged` est appelé après succès (écran imposé). */
export function passwordSection(api, { onChanged = null, title = 'Mot de passe' } = {}) {
  const current = h('input', { type: 'password', autocomplete: 'current-password', required: true });
  const next = h('input', { type: 'password', autocomplete: 'new-password', required: true, minlength: '12' });
  const confirm = h('input', { type: 'password', autocomplete: 'new-password', required: true });
  const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Changer le mot de passe');
  const msg = h('div', {});
  const form = h('form', { class: 'card', novalidate: true },
    field({ label: 'Mot de passe actuel', input: current }),
    field({ label: 'Nouveau mot de passe', input: next, help: '12 caractères minimum. Vos autres sessions seront fermées.' }),
    field({ label: 'Confirmer le nouveau mot de passe', input: confirm }), msg, submit);
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    [current, next, confirm].forEach((i) => i.removeAttribute('aria-invalid'));
    if (next.value.length < 12) { markInvalid(next, 'Au moins 12 caractères.'); next.focus(); return; }
    if (next.value !== confirm.value) { markInvalid(confirm, 'Les deux saisies sont différentes.'); confirm.focus(); return; }
    busy(submit, true, 'Enregistrement…');
    try {
      await api.changePassword(current.value, next.value);
      form.reset();
      formMessage(msg, 'ok', 'Mot de passe modifié. Vos autres sessions ont été fermées.');
      if (onChanged) { await onChanged(); return; }
    } catch (err) { formMessage(msg, 'error', err.message); }
    busy(submit, false);
  });
  return h('section', { 'aria-labelledby': 'h-pwd' }, h('h2', { id: 'h-pwd' }, title), form);
}

async function loadSessions(api, section, navigate) {
  const title = h('h2', { id: 'h-sessions' }, 'Sessions actives');
  let list;
  try { list = await api.sessions(); } catch (err) {
    replace(section, title, errorState(err, { onRetry: () => loadSessions(api, section, navigate), what: 'vos sessions' }));
    return;
  }
  replace(section, title, h('div', { class: 'table-wrap' }, h('table', {},
    h('caption', {}, 'Appareils connectés à votre compte'),
    h('thead', {}, h('tr', {}, ['Ouverte le', 'Dernière activité', 'Expire le', 'Navigateur', ''].map((c) => h('th', { scope: 'col' }, c)))),
    h('tbody', {}, list.map((s) => h('tr', {},
      h('td', {}, formatDate(s.created_at), s.current ? h('strong', {}, ' (cette session)') : ''),
      h('td', {}, formatDate(s.last_seen_at)), h('td', {}, formatDate(s.expires_at)),
      h('td', {}, (s.user_agent || '—').slice(0, 60)),
      h('td', {}, s.current
        ? h('button', { type: 'button', class: 'btn btn-small', onclick: async () => {
          try { await api.logout(); } finally { navigate('/login', { bye: '1' }); }
        } }, 'Se déconnecter')
        : h('button', { type: 'button', class: 'btn btn-small requires-online', onclick: async () => {
          const ok = await confirmDialog({ title: 'Fermer cette session ?', confirmLabel: 'Fermer la session',
            consequences: ['L’appareil concerné sera déconnecté immédiatement.'] });
          if (!ok) return;
          try { await api.revokeSession(s.id); } catch (err) { alertError(err); }
          loadSessions(api, section, navigate);
        } }, 'Fermer'))))))));
}

const DAY_MS = 86400000;
const TOKEN_SCOPE_HELP = {
  read: 'consulter et rechercher les médias',
  upload: 'importer des médias',
  edit: 'modifier titres, métadonnées et classement',
  delete: 'supprimer des médias',
  users: 'lister et créer des comptes (non administrateurs) ; aucun droit sur les dossiers',
};

/** Durées de validité proposées, jusqu'au maximum autorisé (1 an au plus). Fonction pure, testée. */
export function validityChoices(maxDays) {
  const all = [[7, '7 jours'], [30, '30 jours'], [90, '90 jours'], [182, '6 mois'], [365, '1 an']];
  const kept = all.filter(([d]) => d <= maxDays);
  if (!kept.length || kept[kept.length - 1][0] !== maxDays) kept.push([maxDays, `${maxDays} jours (maximum)`]);
  return kept.map(([days, label]) => ({ days, label: days === maxDays && !label.includes('maximum') ? `${label} (maximum)` : label }));
}

/** Permissions dans l'ordre de lecture (Lire, Déposer, Modifier, Supprimer…), pas l'ordre alphabétique de l'API. */
export const orderScopes = (scopes) => Object.keys(SCOPE_LABELS).filter((s) => scopes.includes(s))
  .concat(scopes.filter((s) => !(s in SCOPE_LABELS)));

/** « dans 3 mois », « dans 5 jours », « aujourd'hui » ; `soon` : expire dans 7 jours au plus. Fonction pure, testée. */
export function expiryInfo(expiresAt, now = Date.now()) {
  const days = Math.floor((new Date(expiresAt).getTime() - now) / DAY_MS);
  if (days < 1) return { text: 'aujourd’hui', soon: true };
  if (days < 60) return { text: `dans ${days} jour${days > 1 ? 's' : ''}`, soon: days <= 7 };
  const months = Math.round(days / 30.4);
  return { text: months >= 12 ? 'dans 1 an' : `dans ${months} mois`, soon: false };
}

const tokenState = (t, now = Date.now()) => (t.revoked_at ? 'Révoqué' : new Date(t.expires_at).getTime() <= now ? 'Expiré' : null);

function premiereSection() {
  const get = (name, label) => h('a', { class: 'btn', href: `/integrations/${name}.ccx`, download: `theia-${name}.ccx` }, label);
  return h('section', { 'aria-labelledby': 'h-premiere' }, h('h2', { id: 'h-premiere' }, 'Panneaux Premiere Pro et After Effects'),
    h('div', { class: 'card' },
      h('p', {}, 'Chercher dans Theia, importer un proxy et renvoyer le montage sans quitter le logiciel : au renvoi, les masters remplacent les proxys avant l’export.'),
      h('p', { class: 'help' }, 'Premiere Pro 25.6 ou plus récent, After Effects 27.1 ou plus récent (version bêta d’Adobe). Installez le fichier d’un double-clic, ouvrez le panneau Theia dans le logiciel, puis collez un token avec les permissions « Lire » et « Déposer ».'),
      h('div', { class: 'actions' }, get('premiere', 'Panneau Premiere Pro'), get('aftereffects', 'Panneau After Effects'))));
}

function agentSection(api) {
  return h('section', { 'aria-labelledby': 'h-agent' }, h('h2', { id: 'h-agent' }, 'Agent d’ingest'),
    h('div', { class: 'card' }, h('p', {}, 'À installer sur le poste où l’on branche les cartes caméra : copie vérifiée sur vos disques, aperçu des rushes, envoi des clips choisis.'),
      agentDownloads(api)));
}

async function loadTokens(api, state, section) {
  const title = h('h2', { id: 'h-tokens' }, 'Tokens d’API');
  let list;
  let policy = { max_days: 365, max_active: 20 };
  try {
    [list, policy] = await Promise.all([api.tokens(), api.tokenPolicy().catch(() => policy)]);
  } catch (err) {
    replace(section, title, errorState(err, { onRetry: () => loadTokens(api, state, section), what: 'vos tokens' }));
    return;
  }
  const folderName = (id) => (id ? folderPath(state.folders, id).map((f) => f.name).join(' › ') || 'dossier non visible' : 'Tous mes dossiers');
  const active = list.filter((t) => !tokenState(t));
  const inactive = list.filter((t) => tokenState(t));
  const reload = () => loadTokens(api, state, section);
  const scopesCell = (t) => h('td', {}, h('span', { class: 'token-scopes' },
    orderScopes(t.scopes).map((sc) => h('span', { class: 'badge badge-plain' }, SCOPE_LABELS[sc] || sc))));
  const revokeBtn = (t) => h('button', { type: 'button', class: 'btn btn-small btn-danger requires-online',
    'aria-label': `Révoquer le token ${t.name}`,
    onclick: async () => {
      const ok = await confirmDialog({ title: `Révoquer le token « ${t.name} » ?`, confirmLabel: 'Révoquer',
        consequences: ['Les scripts qui l’utilisent seront refusés immédiatement.', 'Cette action est définitive.'] });
      if (!ok) return;
      try { await api.revokeToken(t.id); } catch (err) { alertError(err); }
      reload();
    } }, 'Révoquer');

  const activeTable = active.length ? h('div', { class: 'table-wrap' }, h('table', { class: 'tokens-table' },
    h('caption', {}, `${active.length} token${active.length > 1 ? 's' : ''} actif${active.length > 1 ? 's' : ''} sur ${policy.max_active} autorisés`),
    h('thead', {}, h('tr', {}, ['Nom', 'Identifiant', 'Permissions', 'Dossier', 'Expiration', 'Dernier usage', ''].map((c) => h('th', { scope: 'col' }, c)))),
    h('tbody', {}, active.map((t) => {
      const exp = expiryInfo(t.expires_at);
      return h('tr', {}, h('td', { class: 'token-name' }, t.name),
        h('td', { class: 'mono', title: 'Début du token : il permet de le reconnaître, sans révéler sa valeur' }, `${t.prefix}…`),
        scopesCell(t), h('td', {}, folderName(t.root_folder_id)),
        h('td', {}, formatDate(t.expires_at), h('div', { class: 'help' }, exp.soon ? h('span', { class: 'badge badge-warn' }, `Expire ${exp.text}`) : exp.text)),
        h('td', {}, t.last_used_at ? formatDate(t.last_used_at) : h('span', { class: 'muted' }, 'Jamais utilisé')),
        h('td', { class: 'actions-cell' }, revokeBtn(t)));
    }))))
    : stateBox({ kind: 'empty', title: 'Aucun token actif', message: 'Créez un token ci-dessus pour un script ou une intégration.' });

  const history = inactive.length ? h('details', { class: 'tokens-history' },
    h('summary', {}, `Tokens révoqués ou expirés (${inactive.length})`),
    h('div', { class: 'table-wrap' }, h('table', { class: 'tokens-table' },
      h('caption', { class: 'visually-hidden' }, 'Tokens révoqués ou expirés'),
      h('thead', {}, h('tr', {}, ['Nom', 'Identifiant', 'Permissions', 'État', 'Dernier usage'].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', {}, inactive.map((t) => h('tr', {}, h('td', { class: 'token-name' }, t.name), h('td', { class: 'mono' }, `${t.prefix}…`),
        scopesCell(t),
        h('td', {}, h('span', { class: 'muted' }, tokenState(t)), ' ', h('span', { class: 'help' }, formatDate(t.revoked_at || t.expires_at))),
        h('td', {}, t.last_used_at ? formatDate(t.last_used_at) : h('span', { class: 'muted' }, 'Jamais utilisé')))))))) : null;

  replace(section, title,
    h('p', { class: 'help' }, `Pour les scripts et intégrations. Un token n’a jamais plus de droits que vous, ne peut pas administrer, `
      + `expire au plus tard après ${validityChoices(policy.max_days).at(-1).label.replace(' (maximum)', '')} et sa valeur n’est affichée qu’une seule fois.`),
    createTokenForm(api, state, reload, policy, active.length),
    h('h3', { class: 'tokens-list-title' }, 'Mes tokens'),
    activeTable, history);
}

function createTokenForm(api, state, reload, policy, activeCount) {
  const name = h('input', { type: 'text', required: true, maxlength: '100', placeholder: 'Ex. : import nocturne' });
  const choices = validityChoices(policy.max_days);
  const preferred = choices.some((c) => c.days === 90) ? 90 : choices.at(-1).days;
  const days = h('select', {}, choices.map((c) => h('option', { value: String(c.days), selected: c.days === preferred }, c.label)));
  const until = h('span', {});
  const showUntil = () => {
    const d = new Date(Date.now() + Number(days.value) * DAY_MS);
    until.textContent = `Expirera le ${d.toLocaleDateString(LOCALE, { day: '2-digit', month: '2-digit', year: 'numeric' })}.`;
  };
  days.addEventListener('change', showUntil);
  showUntil();
  const scopes = Object.entries(SCOPE_LABELS).filter(([v]) => hasCap(state.me, 'users.manage') || !ADMIN_SCOPES.includes(v))
    .map(([v, l]) => {
      const input = h('input', { type: 'checkbox', value: v, id: `tok-scope-${v}`, checked: v === 'read', 'aria-describedby': `tok-scope-${v}-help` });
      return h('div', { class: 'token-scope' }, input,
        h('label', { for: input.id }, l), h('p', { class: 'help', id: `tok-scope-${v}-help` }, TOKEN_SCOPE_HELP[v] || ''));
    });
  const root = h('select', {}, h('option', { value: '' }, 'Tous mes dossiers'),
    state.folders.map((f) => h('option', { value: f.id }, folderPath(state.folders, f.id).map((x) => x.name).join(' › '))));
  const full = activeCount >= policy.max_active;
  const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online', disabled: full }, 'Créer le token');
  const msg = h('div', { 'aria-live': 'polite' });
  const form = h('form', { class: 'card token-form', novalidate: true, 'aria-labelledby': 'h-new-token' },
    h('h3', { id: 'h-new-token' }, 'Nouveau token'),
    h('div', { class: 'token-form-grid' },
      field({ label: 'Nom', input: name, help: 'Pour le reconnaître dans la liste.' }),
      field({ label: 'Validité', input: days, help: until }),
      field({ label: 'Limité au dossier', input: root, help: 'Le token ne voit que ce dossier et ses sous-dossiers.' })),
    h('fieldset', { class: 'token-scopes-field' }, h('legend', {}, 'Permissions'), h('div', { class: 'token-scope-list' }, scopes)),
    full ? h('p', { class: 'notice notice-warn' }, `Limite de ${policy.max_active} tokens actifs atteinte : révoquez-en un pour en créer un nouveau.`) : null,
    msg, h('div', { class: 'actions' }, submit));
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    form.querySelectorAll('.field-error').forEach((el) => el.remove()); name.removeAttribute('aria-invalid');
    const chosen = scopes.map((d) => d.querySelector('input')).filter((i) => i.checked).map((i) => i.value);
    if (!name.value.trim()) { markInvalid(name, 'Donnez un nom au token.'); name.focus(); return; }
    if (!chosen.length) { formMessage(msg, 'error', 'Choisissez au moins une permission.'); return; }
    busy(submit, true, 'Création…');
    try {
      const created = await api.createToken({ name: name.value.trim(), scopes: chosen,
        expires_in_days: Number(days.value), root_folder_id: root.value || null });
      formMessage(msg, null, '');
      showTokenOnce(created.token, created.name, reload);
    } catch (err) { formMessage(msg, 'error', `Token non créé : ${err.message}`); }
    busy(submit, false);
  });
  return form;
}

/** Affiche la valeur une seule fois ; elle disparaît du DOM à la fermeture du dialogue. */
function showTokenOnce(value, name, onClose) {
  const input = h('input', { type: 'text', readonly: true, value, 'aria-label': 'Valeur du token' });
  const status = h('p', { role: 'status', class: 'help' });
  const copy = h('button', { type: 'button', class: 'btn', onclick: async () => {
    try { await copyText(value); status.textContent = 'Copié dans le presse-papiers.'; }
    catch { input.select(); status.textContent = 'Copie automatique impossible : la valeur est sélectionnée, copiez-la (Ctrl+C).'; }
  } }, 'Copier');
  let dialog;
  dialog = openDialog({
    title: `Token « ${name} » créé`,
    body: h('div', {}, h('p', { class: 'notice notice-warn' },
      'Copiez cette valeur maintenant : elle ne sera plus jamais affichée. Conservez-la comme un mot de passe.'),
      h('div', { class: 'secret-box' }, input, copy), status),
    actions: [h('button', { type: 'button', class: 'btn btn-primary', onclick: () => dialog.close() }, 'J’ai copié le token')],
    onClose,
  });
  input.select();
}

function alertError(err) {
  openDialog({ title: 'Action impossible', body: h('p', {}, err.message),
    actions: [h('button', { type: 'button', class: 'btn', onclick: (e) => e.target.closest('dialog').close() }, 'Fermer')] });
}

export { alertError };
