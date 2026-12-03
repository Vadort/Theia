// Mon compte : profil, mot de passe, sessions actives, tokens d'API (valeur affichée une seule fois).
import { busy, confirmDialog, errorState, field, formMessage, h, loadingState, markInvalid, openDialog, pageHeader, replace, stateBox } from '../dom.js';
import { ADMIN_SCOPES, SCOPE_LABELS, formatDate } from '../format.js';
import { folderPath, hasCap } from '../perm.js';
import { capabilityList } from '../capabilities.js';
import { RULES_HELP, accessTable, groupChips } from '../access.js';

export async function render({ api, state, main, navigate }) {
  const sessions = h('section', { 'aria-labelledby': 'h-sessions' }, h('h2', { id: 'h-sessions' }, 'Sessions actives'), loadingState());
  const tokens = h('section', { 'aria-labelledby': 'h-tokens' }, h('h2', { id: 'h-tokens' }, 'Tokens d’API'), loadingState());
  const access = h('section', { 'aria-labelledby': 'h-access' }, h('h2', { id: 'h-access' }, 'Mes groupes et mes droits'), loadingState());
  replace(main, pageHeader('Mon compte'),
    h('section', { 'aria-labelledby': 'h-profile' }, h('h2', { id: 'h-profile' }, 'Profil'),
      h('div', { class: 'card' }, h('dl', { class: 'meta' },
        h('dt', {}, 'Identifiant'), h('dd', {}, state.me.username),
        h('dt', {}, 'Adresse e-mail'), h('dd', {}, state.me.email || 'non renseignée'),
        h('dt', {}, 'Rôle global'), h('dd', {}, state.me.is_admin ? 'Administrateur (tous les droits)' : 'Utilisateur (droits attribués par dossier)'),
        h('dt', {}, 'Dernière connexion'), h('dd', {}, formatDate(state.me.last_login_at))))),
    access, passwordSection(api), sessions, tokens);
  await Promise.all([loadAccess(api, access), loadSessions(api, sessions, navigate), loadTokens(api, state, tokens)]);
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

async function loadTokens(api, state, section) {
  const title = h('h2', { id: 'h-tokens' }, 'Tokens d’API');
  let list;
  try { list = await api.tokens(); } catch (err) {
    replace(section, title, errorState(err, { onRetry: () => loadTokens(api, state, section), what: 'vos tokens' }));
    return;
  }
  const folderName = (id) => (id ? folderPath(state.folders, id).map((f) => f.name).join(' › ') || 'dossier non visible' : 'Tous vos dossiers');
  const active = list.filter((t) => !t.revoked_at && new Date(t.expires_at) > new Date());
  const reload = () => loadTokens(api, state, section);
  replace(section, title,
    h('p', { class: 'help' }, 'Pour les scripts et intégrations. Un token n’a jamais plus de droits que vous, ne peut pas administrer, et sa valeur n’est affichée qu’une seule fois.'),
    createTokenForm(api, state, reload),
    list.length ? h('div', { class: 'table-wrap' }, h('table', {},
      h('caption', {}, `${active.length} token${active.length > 1 ? 's' : ''} actif${active.length > 1 ? 's' : ''}`),
      h('thead', {}, h('tr', {}, ['Nom', 'Début', 'Permissions', 'Limité à', 'Expire le', 'Dernier usage', ''].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', {}, list.map((t) => {
        const dead = t.revoked_at ? 'Révoqué' : new Date(t.expires_at) <= new Date() ? 'Expiré' : null;
        return h('tr', {}, h('td', {}, t.name), h('td', { class: 'mono' }, `${t.prefix}…`),
          h('td', {}, t.scopes.map((s) => SCOPE_LABELS[s] || s).join(', ')), h('td', {}, folderName(t.root_folder_id)),
          h('td', {}, formatDate(t.expires_at)), h('td', {}, formatDate(t.last_used_at)),
          h('td', {}, dead ? h('span', { class: 'muted' }, dead) : h('button', { type: 'button', class: 'btn btn-small btn-danger requires-online',
            onclick: async () => {
              const ok = await confirmDialog({ title: `Révoquer le token « ${t.name} » ?`, confirmLabel: 'Révoquer',
                consequences: ['Les scripts qui l’utilisent seront refusés immédiatement.', 'Cette action est définitive.'] });
              if (!ok) return;
              try { await api.revokeToken(t.id); } catch (err) { alertError(err); }
              reload();
            } }, 'Révoquer')));
      })))) : stateBox({ kind: 'empty', title: 'Aucun token' }));
}

function createTokenForm(api, state, reload) {
  const name = h('input', { type: 'text', required: true, maxlength: '100' });
  const days = h('input', { type: 'number', min: '1', max: '90', value: '30', required: true });
  const scopes = Object.entries(SCOPE_LABELS).filter(([v]) => hasCap(state.me, 'users.manage') || !ADMIN_SCOPES.includes(v))
    .map(([v, l]) => h('label', { title: v === 'users' ? 'Lister et créer des comptes (non administrateurs) par l’API ; aucun droit sur les dossiers.' : null },
      h('input', { type: 'checkbox', value: v, checked: v === 'read' }), l));
  const root = h('select', {}, h('option', { value: '' }, 'Tous mes dossiers'),
    state.folders.map((f) => h('option', { value: f.id }, folderPath(state.folders, f.id).map((x) => x.name).join(' › '))));
  const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Créer le token');
  const msg = h('div', {});
  const form = h('form', { class: 'card', novalidate: true },
    h('h3', {}, 'Nouveau token'),
    h('div', { class: 'inline-form' }, field({ label: 'Nom', input: name, help: 'Ex. : « import nocturne »' }),
      field({ label: 'Validité (jours)', input: days, help: 'De 1 à 90 jours.' }),
      field({ label: 'Limité au dossier', input: root })),
    h('fieldset', {}, h('legend', {}, 'Permissions'), h('div', { class: 'checks' }, scopes)),
    msg, submit);
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const chosen = scopes.map((l) => l.querySelector('input')).filter((i) => i.checked).map((i) => i.value);
    if (!name.value.trim()) { markInvalid(name, 'Donnez un nom au token.'); name.focus(); return; }
    if (!chosen.length) { formMessage(msg, 'error', 'Choisissez au moins une permission.'); return; }
    busy(submit, true, 'Création…');
    try {
      const created = await api.createToken({ name: name.value.trim(), scopes: chosen,
        expires_in_days: Number(days.value), root_folder_id: root.value || null });
      form.reset();
      formMessage(msg, null, '');
      showTokenOnce(created.token, created.name, reload);
    } catch (err) { formMessage(msg, 'error', err.message); }
    busy(submit, false);
  });
  return form;
}

/** Affiche la valeur une seule fois ; elle disparaît du DOM à la fermeture du dialogue. */
function showTokenOnce(value, name, onClose) {
  const input = h('input', { type: 'text', readonly: true, value, 'aria-label': 'Valeur du token' });
  const status = h('p', { role: 'status', class: 'help' });
  const copy = h('button', { type: 'button', class: 'btn', onclick: async () => {
    try { await navigator.clipboard.writeText(value); status.textContent = 'Copié dans le presse-papiers.'; }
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
