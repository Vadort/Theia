// Administration des groupes (administrateurs ; l'API l'exige aussi) — même présentation que la page Utilisateurs :
// recherche et filtres, liste avec sélection multiple (suppression groupée confirmée), menu « Actions » (bouton,
// clic droit, touche Menu ou Maj+F10), création dans une boîte de dialogue. « Gérer » ouvre la fiche du groupe :
// nom, membres et accès par dossier (les membres héritent des accès du groupe ; règles : access.js / API).
import { announce, busy, closeContextMenu, confirmDialog, errorState, field, formMessage, h, loadingState, markInvalid,
  menuAnchor, openContextMenu, openDialog, pageHeader, replace, stateBox, typedConfirmDialog } from '../dom.js';
import { ADVANCED_ROLES, LEVEL_ROLES, ROLE_HELP, ROLE_LABELS, formatDate } from '../format.js';
import { folderPath } from '../perm.js';
import { RULES_HELP } from '../access.js';
import { icon } from '../icons.js';
import { applySelection, clickMode, failureDetails, isSelectAll, pruneSelection, renderBulkBar, rowCheckbox, runEach, selectAllCheckbox,
  selectionState, summarizeBulk } from '../bulk.js';
import { capabilityEditor, editableCaps, removedCaps } from '../capabilities.js';
import { tabbed } from '../tabs.js';

// --- Logique sans DOM (testée dans tests/ui) ---------------------------------------------------------------

export const GROUP_FILTERS = [
  { key: 'all', label: 'Tous', test: () => true },
  { key: 'members', label: 'Avec membres', test: (g) => g.members > 0 },
  { key: 'empty', label: 'Sans membre', test: (g) => !g.members },
  { key: 'grants', label: 'Avec accès', test: (g) => g.grants > 0 },
  { key: 'nogrants', label: 'Sans accès', test: (g) => !g.grants },
];

/** Groupes correspondant au filtre et à la recherche (nom ou description, sans casse ni accents), triés par nom. */
export function filterGroups(groups, { query = '', filter = 'all' } = {}) {
  const norm = (s) => (s || '').normalize('NFD').replace(/\p{M}/gu, '').toLowerCase();
  const terms = norm(query).split(/\s+/).filter(Boolean);
  const f = GROUP_FILTERS.find((x) => x.key === filter) || GROUP_FILTERS[0];
  return groups.filter((g) => f.test(g) && terms.every((t) => norm(g.name).includes(t) || norm(g.description).includes(t)))
    .sort((a, b) => a.name.localeCompare(b.name, 'fr'));
}

export const countGroups = (groups) => Object.fromEntries(GROUP_FILTERS.map((f) => [f.key, groups.filter(f.test).length]));

/** Actions proposées pour un groupe (menu « Actions » et clic droit). */
export const groupActions = () => [
  { key: 'manage', label: 'Gérer les membres et les accès' },
  { key: 'rename', label: 'Renommer…' },
  { key: 'delete', label: 'Supprimer le groupe…', danger: true },
];

/** Conséquences d'une suppression (un ou plusieurs groupes), pour la confirmation. Fonction pure, testée. */
export function deleteConsequences(chosen) {
  const n = chosen.length;
  const members = chosen.reduce((s, g) => s + (g.members || 0), 0);
  const grants = chosen.reduce((s, g) => s + (g.grants || 0), 0);
  const names = `${chosen.slice(0, 8).map((g) => `« ${g.name} »`).join(', ')}${n > 8 ? '…' : ''}`;
  return [
    `${n > 1 ? `${n} groupes` : 'Groupe'} : ${names}.`,
    members ? `${members} appartenance${members > 1 ? 's' : ''} supprimée${members > 1 ? 's' : ''} : les membres perdent aussitôt les accès que ${n > 1 ? 'ces groupes' : 'ce groupe'} leur donnai${n > 1 ? 'ent' : 't'}${grants ? ` (${grants} accès par dossier)` : ''}.`
      : `Aucun membre : personne ne perd d’accès${grants ? ` (${grants} accès par dossier supprimé${grants > 1 ? 's' : ''})` : ''}.`,
    'Les comptes, leurs accès directs et leurs autres groupes ne sont pas modifiés.',
    'Cette action ne peut pas être annulée.',
  ];
}

