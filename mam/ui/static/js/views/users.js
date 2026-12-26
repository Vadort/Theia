// Administration des utilisateurs (administrateurs uniquement ; l'API l'exige aussi) : recherche et filtres, création
// (groupes compris), activation, rôle, mot de passe, droits effectifs et suppression définitive confirmée.
import { announce, busy, closeContextMenu, confirmDialog, errorState, field, formMessage, h, loadingState, markInvalid,
  menuAnchor, openContextMenu, openDialog, pageHeader, replace, stateBox, typedConfirmDialog } from '../dom.js';
import { RULES_HELP, accessTable, groupChips } from '../access.js';
import { capabilityEditor, capabilityList, editableCaps, removedCaps } from '../capabilities.js';
import { USERNAME_HELP, formatDate, isEmail, usernameError } from '../format.js';
import { icon } from '../icons.js';
import { tabbed } from '../tabs.js';
import { applySelection, clickMode, failureDetails, isSelectAll, pruneSelection, renderBulkBar, rowCheckbox, runEach, selectAllCheckbox,
  selectionState, summarizeBulk } from '../bulk.js';

// --- Logique sans DOM (testée dans tests/ui) ---------------------------------------------------------------

export const USER_FILTERS = [
  { key: 'all', label: 'Tous', test: () => true },
  { key: 'active', label: 'Actifs', test: (u) => u.is_active },
  { key: 'inactive', label: 'Désactivés', test: (u) => !u.is_active },
  { key: 'admin', label: 'Administrateurs', test: (u) => u.is_admin },
  { key: 'password', label: 'Mot de passe à changer', test: (u) => u.must_change_password },
  { key: 'never', label: 'Jamais connectés', test: (u) => !u.last_login_at },
  { key: 'directory', label: 'Annuaire AD/LDAP', test: (u) => u.auth_source === 'ldap' },
  { key: 'missing', label: 'Absents de l’annuaire', test: (u) => Boolean(u.ldap_missing_since) },
];

/** Comptes correspondant au filtre et à la recherche (identifiant, e-mail ou nom de groupe, sans casse ni accents). */
export function filterUsers(users, { query = '', filter = 'all' } = {}) {
  const norm = (s) => (s || '').normalize('NFD').replace(/\p{M}/gu, '').toLowerCase();
  const terms = norm(query).split(/\s+/).filter(Boolean);
  const f = USER_FILTERS.find((x) => x.key === filter) || USER_FILTERS[0];
  return users.filter((u) => f.test(u) && terms.every((t) =>
    norm(u.username).includes(t) || norm(u.email).includes(t) || (u.groups || []).some((g) => norm(g.name).includes(t))));
}

export const countUsers = (users) => Object.fromEntries(USER_FILTERS.map((f) => [f.key, users.filter(f.test).length]));

/** Actions proposées pour un compte ; désactivées (avec la raison) quand l'API les refuserait. */
export function userActions(user, { meId, activeAdmins, meAdmin = true }) {
  const self = user.id === meId;
  const lastAdmin = user.is_admin && user.is_active && activeAdmins <= 1;
  const selfHint = 'Impossible sur votre propre compte.';
  const adminOnly = 'Réservé aux administrateurs.';
  const protectedAdmin = !meAdmin && user.is_admin;   // un non-administrateur ne modifie pas un administrateur (API : 403)
  return [
    { key: 'rights', label: 'Droits…' },
    { key: 'password', label: 'Réinitialiser le mot de passe…', disabled: self || user.auth_source === 'ldap' || user.auth_source === 'oidc' || protectedAdmin,
      hint: protectedAdmin ? adminOnly : user.auth_source === 'ldap' ? 'Compte de l’annuaire : mot de passe géré dans l’annuaire (AD/LDAP).' : user.auth_source === 'oidc' ? 'Compte d’entreprise : mot de passe géré par le fournisseur de connexion.' : 'Changez votre mot de passe depuis « Mon compte ».' },
    { key: 'unlock', label: 'Débloquer la connexion', disabled: !meAdmin, hint: adminOnly },
    ...(user.totp_enabled ? [{ key: 'reset-totp', label: 'Retirer la double authentification…', disabled: self || !meAdmin, hint: meAdmin ? selfHint : adminOnly }] : []),
    { key: 'toggle-active', label: user.is_active ? 'Désactiver le compte…' : 'Réactiver le compte', disabled: self || protectedAdmin,
      hint: protectedAdmin ? adminOnly : selfHint },
    { key: 'toggle-admin', label: user.is_admin ? 'Retirer les droits administrateur…' : 'Nommer administrateur…', disabled: self || !meAdmin,
      hint: meAdmin ? selfHint : adminOnly },
    { key: 'delete', label: 'Supprimer le compte…', disabled: self || lastAdmin || protectedAdmin,
      hint: protectedAdmin ? adminOnly : self ? selfHint : 'Dernier administrateur actif : nommez-en un autre avant de supprimer ce compte.' },
  ];
}