const roleSelect = (value, labelText, id) => h('select', { id, 'aria-label': id ? null : labelText },
  h('optgroup', { label: 'Niveaux d’accès' }, LEVEL_ROLES.map((r) => h('option', { value: r, selected: r === value, title: ROLE_HELP[r] }, ROLE_LABELS[r]))),
  h('optgroup', { label: 'Rôles avancés' }, ADVANCED_ROLES.map((r) => h('option', { value: r, selected: r === value, title: ROLE_HELP[r] }, ROLE_LABELS[r]))));

// --- Page ------------------------------------------------------------------------------------------------------

export async function render({ api, state, main, params = {} }) {
  const view = { groups: [], users: [], query: params.q || '', filter: 'all', highlight: null, open: params.group || null };
  const msg = h('div', { 'aria-live': 'polite' });
  const chipsHost = h('div');
  const listHost = h('div', {}, loadingState('Chargement des groupes…'));
  const detailHost = h('div');
  const bulkHost = h('div', { hidden: true });
  const bulkMsg = h('div', { 'aria-live': 'polite' });
  const pathText = (id) => folderPath(state.folders, id).map((f) => f.name).join(' › ');
  // Sélection multiple (groupes affichés).
  const checked = new Set();
  let anchor = null;
  let selectable = [];
  const gesture = (id, mode) => {
    anchor = applySelection(checked, selectable, id, { mode, anchor });
    draw();
    listHost.querySelector(`tr[data-group-row="${id}"]`)?.focus();
  };
  listHost.addEventListener('keydown', (e) => {          // Ctrl/Cmd + A : tous les groupes affichés ; Échap : vider
    if (isSelectAll(e) && selectable.length) {
      e.preventDefault();
      selectable.forEach((id) => checked.add(id));
      draw();
      announce(`${selectable.length} groupe${selectable.length > 1 ? 's' : ''} sélectionné${selectable.length > 1 ? 's' : ''}.`);
    } else if (e.key === 'Escape' && checked.size && !e.defaultPrevented) {
      e.preventDefault();
      checked.clear();
      anchor = null;
      draw();
      announce('Sélection vidée.');
    }
  });
  const search = h('input', { type: 'search', id: 'group-search', placeholder: 'Nom ou description…', autocomplete: 'off',
    'aria-controls': 'groups-table', value: view.query });
  search.addEventListener('input', () => { view.query = search.value; draw(); });

  function notify(kind, text) { formMessage(msg, kind, text); announce(text); }

  const newBtn = h('button', { type: 'button', class: 'btn btn-primary requires-online', id: 'grp-new',
    onclick: () => groupDialog(api, null, async (g) => {
      view.highlight = g.id;
      view.open = g.id;
      await load();                                   // message une fois la liste à jour
      notify('ok', `Groupe « ${g.name} » créé : ajoutez des membres et attribuez-lui des accès.`);
    }) }, icon('users', { size: 16 }), 'Nouveau groupe');

  replace(main, pageHeader('Groupes', newBtn,
    h('p', { class: 'page-sub' }, 'Regroupez les personnes qui ont besoin des mêmes accès, puis attribuez ces accès au groupe sur les dossiers. Les comptes se gèrent dans ',
      h('a', { href: '#/admin/users' }, 'Utilisateurs'), '.')),
  msg,
  h('div', { class: 'toolbar', role: 'search' }, h('label', { for: search.id }, icon('search', { size: 16 }), 'Rechercher'), search),
  chipsHost, bulkMsg, bulkHost, listHost,
  h('p', { class: 'help' }, 'Clic droit sur une ligne, ou touche Menu / Maj+F10 quand elle a le focus, pour ses actions ; elles sont aussi dans le bouton « Actions ».'),
  detailHost,
  h('details', { class: 'card rules' }, h('summary', {}, 'Règles d’héritage des droits'), h('ul', {}, RULES_HELP.map((t) => h('li', {}, t)))));

  async function load() {
    try { [view.groups, view.users] = await Promise.all([api.groups(), api.users()]); } catch (err) {
      replace(listHost, errorState(err, { onRetry: load, what: 'les groupes' }));
      replace(chipsHost);
      renderBulkBar(bulkHost, { count: 0 });
      return;
    }
    draw();
    if (view.open && view.groups.some((g) => g.id === view.open)) await openGroup(view.open, false);
    else { view.open = null; replace(detailHost); }
  }

  function draw() {
    const counts = countGroups(view.groups);
    replace(chipsHost, h('ul', { class: 'chips', 'aria-label': 'Filtrer les groupes' }, GROUP_FILTERS.map((f) => h('li', {},
      h('button', { type: 'button', class: 'chip', 'aria-pressed': String(view.filter === f.key), 'data-filter': f.key,
        onclick: () => { view.filter = f.key; draw(); chipsHost.querySelector(`[data-filter="${f.key}"]`)?.focus(); } },
      f.label, h('strong', {}, String(counts[f.key])))))));
    if (!view.groups.length) {
      checked.clear();
      renderBulkBar(bulkHost, { count: 0 });
      replace(listHost, stateBox({ kind: 'empty', title: 'Aucun groupe',
        message: 'Un groupe donne les mêmes accès à plusieurs personnes : créez-en un, ajoutez des membres, puis attribuez-lui des accès sur les dossiers.',
        actions: [h('button', { type: 'button', class: 'btn btn-primary requires-online', onclick: () => newBtn.click() }, 'Créer un groupe')] }));
      return;
    }
    const shown = filterGroups(view.groups, view);
    if (!shown.length) {
      checked.clear();
      renderBulkBar(bulkHost, { count: 0 });
      replace(listHost, stateBox({ kind: 'empty', title: 'Aucun groupe ne correspond',
        message: 'Modifiez la recherche ou choisissez un autre filtre.',
        actions: [h('button', { type: 'button', class: 'btn', onclick: () => { view.query = ''; view.filter = 'all'; search.value = ''; draw(); } }, 'Tout afficher')] }));
      return;
    }
    selectable = shown.map((g) => g.id);
    pruneSelection(checked, selectable);
    if (anchor && !selectable.includes(anchor)) anchor = null;
    const allBox = selectAllCheckbox('Sélectionner tous les groupes affichés', selectionState(selectable, checked), (on) => {
      for (const id of selectable) { if (on) checked.add(id); else checked.delete(id); }
      draw();
    });
    replace(listHost, h('div', { class: 'table-wrap' }, h('table', { id: 'groups-table', class: 'users-table groups-table' },
      h('caption', {}, `${shown.length} groupe${shown.length > 1 ? 's' : ''}${shown.length !== view.groups.length ? ` sur ${view.groups.length}` : ''}`),
      h('thead', {}, h('tr', {}, h('th', { scope: 'col', class: 'check-cell' }, allBox),
        ['Groupe', 'Membres', 'Accès par dossier', 'Modifié le', 'Actions'].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', {}, shown.map(row)))));
    drawBulk(shown);
    if (view.highlight) {
      listHost.querySelector(`tr[data-group-row="${view.highlight}"]`)?.focus();
      view.highlight = null;
    }
  }

  function row(g) {
    const openMenu = (pos, returnFocus) => openContextMenu({ ...pos, label: `Actions pour le groupe ${g.name}`, returnFocus,
      items: groupActions(g).map((it) => ({ label: it.label, danger: it.danger, action: () => run(it.key, g) })) });
    const menuBtn = h('button', { type: 'button', class: 'btn btn-small', 'aria-haspopup': 'menu', 'data-actions': g.id,
      'aria-label': `Actions pour le groupe ${g.name}`, onclick: (e) => openMenu(menuAnchor(e.currentTarget), e.currentTarget) },
    'Actions', icon('menu', { size: 14 }));
    const manage = h('button', { type: 'button', class: 'btn btn-small', 'data-group': g.id, 'aria-pressed': String(view.open === g.id),
      'aria-label': `Gérer le groupe ${g.name}`, onclick: () => openGroup(g.id) }, 'Gérer');
    const box = rowCheckbox(`Sélectionner le groupe ${g.name}`, checked.has(g.id), (on, e) => {
      if (e?.shiftKey && anchor) applySelection(checked, selectable, g.id, { mode: 'range', anchor });
      else { if (on) checked.add(g.id); else checked.delete(g.id); anchor = g.id; }
      draw();
      listHost.querySelector(`.row-check[data-id="${g.id}"]`)?.focus();
    });
    box.dataset.id = g.id;
    const tr = h('tr', { tabindex: '-1', 'data-group-row': g.id, 'aria-current': view.open === g.id ? 'true' : null,
      class: [g.members ? null : 'is-muted', checked.has(g.id) ? 'is-checked' : null].filter(Boolean).join(' ') || null },
    h('td', { class: 'check-cell' }, box),
    h('th', { scope: 'row' }, h('span', {}, g.name), g.description ? h('div', { class: 'help' }, g.description) : null,
      h('div', { class: 'help group-meta', 'aria-hidden': 'true' },             // résumé affiché seulement sur écran étroit
        `${g.members ? `${g.members} membre${g.members > 1 ? 's' : ''}` : 'Aucun membre'} · ${g.grants ? `${g.grants} dossier${g.grants > 1 ? 's' : ''}` : 'aucun accès'}`)),
    h('td', {}, g.members ? `${g.members} membre${g.members > 1 ? 's' : ''}` : h('span', { class: 'badge badge-warn', title: 'Ce groupe ne donne d’accès à personne' }, 'Aucun membre')),
    h('td', {}, g.grants ? `${g.grants} dossier${g.grants > 1 ? 's' : ''}` : h('span', { class: 'help' }, 'Aucun accès')),
    h('td', {}, formatDate(g.updated_at)),
    h('td', { class: 'row-actions' }, manage, ' ', menuBtn));
    tr.addEventListener('contextmenu', (e) => { e.preventDefault(); openMenu({ x: e.clientX, y: e.clientY }, menuBtn); });
    tr.addEventListener('mousedown', (e) => { if (e.shiftKey) e.preventDefault(); });
    tr.addEventListener('click', (e) => {              // Ctrl/Cmd + clic : cocher / décocher ; Maj + clic : plage
      const mode = clickMode(e);
      if (!mode || e.target.closest('a, button, .row-check')) return;
      e.preventDefault();
      gesture(g.id, mode);
    });
    tr.addEventListener('keydown', (e) => {
      if (e.key === 'ContextMenu' || (e.shiftKey && e.key === 'F10')) { e.preventDefault(); openMenu(menuAnchor(tr), tr); }
      else if (e.key === ' ' && e.target === tr) { e.preventDefault(); gesture(g.id, e.shiftKey ? 'range' : 'toggle'); }
      else if (e.key === 'Enter' && e.target === tr) { e.preventDefault(); openGroup(g.id); }
    });
    return tr;
  }

  function drawBulk(shown) {
    const chosen = shown.filter((g) => checked.has(g.id));
    renderBulkBar(bulkHost, { count: chosen.length, noun: 'groupe', onClear: () => { checked.clear(); draw(); },
      actions: [h('button', { type: 'button', class: 'btn btn-danger btn-small requires-online', id: 'groups-bulk-delete', onclick: async () => {
        // Sélection relue au clic, sur la liste à jour (jamais des noms d'avant un renommage ou une actualisation).
        const chosen = filterGroups(view.groups, view).filter((g) => checked.has(g.id));
        const n = chosen.length;
        if (!n) return;
        const ok = await typedConfirmDialog({ title: `Supprimer ${n} groupe${n > 1 ? 's' : ''} ?`,
          message: 'Les accès que ces groupes donnaient à leurs membres disparaissent aussitôt.',
          consequences: deleteConsequences(chosen), word: 'SUPPRIMER', confirmLabel: `Supprimer ${n} groupe${n > 1 ? 's' : ''}` });
        if (!ok) return;
        const result = await runEach(chosen.map((g) => g.id), (id) => api.deleteGroup(id));
        const nameOf = (id) => view.groups.find((x) => x.id === id)?.name ?? id;
        const { kind, text, reasons } = summarizeBulk(result, { verb: 'supprimé', one: 'groupe', many: 'groupes', nameOf });
        replace(bulkMsg, h('p', { class: `form-msg form-msg-${kind === 'ok' ? 'ok' : 'error'}`, role: kind === 'ok' ? 'status' : 'alert' }, text), failureDetails(reasons));
        announce(text);
        if (result.succeeded.includes(view.open)) view.open = null;
        checked.clear();
        await load();
        search.focus();
      } }, `Supprimer (${chosen.length})…`)] });
  }

  async function removeGroup(g, local) {
    const ok = await confirmDialog({ title: `Supprimer le groupe « ${g.name} » ?`, confirmLabel: 'Supprimer le groupe', danger: true,
      consequences: deleteConsequences([g]) });
    if (!ok) return;
    try {
      await api.deleteGroup(g.id);
      notify('ok', `Groupe « ${g.name} » supprimé.`);
      if (view.open === g.id) view.open = null;
      await load();
      search.focus();
    } catch (err) { (local ? formMessage(local, 'error', err.message) : notify('error', err.message)); }
  }

  async function run(key, g) {
    closeContextMenu({ restoreFocus: false });
    if (key === 'manage') { await openGroup(g.id); return; }
    if (key === 'rename') {
      groupDialog(api, g, async (r) => { view.highlight = g.id; await load(); notify('ok', `Groupe « ${r.name} » enregistré.`); });
      return;
    }
    if (key === 'delete') await removeGroup(g, null);
  }

  // --- Fiche d'un groupe : nom, membres, accès par dossier -------------------------------------------------------
  async function openGroup(id, focus = true) {
    view.open = id;
    listHost.querySelectorAll('[data-group]').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.group === id)));
    listHost.querySelectorAll('tr[data-group-row]').forEach((tr) => (tr.dataset.groupRow === id ? tr.setAttribute('aria-current', 'true') : tr.removeAttribute('aria-current')));
    replace(detailHost, h('section', { class: 'card group-detail' }, loadingState('Chargement du groupe…')));
    let g;
    try { g = await api.group(id); } catch (err) {
      replace(detailHost, h('section', { class: 'card group-detail' }, errorState(err, { onRetry: () => openGroup(id), what: 'le groupe' })));
      return;
    }
    const local = h('div', { 'aria-live': 'polite' });
    const refresh = async (text) => { await load(); if (text) notify('ok', text); };
    const fail = (err) => formMessage(local, 'error', err.message);

    // Nom et description
    const name = h('input', { type: 'text', id: 'grp-edit-name', maxlength: '100', value: g.name });
    const description = h('input', { type: 'text', id: 'grp-edit-desc', maxlength: '500', value: g.description || '' });
    const save = h('button', { type: 'submit', class: 'btn requires-online' }, 'Enregistrer');
    const editForm = h('form', { class: 'inline-form', novalidate: true },
      field({ label: 'Nom', input: name }), field({ label: 'Description', input: description }), save);
    editForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      name.removeAttribute('aria-invalid');
      if (!name.value.trim()) { markInvalid(name, 'Saisissez un nom.'); name.focus(); return; }
      busy(save, true);
      try { const r = await api.updateGroup(id, { name: name.value, description: description.value }); await refresh(`Groupe « ${r.name} » enregistré.`); }
      catch (err) { busy(save, false); if (err.fields?.name) markInvalid(name, err.fields.name); fail(err); }
    });

    // Membres
    const memberIds = new Set(g.member_list.map((m) => m.user_id));
    const candidates = view.users.filter((u) => !memberIds.has(u.id)).sort((a, b) => a.username.localeCompare(b.username, 'fr'));
    const who = h('select', { id: 'grp-add-member' }, h('option', { value: '' }, candidates.length ? 'Choisir un compte…' : 'Tous les comptes sont membres'),
      candidates.map((u) => h('option', { value: u.id }, `${u.username}${u.is_active ? '' : ' (désactivé)'}`)));
    const addMember = h('form', { class: 'inline-form', novalidate: true }, field({ label: 'Ajouter un membre', input: who }),
      h('button', { type: 'submit', class: 'btn btn-primary requires-online', disabled: !candidates.length }, 'Ajouter'));
    addMember.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (!who.value) { markInvalid(who, 'Choisissez un compte.'); who.focus(); return; }
      const username = view.users.find((u) => u.id === who.value)?.username;
      try { await api.addGroupMember(id, who.value); await refresh(`${username} ajouté au groupe « ${g.name} » : il hérite de ses accès.`); }
      catch (err) { fail(err); }
    });
    const members = g.member_list.length ? h('div', { class: 'table-wrap' }, h('table', { class: 'users-table' },
      h('caption', { class: 'visually-hidden' }, `Membres du groupe ${g.name}`),
      h('thead', {}, h('tr', {}, ['Membre', 'Compte', 'Ajouté le', 'Actions'].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', {}, g.member_list.map((m) => h('tr', { class: m.is_active ? null : 'is-muted' },
        h('th', { scope: 'row' }, m.username, m.email && m.email !== m.username ? h('div', { class: 'help' }, m.email) : null),
        h('td', {}, h('span', { class: `badge badge-${m.is_active ? 'ok' : 'error'}` }, m.is_active ? 'Actif' : 'Désactivé'),
          m.is_admin ? [' ', h('span', { class: 'badge badge-admin' }, 'Administrateur')] : null),
        h('td', {}, formatDate(m.added_at)),
        h('td', {}, h('button', { type: 'button', class: 'btn btn-small requires-online', 'aria-label': `Retirer ${m.username} du groupe`, onclick: async () => {
          const ok = await confirmDialog({ title: `Retirer ${m.username} du groupe « ${g.name} » ?`, confirmLabel: 'Retirer',
            consequences: ['Cette personne perd aussitôt les accès que ce groupe lui donnait.', 'Ses accès directs et ceux de ses autres groupes sont conservés.'] });
          if (!ok) return;
          try { await api.removeGroupMember(id, m.user_id); await refresh(`${m.username} retiré du groupe « ${g.name} ».`); } catch (err) { fail(err); }
        } }, 'Retirer')))))))
      : stateBox({ kind: 'empty', title: 'Aucun membre', message: 'Ajoutez des comptes : ils hériteront des accès du groupe.' });

    // Accès par dossier
    const folders = [...state.folders].sort((a, b) => pathText(a.id).localeCompare(pathText(b.id), 'fr'));
    const grantRows = g.grant_list.map((gr) => {
      const sel = roleSelect(gr.role, `Accès du groupe sur ${gr.folder_name}`);
      sel.addEventListener('change', async () => {
        try { await api.setGroupGrant(gr.folder_id, id, sel.value); await refresh(`Accès du groupe « ${g.name} » sur « ${gr.folder_name} » : ${ROLE_LABELS[sel.value]}.`); }
        catch (err) { sel.value = gr.role; fail(err); }
      });
      return h('tr', {}, h('th', { scope: 'row' }, h('a', { href: `#/admin/folders?id=${gr.folder_id}` }, pathText(gr.folder_id) || gr.folder_name)),
        h('td', {}, sel), h('td', {}, formatDate(gr.updated_at)),
        h('td', {}, h('button', { type: 'button', class: 'btn btn-small requires-online', 'aria-label': `Retirer l’accès sur ${gr.folder_name}`, onclick: async () => {
          const ok = await confirmDialog({ title: `Retirer l’accès du groupe « ${g.name} » sur « ${gr.folder_name} » ?`, confirmLabel: 'Retirer',
            consequences: [`Les ${g.members} membre(s) perdent ce que cet accès leur donnait (sous-dossiers compris), sauf accès hérité d’un dossier parent ou venant d’ailleurs.`] });
          if (!ok) return;
          try { await api.removeGroupGrant(gr.folder_id, id); await refresh(`Accès retiré sur « ${gr.folder_name} ».`); } catch (err) { fail(err); }
        } }, 'Retirer')));
    });
    const folderSel = h('select', { id: 'grp-grant-folder' }, h('option', { value: '' }, 'Choisir un dossier…'),
      folders.map((f) => h('option', { value: f.id }, pathText(f.id))));
    const role = roleSelect('reader', 'Accès à attribuer', 'grp-grant-role');
    const addGrant = h('form', { class: 'inline-form', novalidate: true },
      field({ label: 'Dossier', input: folderSel }), field({ label: 'Accès', input: role }),
      h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Attribuer'));
    addGrant.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (!folderSel.value) { markInvalid(folderSel, 'Choisissez un dossier.'); folderSel.focus(); return; }
      const f = state.folders.find((x) => x.id === folderSel.value);
      try { await api.setGroupGrant(folderSel.value, id, role.value); await refresh(`Groupe « ${g.name} » : ${ROLE_LABELS[role.value]} sur « ${f?.name} » et ses sous-dossiers.`); }
      catch (err) { fail(err); }
    });

    // Droits sur les outils et les actions, donnés à tous les membres
    const capHost = h('div', {}, loadingState('Chargement des droits…'));
    const capSave = h('button', { type: 'button', class: 'btn btn-primary requires-online', disabled: true }, 'Enregistrer les droits');
    Promise.all([api.capabilities(), api.sendStorages()]).then(([catalog, storages]) => {
      const editor = capabilityEditor(catalog, { selected: g.capabilities || [], editable: editableCaps(state.me, catalog), idPrefix: 'gcap',
        storages, selectedStorages: g.send_storages || [] });
      replace(capHost, editor.element);
      capSave.disabled = false;
      capSave.onclick = async () => {
        const after = editor.value();
        const removed = removedCaps(g.capabilities || [], after);
        if (removed.length && !await confirmDialog({ title: `Retirer ${removed.length} droit${removed.length > 1 ? 's' : ''} au groupe « ${g.name} » ?`,
          confirmLabel: 'Retirer', consequences: [`Les ${g.members} membre(s) les perdent, sauf s’ils les ont directement ou par un autre groupe.`] })) return;
        busy(capSave, true);
        try { await api.setGroupCapabilities(id, after, editor.storages()); await refresh(`Droits du groupe « ${g.name} » enregistrés.`); }
        catch (err) { busy(capSave, false); fail(err); }
      };
    }).catch((err) => replace(capHost, errorState(err, { what: 'les droits' })));

    const close = h('button', { type: 'button', class: 'btn btn-small', onclick: () => {
      view.open = null;
      replace(detailHost);
      draw();
      listHost.querySelector(`[data-group="${id}"]`)?.focus();
    } }, 'Fermer');
    const del = h('button', { type: 'button', class: 'btn btn-danger requires-online', onclick: () => removeGroup(g, local) }, 'Supprimer le groupe');

    replace(detailHost, h('section', { class: 'card group-detail', 'aria-labelledby': 'h-grp-detail' },
      h('div', { class: 'group-detail-head' }, h('h2', { id: 'h-grp-detail', tabindex: '-1' }, `Groupe « ${g.name} »`), close),
      h('p', { class: 'help' }, `${g.members} membre${g.members > 1 ? 's' : ''} · ${g.grants} accès par dossier · créé le ${formatDate(g.created_at)}`),
      local, editForm,
      tabbed([
        { id: 'members', label: `Membres (${g.members})`, node: h('div', {}, members, addMember) },
        { id: 'folders', label: `Dossiers (${g.grants})`, node: h('div', {},
          h('p', { class: 'help' }, 'Un accès s’applique au dossier et à ses sous-dossiers ; les membres le cumulent avec leurs autres accès (le plus permissif l’emporte). « Interdit » pour un groupe n’annule que ce que ce groupe donnait.'),
          grantRows.length ? h('div', { class: 'table-wrap' }, h('table', {}, h('caption', { class: 'visually-hidden' }, 'Accès du groupe'),
            h('thead', {}, h('tr', {}, ['Dossier', 'Accès', 'Modifié le', 'Actions'].map((c) => h('th', { scope: 'col' }, c)))), h('tbody', {}, grantRows)))
            : stateBox({ kind: 'empty', title: 'Aucun accès', message: 'Ce groupe ne donne encore aucun droit.' }),
          addGrant) },
        { id: 'tools', label: 'Pages et actions', node: h('div', {},
          h('p', { class: 'help' }, 'Donnés à tous les membres, en plus de leurs propres droits. Une action sur un média demande aussi le droit correspondant sur son dossier.'),
          capHost, h('div', { class: 'actions' }, capSave)) },
      ], { label: 'Fiche du groupe', selected: view.tab, onSelect: (t) => { view.tab = t; } }),
      h('div', { class: 'actions' }, del)));
    if (focus) detailHost.querySelector('#h-grp-detail')?.focus();
  }

  await load();
  return () => closeContextMenu({ restoreFocus: false });
}