/** Mot de passe aléatoire lisible (sans caractères ambigus), généré dans le navigateur. */
export function generatePassword(length = 20) {
  const alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789-_.';
  const bytes = new Uint32Array(length);
  globalThis.crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => alphabet[b % alphabet.length]).join('');
}

const MIN_PASSWORD = 12;

// --- Page ------------------------------------------------------------------------------------------------------

export async function render({ api, state, main, params = {} }) {
  const view = { users: [], query: params.q || '', filter: 'all', highlight: null };
  const msg = h('div', { 'aria-live': 'polite' });
  const chipsHost = h('div');
  const listHost = h('div', {}, loadingState('Chargement des comptes…'));
  // Sélection multiple (comptes affichés ; son propre compte n'est jamais sélectionnable).
  const checked = new Set();
  let anchor = null;                   // dernier compte coché ou décoché (point de départ de Maj + clic)
  let selectable = [];                 // comptes affichés et sélectionnables, dans l'ordre affiché
  const gesture = (id, mode) => {
    anchor = applySelection(checked, selectable, id, { mode, anchor });
    draw();
    listHost.querySelector(`tr[data-user="${id}"]`)?.focus();
  };
  // Ctrl/Cmd + A (tous les comptes affichés, sauf le sien) et Échap (vider), focus dans la liste.
  listHost.addEventListener('keydown', (e) => {
    if (isSelectAll(e) && selectable.length) {
      e.preventDefault();
      selectable.forEach((id) => checked.add(id));
      draw();
      announce(`${selectable.length} compte${selectable.length > 1 ? 's' : ''} sélectionné${selectable.length > 1 ? 's' : ''}.`);
    } else if (e.key === 'Escape' && checked.size && !e.defaultPrevented) {
      e.preventDefault();
      checked.clear();
      anchor = null;
      draw();
      announce('Sélection vidée.');
    }
  });
  const bulkHost = h('div', { hidden: true });
  const bulkMsg = h('div', { 'aria-live': 'polite' });
  const search = h('input', { type: 'search', id: 'user-search', placeholder: 'Identifiant, e-mail ou groupe…', autocomplete: 'off',
    'aria-controls': 'users-table', value: view.query });
  search.addEventListener('input', () => { view.query = search.value; draw(); });

  function notify(kind, text) { formMessage(msg, kind, text); announce(text); }

  const newBtn = h('button', { type: 'button', class: 'btn btn-primary requires-online', id: 'user-new',
    onclick: () => createDialog(api, state.me, async (user) => { view.highlight = user.id; await load(); }, notify) },
  icon('user', { size: 16 }), 'Nouveau compte');

  replace(main, pageHeader('Utilisateurs', newBtn,
    h('p', { class: 'page-sub' }, 'Comptes de connexion, rôle global et état. Les accès aux dossiers se gèrent dans « Dossiers et droits » et dans ',
      h('a', { href: '#/admin/groups' }, 'Groupes'), '.')),
  msg,
  h('div', { class: 'toolbar', role: 'search' }, h('label', { for: search.id }, icon('search', { size: 16 }), 'Rechercher'), search),
  chipsHost, bulkMsg, bulkHost, listHost,
  h('p', { class: 'help' }, 'Clic droit sur une ligne, ou touche Menu / Maj+F10 quand elle a le focus, pour ses actions ; elles sont aussi dans le bouton « Actions ».'),
  h('details', { class: 'card rules' }, h('summary', {}, 'Désactiver ou supprimer ?'), h('ul', {},
    h('li', {}, 'Désactiver : la personne ne peut plus se connecter, ses sessions sont fermées et ses tokens refusés ; tout est conservé et revient à la réactivation.'),
    h('li', {}, 'Supprimer : définitif. Sessions, tokens, accès directs et appartenances aux groupes sont effacés ; les médias importés restent, sans auteur ; le journal d’audit garde la trace des actions.'))),
  h('p', { class: 'help' }, '« Trop de tentatives » à la connexion : un administrateur rend l’accès tout de suite avec « Débloquer la connexion ».'),
  h('p', { class: 'help' }, 'Sessions et tokens des autres comptes : l’API ne permet pas de les lister ; désactiver un compte ferme ses sessions et bloque ses tokens.'));

  async function load() {
    try { view.users = await api.users(); } catch (err) {
      replace(listHost, errorState(err, { onRetry: load, what: 'les comptes' }));
      replace(chipsHost);
      return;
    }
    draw();
  }

  function draw() {
    const counts = countUsers(view.users);
    replace(chipsHost, h('ul', { class: 'chips', 'aria-label': 'Filtrer les comptes' }, USER_FILTERS.map((f) => h('li', {},
      h('button', { type: 'button', class: 'chip', 'aria-pressed': String(view.filter === f.key), 'data-filter': f.key,
        onclick: () => { view.filter = f.key; draw(); chipsHost.querySelector(`[data-filter="${f.key}"]`)?.focus(); } },
      f.label, h('strong', {}, String(counts[f.key])))))));
    if (!view.users.length) { replace(listHost, stateBox({ kind: 'empty', title: 'Aucun compte' })); return; }
    const shown = filterUsers(view.users, view);
    if (!shown.length) {
      checked.clear();
      renderBulkBar(bulkHost, { count: 0 });
      replace(listHost, stateBox({ kind: 'empty', title: 'Aucun compte ne correspond',
        message: 'Modifiez la recherche ou choisissez un autre filtre.',
        actions: [h('button', { type: 'button', class: 'btn', onclick: () => { view.query = ''; view.filter = 'all'; search.value = ''; draw(); } }, 'Tout afficher')] }));
      return;
    }
    const activeAdmins = view.users.filter((u) => u.is_admin && u.is_active).length;
    selectable = shown.filter((u) => u.id !== state.me.id).map((u) => u.id);
    pruneSelection(checked, selectable);
    if (anchor && !selectable.includes(anchor)) anchor = null;
    const allBox = selectAllCheckbox('Sélectionner tous les comptes affichés', selectionState(selectable, checked), (on) => {
      for (const id of selectable) { if (on) checked.add(id); else checked.delete(id); }
      draw();
    });
    replace(listHost, h('div', { class: 'table-wrap' }, h('table', { id: 'users-table', class: 'users-table' },
      h('caption', {}, `${shown.length} compte${shown.length > 1 ? 's' : ''}${shown.length !== view.users.length ? ` sur ${view.users.length}` : ''}`),
      h('thead', {}, h('tr', {}, h('th', { scope: 'col', class: 'check-cell' }, allBox),
        ['Compte', 'État', 'Rôle global', 'Groupes', 'Dernière connexion', 'Créé le', 'Actions'].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', {}, shown.map((u) => row(u, activeAdmins))))));
    drawBulk(shown);
    if (view.highlight) {
      listHost.querySelector(`tr[data-user="${view.highlight}"]`)?.focus();
      view.highlight = null;
    }
  }

  function row(u, activeAdmins) {
    const self = u.id === state.me.id;
    const items = userActions(u, { meId: state.me.id, activeAdmins, meAdmin: state.me.is_admin });
    const openMenu = (pos, returnFocus) => openContextMenu({ ...pos, label: `Actions pour ${u.username}`, returnFocus,
      items: items.map((it) => ({ label: it.label, disabled: it.disabled, hint: it.hint, action: () => run(it.key, u) })) });
    const menuBtn = h('button', { type: 'button', class: 'btn btn-small', 'aria-haspopup': 'menu', 'data-actions': u.id,
      'aria-label': `Actions pour ${u.username}`, onclick: (e) => openMenu(menuAnchor(e.currentTarget), e.currentTarget) },
    'Actions', icon('menu', { size: 14 }));
    const box = rowCheckbox(`Sélectionner ${u.username}`, checked.has(u.id), (on, e) => {
      if (e?.shiftKey && anchor) applySelection(checked, selectable, u.id, { mode: 'range', anchor });
      else { if (on) checked.add(u.id); else checked.delete(u.id); anchor = u.id; }
      draw();
      listHost.querySelector(`.row-check[data-id="${u.id}"]`)?.focus();
    }, { disabled: self, title: self ? 'Votre propre compte ne peut pas faire partie d’une action groupée.' : null });
    box.dataset.id = u.id;
    const tr = h('tr', { tabindex: '-1', 'data-user': u.id, class: [u.is_active ? null : 'is-muted', checked.has(u.id) ? 'is-checked' : null].filter(Boolean).join(' ') || null },
      h('td', { class: 'check-cell' }, box),
      h('th', { scope: 'row' }, h('span', { class: 'user-email' }, u.username), self ? [' ', h('span', { class: 'badge badge-plain' }, 'Vous')] : null,
        u.email && u.email !== u.username ? h('div', { class: 'help' }, u.email) : null),
      h('td', {}, h('span', { class: `badge badge-${u.is_active ? 'ok' : 'error'}` }, u.is_active ? 'Actif' : 'Désactivé'),
        u.must_change_password ? [' ', h('span', { class: 'badge badge-warn', title: 'Mot de passe initial ou réinitialisé : à changer à la prochaine connexion' }, 'Mot de passe à changer')] : null,
        u.auth_source === 'ldap' ? [' ', h('span', { class: 'badge badge-plain', title: 'Compte synchronisé depuis l’annuaire AD/LDAP : connexion avec le mot de passe de l’annuaire' }, 'Annuaire')] : null,
        u.auth_source === 'oidc' ? [' ', h('span', { class: 'badge badge-plain', title: 'Connexion par le fournisseur d’identité de l’entreprise' }, 'Entreprise')] : null,
        u.totp_enabled ? [' ', h('span', { class: 'badge badge-plain', title: 'Un code de téléphone est demandé à la connexion' }, 'Double authentification')] : null,
        u.ldap_missing_since ? [' ', h('span', { class: 'badge badge-warn', title: `Absent de l’annuaire depuis le ${formatDate(u.ldap_missing_since)}` }, 'Absent de l’annuaire')] : null),
      h('td', {}, u.is_admin ? h('span', { class: 'badge badge-admin' }, 'Administrateur') : 'Utilisateur'),
      h('td', {}, u.groups?.length ? groupChips(u.groups) : h('span', { class: 'help' }, 'Aucun')),
      h('td', {}, u.last_login_at ? formatDate(u.last_login_at) : h('span', { class: 'help' }, 'Jamais')),
      h('td', {}, formatDate(u.created_at)),
      h('td', {}, menuBtn));
    tr.addEventListener('contextmenu', (e) => { e.preventDefault(); openMenu({ x: e.clientX, y: e.clientY }, menuBtn); });
    tr.addEventListener('mousedown', (e) => { if (e.shiftKey) e.preventDefault(); });      // pas de sélection de texte
    tr.addEventListener('click', (e) => {              // Ctrl/Cmd + clic : cocher / décocher ; Maj + clic : plage
      const mode = clickMode(e);
      if (!mode || self || e.target.closest('a, button, .row-check')) return;
      e.preventDefault();
      gesture(u.id, mode);
    });
    tr.addEventListener('keydown', (e) => {
      if (e.key === 'ContextMenu' || (e.shiftKey && e.key === 'F10')) { e.preventDefault(); openMenu(menuAnchor(tr), tr); }
      else if (e.key === ' ' && e.target === tr && !self) { e.preventDefault(); gesture(u.id, e.shiftKey ? 'range' : 'toggle'); }
    });
    return tr;
  }

  function bulkReport(result, verb) {
    const nameOf = (id) => view.users.find((x) => x.id === id)?.username ?? id;
    const { kind, text, reasons } = summarizeBulk(result, { verb, one: 'compte', many: 'comptes', nameOf });
    replace(bulkMsg, h('p', { class: `form-msg form-msg-${kind === 'ok' ? 'ok' : 'error'}`, role: kind === 'ok' ? 'status' : 'alert' }, text), failureDetails(reasons));
    announce(text);
  }

  function drawBulk(shown) {
    const chosen = shown.filter((u) => checked.has(u.id));
    const toDisable = chosen.filter((u) => u.is_active);
    const toEnable = chosen.filter((u) => !u.is_active);
    const after = async () => { checked.clear(); await load(); };
    renderBulkBar(bulkHost, { count: chosen.length, noun: 'compte', onClear: () => { checked.clear(); draw(); },
      actions: [
        h('button', { type: 'button', class: 'btn btn-small requires-online', disabled: !toDisable.length, onclick: async () => {
          const ok = await confirmDialog({ title: `Désactiver ${toDisable.length} compte${toDisable.length > 1 ? 's' : ''} ?`, confirmLabel: 'Désactiver',
            consequences: ['Leurs sessions sont fermées immédiatement et leurs tokens refusés.', 'Droits, groupes et historique sont conservés : la réactivation les rétablit.'] });
          if (!ok) return;
          bulkReport(await runEach(toDisable.map((u) => u.id), (id) => api.updateUser(id, { is_active: false })), 'désactivé');
          await after();
        } }, `Désactiver${toDisable.length ? ` (${toDisable.length})` : ''}`),
        h('button', { type: 'button', class: 'btn btn-small requires-online', disabled: !toEnable.length, onclick: async () => {
          bulkReport(await runEach(toEnable.map((u) => u.id), (id) => api.updateUser(id, { is_active: true })), 'réactivé');
          await after();
        } }, `Réactiver${toEnable.length ? ` (${toEnable.length})` : ''}`),
        h('button', { type: 'button', class: 'btn btn-danger btn-small requires-online', onclick: async () => {
          const n = chosen.length;
          const admins = chosen.filter((u) => u.is_admin).length;
          const ok = await typedConfirmDialog({ title: `Supprimer définitivement ${n} compte${n > 1 ? 's' : ''} ?`,
            message: 'Action irréversible. Pour seulement couper l’accès en gardant tout, choisissez plutôt « Désactiver ».',
            consequences: [`${n} compte${n > 1 ? 's' : ''} : ${chosen.slice(0, 8).map((u) => u.username).join(', ')}${n > 8 ? '…' : ''}.`,
              admins ? `${admins} administrateur${admins > 1 ? 's' : ''} parmi eux ; le dernier administrateur actif est toujours conservé.` : null,
              'Sessions, tokens, accès directs et appartenances aux groupes sont effacés ; médias et journal d’audit conservés.'].filter(Boolean),
            word: 'SUPPRIMER', confirmLabel: `Supprimer ${n} compte${n > 1 ? 's' : ''}` });
          if (!ok) return;
          let result;
          try { result = await api.deleteUsers(chosen.map((u) => u.id)); } catch (err) { formMessage(bulkMsg, 'error', `Suppression impossible : ${err.message}`); return; }
          bulkReport(result, 'supprimé');
          await after();
        } }, `Supprimer (${chosen.length})…`),
      ] });
  }

  async function update(u, body, success) {
    try { await api.updateUser(u.id, body); notify('ok', success); await load(); }
    catch (err) { notify('error', err.message); }
  }

  async function run(key, u) {
    closeContextMenu({ restoreFocus: false });
    if (key === 'rights') { showRights(api, state.me, u, notify); return; }
    if (key === 'password') { resetPassword(api, u, notify); return; }
    if (key === 'unlock') {          // « Trop de tentatives. Réessayez dans 14 min. » : accès rendu tout de suite
      try {
        const { was_blocked: blocked } = await api.unlockUser(u.id);
        notify('ok', blocked ? `Connexion de ${u.username} débloquée : nouvel essai possible tout de suite.` : `La connexion de ${u.username} n’était pas bloquée.`);
      } catch (err) { notify('error', err.message); }
      return;
    }
    if (key === 'reset-totp') {
      if (!await confirmDialog({ title: `Retirer la double authentification de ${u.username} ?`, confirmLabel: 'Retirer',
        consequences: ['À faire seulement si cette personne a perdu son téléphone et ses codes de secours : vérifiez que la demande vient bien d’elle.',
          'Ses sessions sont fermées. Son mot de passe suffira, sauf si la double authentification est obligatoire : elle devra alors la réactiver.'] })) return;
      try { await api.resetTotp(u.id); notify('ok', `Double authentification de ${u.username} retirée.`); await load(); } catch (err) { notify('error', err.message); }
      return;
    }
    if (key === 'toggle-active') {
      if (u.is_active && !await confirmDialog({ title: `Désactiver ${u.username} ?`, confirmLabel: 'Désactiver',
        consequences: ['Toutes ses sessions sont fermées immédiatement.', 'Ses tokens d’API sont refusés tant que le compte est désactivé.',
          'Ses droits sur les dossiers et ses groupes sont conservés et reviendront à la réactivation.'] })) return;
      await update(u, { is_active: !u.is_active }, u.is_active ? `${u.username} désactivé.` : `${u.username} réactivé.`);
      return;
    }
    if (key === 'toggle-admin') {
      const ok = await confirmDialog({ title: u.is_admin ? `Retirer les droits administrateur à ${u.username} ?` : `Nommer ${u.username} administrateur ?`,
        confirmLabel: 'Confirmer', danger: !u.is_admin,
        consequences: u.is_admin ? ['Cette personne ne gardera que ses droits par dossier et ceux de ses groupes.', 'Ses tokens munis de la permission « Gérer les utilisateurs » cessent de fonctionner.']
          : ['Cette personne aura tous les droits sur tous les dossiers, les utilisateurs, les paramètres et le journal d’audit.'] });
      if (ok) await update(u, { is_admin: !u.is_admin }, u.is_admin ? `${u.username} n’est plus administrateur.` : `${u.username} est maintenant administrateur.`);
      return;
    }
    if (key === 'delete') {
      const ok = await typedConfirmDialog({ title: `Supprimer définitivement ${u.username} ?`,
        message: 'Cette action est irréversible. Pour seulement couper l’accès en gardant tout, choisissez plutôt « Désactiver ».',
        consequences: ['Ses sessions sont fermées et ses tokens d’API supprimés.',
          'Ses accès directs aux dossiers et ses appartenances aux groupes sont effacés.',
          'Les médias importés par ce compte restent dans la médiathèque, sans auteur.',
          'Le journal d’audit conserve la trace de ses actions.',
          'La même adresse pourra servir à créer un nouveau compte, sans rien récupérer.'],
        word: 'SUPPRIMER', confirmLabel: 'Supprimer le compte' });
      if (!ok) return;
      try { await api.deleteUser(u.id); notify('ok', `Compte ${u.username} supprimé.`); await load(); search.focus(); }
      catch (err) { notify('error', err.message); }
    }
  }

  await load();
}

// --- Création -----------------------------------------------------------------------------------------------

function createDialog(api, me, onCreated, notify) {
  const username = h('input', { type: 'text', id: 'new-user-username', required: true, autocomplete: 'off', autocapitalize: 'none',
    spellcheck: 'false', maxlength: '64' });
  const email = h('input', { type: 'email', id: 'new-user-email', autocomplete: 'off', maxlength: '254' });
  const password = h('input', { type: 'password', id: 'new-user-pw', required: true, autocomplete: 'new-password',
    minlength: String(MIN_PASSWORD), 'aria-describedby': 'new-user-pw-help' });
  const reveal = h('button', { type: 'button', class: 'btn btn-small', 'aria-pressed': 'false' }, 'Afficher');
  const setVisible = (on) => { password.type = on ? 'text' : 'password'; reveal.setAttribute('aria-pressed', String(on)); reveal.textContent = on ? 'Masquer' : 'Afficher'; };
  reveal.addEventListener('click', () => setVisible(password.type !== 'text'));
  const generate = h('button', { type: 'button', class: 'btn btn-small', onclick: () => {
    password.value = generatePassword();
    setVisible(true);
    announce('Mot de passe généré et affiché : copiez-le pour le transmettre.');
  } }, 'Générer');
  const admin = h('input', { type: 'checkbox', id: 'new-user-admin' });
  const groupsHost = h('div', { class: 'checks' }, loadingState('Chargement des groupes…'));
  const local = h('div', { 'aria-live': 'polite' });
  let groupBoxes = [];
  api.groups().then((groups) => {
    groupBoxes = groups.map((g) => h('input', { type: 'checkbox', value: g.id }));
    replace(groupsHost, groups.length ? groups.map((g, i) => h('label', {}, groupBoxes[i], g.name))
      : h('p', { class: 'help' }, 'Aucun groupe pour l’instant.'));
  }).catch(() => replace(groupsHost, h('p', { class: 'help' }, 'Groupes indisponibles : vous pourrez les attribuer ensuite depuis « Groupes ».')));

  let dialog;
  const save = h('button', { type: 'submit', class: 'btn btn-primary requires-online', form: 'new-user-form' }, 'Créer le compte');
  const form = h('form', { id: 'new-user-form', novalidate: true },
    field({ label: 'Identifiant', input: username, help: `Identifiant de connexion. ${USERNAME_HELP}` }),
    field({ label: 'E-mail (facultatif)', input: email, help: 'Contact ; permet aussi de se connecter.' }),
    h('div', { class: 'field' }, h('label', { for: password.id }, 'Mot de passe initial'),
      h('div', { class: 'input-row' }, password, reveal, generate),
      h('p', { class: 'help', id: 'new-user-pw-help' }, `${MIN_PASSWORD} caractères minimum. À transmettre par un canal sûr : la personne devra le changer à sa première connexion.`)),
    h('fieldset', {}, h('legend', {}, 'Groupes (accès hérités)'), groupsHost),
    me.is_admin ? h('div', { class: 'checks' }, h('label', { for: admin.id }, admin, 'Administrateur (tous les droits)')) : null,
    h('p', { class: 'help' }, 'Le compte reçoit les droits d’un compte ordinaire (vue Ingest et Activité, actions sur les médias selon les dossiers), modifiables ensuite par « Droits ».'),
    local);
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    [username, email, password].forEach((i) => i.removeAttribute('aria-invalid'));
    const value = username.value.trim().toLowerCase();
    const uerr = usernameError(value);
    if (uerr) { markInvalid(username, uerr); username.focus(); return; }
    if (email.value.trim() && !isEmail(email.value)) { markInvalid(email, 'Adresse e-mail invalide.'); email.focus(); return; }
    if (password.value.length < MIN_PASSWORD) { markInvalid(password, `Au moins ${MIN_PASSWORD} caractères.`); password.focus(); return; }
    if (admin.checked && !await confirmDialog({ title: `Créer ${value} comme administrateur ?`, confirmLabel: 'Créer l’administrateur',
      consequences: ['Ce compte aura tous les droits sur tous les dossiers, les utilisateurs et les paramètres.'] })) return;
    busy(save, true, 'Création…');
    try {
      const user = await api.createUser({ username: value, email: email.value.trim() || null, password: password.value, is_admin: admin.checked,
        group_ids: groupBoxes.filter((b) => b.checked).map((b) => b.value) });
      dialog.close();
      notify('ok', `Compte ${user.username} créé. Transmettez-lui le mot de passe initial par un canal sûr.`);
      await onCreated(user);
    } catch (err) {
      busy(save, false);
      if (err.kind === 'conflict') markInvalid(/e-mail/.test(err.message) ? email : username, err.message);
      formMessage(local, 'error', err.message);
    }
  });
  dialog = openDialog({ title: 'Nouveau compte', body: form,
    actions: [h('button', { type: 'button', class: 'btn', onclick: () => dialog.close() }, 'Annuler'), save] });
  username.focus();
}

// --- Mot de passe et droits -------------------------------------------------------------------------------------

function resetPassword(api, user, notify) {
  const input = h('input', { type: 'text', id: 'reset-pw', autocomplete: 'new-password', minlength: String(MIN_PASSWORD), class: 'mono' });
  const local = h('div', {});
  let dialog;
  const save = h('button', { type: 'button', class: 'btn btn-primary', onclick: async () => {
    if (input.value.length < MIN_PASSWORD) { markInvalid(input, `Au moins ${MIN_PASSWORD} caractères.`); input.focus(); return; }
    busy(save, true);
    try { await api.updateUser(user.id, { password: input.value }); dialog.close(); notify('ok', `Mot de passe de ${user.username} réinitialisé ; ses sessions sont fermées.`); }
    catch (err) { busy(save, false); formMessage(local, 'error', err.message); }
  } }, 'Réinitialiser');
  const gen = h('button', { type: 'button', class: 'btn btn-small', onclick: () => { input.value = generatePassword(); input.focus(); input.select(); } }, 'Générer');
  dialog = openDialog({ title: `Nouveau mot de passe pour ${user.username}`,
    body: h('div', {}, h('div', { class: 'field' }, h('label', { for: input.id }, 'Nouveau mot de passe'),
      h('div', { class: 'input-row' }, input, gen),
      h('p', { class: 'help' }, 'Ses sessions actuelles seront fermées et la personne devra changer ce mot de passe à sa prochaine connexion. Ses tokens sont refusés tant qu’elle ne l’a pas changé.')), local),
    actions: [h('button', { type: 'button', class: 'btn', onclick: () => dialog.close() }, 'Annuler'), save] });
  input.focus();
}

/** Tous les droits d'un compte dans une seule boîte de dialogue : « Dossiers » (accès effectifs et leur origine) et « Pages et actions »
 *  (droits attribués au compte ; ceux de ses groupes sont affichés, non modifiables). Son propre compte et un administrateur : lecture
 *  seule. Seuls les droits que la personne connectée a elle-même sont modifiables (l'API applique la même règle). */
async function showRights(api, me, user, notify) {
  const body = h('div', {}, loadingState('Chargement des droits…'));
  const local = h('div', { 'aria-live': 'polite' });
  const editing = !user.is_admin && user.id !== me.id;
  let dialog;
  let editor = null;
  let before = [];
  const save = h('button', { type: 'button', class: 'btn btn-primary requires-online', hidden: true, onclick: async () => {
    const after = editor.value();
    const removed = removedCaps(before, after);
    if (removed.length && !await confirmDialog({ title: `Retirer ${removed.length} droit${removed.length > 1 ? 's' : ''} à ${user.username} ?`,
      confirmLabel: 'Retirer', consequences: ['Les pages et actions correspondantes lui sont refusées dès sa prochaine requête.',
        'Les droits donnés par ses groupes restent.'] })) return;
    busy(save, true);
    try { await api.setUserCapabilities(user.id, after, editor.storages()); dialog.close(); notify('ok', `Droits de ${user.username} enregistrés.`); }
    catch (err) { busy(save, false); formMessage(local, 'error', err.message); }
  } }, 'Enregistrer');
  dialog = openDialog({ title: `Droits de ${user.username}`, body: h('div', { class: 'rights-dialog' }, local, body),
    actions: [h('button', { type: 'button', class: 'btn', 'data-autofocus': true, onclick: () => dialog.close() }, 'Fermer'), save] });
  try {
    const [catalog, access, caps, storages] = await Promise.all([api.capabilities(), api.userAccess(user.id),
      editing ? api.userCapabilities(user.id) : null, editing ? api.sendStorages() : []]);
    if (editing) {
      const fromGroups = (sources) => sources.filter((x) => x.type === 'group').map((x) => `le groupe « ${x.name} »`).join(', ');
      const pick = (items, idOf, direct) => Object.fromEntries(items.map((x) => [idOf(x), fromGroups(x.sources)]).filter(([id, from]) => from && !direct.includes(id)));
      before = caps.direct;
      editor = capabilityEditor(catalog, { selected: caps.direct, inherited: pick(caps.effective, (x) => x.key, caps.direct), editable: editableCaps(me, catalog), idPrefix: 'ucap',
        storages, selectedStorages: caps.send_storages || [], inheritedStorages: pick(caps.send_storages_effective || [], (x) => x.id, caps.send_storages || []) });
    }
    const folders = h('div', {}, accessTable(access),
      h('p', { class: 'help' }, 'Pour changer l’accès à un dossier : ', h('a', { href: '#/folders', onclick: () => dialog.close() }, 'page Dossiers'), ', ou l’un de ses groupes.'),
      h('details', {}, h('summary', {}, 'Comment ces droits sont calculés'), h('ul', {}, RULES_HELP.map((t) => h('li', {}, t)))));
    const tools = editing ? editor.element : h('div', {}, h('p', { class: 'notice' }, user.is_admin ? 'Administrateur : il a déjà tous les droits.' : 'Vos propres droits sont modifiés par un administrateur.'),
      user.is_admin ? null : capabilityList(catalog, access.capabilities || []));
    replace(body, h('p', { class: 'rights-groups' }, 'Groupes : ', groupChips(access.groups)),
      tabbed([{ id: 'folders', label: 'Dossiers', node: folders }, { id: 'tools', label: 'Pages et actions', node: tools }],
        { label: 'Droits', onSelect: (id) => { save.hidden = !(editing && id === 'tools'); } }));
  } catch (err) { replace(body, errorState(err, { onRetry: () => { dialog.close(); showRights(api, me, user, notify); }, what: 'les droits' })); }
}