// --- Création et renommage --------------------------------------------------------------------------------------

function groupDialog(api, group, onSaved) {
  const name = h('input', { type: 'text', id: 'grp-name', maxlength: '100', autocomplete: 'off', required: true, value: group?.name || '' });
  const description = h('input', { type: 'text', id: 'grp-desc', maxlength: '500', autocomplete: 'off', value: group?.description || '' });
  const local = h('div', { 'aria-live': 'polite' });
  let dialog;
  const save = h('button', { type: 'submit', class: 'btn btn-primary requires-online', form: 'grp-form' }, group ? 'Enregistrer' : 'Créer le groupe');
  const form = h('form', { id: 'grp-form', novalidate: true },
    field({ label: 'Nom', input: name, help: 'Nom unique, visible dans les droits des dossiers et des comptes.' }),
    field({ label: 'Description (facultative)', input: description }), local);
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    name.removeAttribute('aria-invalid');
    if (!name.value.trim()) { markInvalid(name, 'Saisissez un nom.'); name.focus(); return; }
    busy(save, true, group ? 'Enregistrement…' : 'Création…');
    try {
      const body = { name: name.value, description: description.value };
      const g = group ? await api.updateGroup(group.id, body) : await api.createGroup(body);
      dialog.close();
      await onSaved(g);
    } catch (err) {
      busy(save, false);
      if (err.fields?.name) markInvalid(name, err.fields.name);
      formMessage(local, 'error', err.message);
    }
  });
  dialog = openDialog({ title: group ? `Renommer le groupe « ${group.name} »` : 'Nouveau groupe', body: form,
    actions: [h('button', { type: 'button', class: 'btn', onclick: () => dialog.close() }, 'Annuler'), save] });
  name.focus();
}
