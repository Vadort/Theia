// Administration des groupes (administrateurs ; l'API l'exige aussi) : créer, renommer, supprimer un groupe, gérer
// ses membres et ses accès par dossier. Les membres héritent des accès du groupe (règles : access.js / API).
import { announce, busy, confirmDialog, errorState, field, formMessage, h, loadingState, markInvalid, pageHeader, replace, stateBox } from '../dom.js';
import { ADVANCED_ROLES, LEVEL_ROLES, ROLE_HELP, ROLE_LABELS, formatDate } from '../format.js';
import { folderPath } from '../perm.js';
import { RULES_HELP } from '../access.js';

const roleSelect = (value, labelText, id) => h('select', { id, 'aria-label': id ? null : labelText },
  h('optgroup', { label: 'Niveaux d’accès' }, LEVEL_ROLES.map((r) => h('option', { value: r, selected: r === value, title: ROLE_HELP[r] }, ROLE_LABELS[r]))),
  h('optgroup', { label: 'Rôles avancés' }, ADVANCED_ROLES.map((r) => h('option', { value: r, selected: r === value, title: ROLE_HELP[r] }, ROLE_LABELS[r]))));

export async function render({ api, state, main, params, navigate }) {
  const msg = h('div', { 'aria-live': 'polite' });
  const listHost = h('div');
  const detailHost = h('div');
  replace(main, pageHeader('Groupes'),
    h('p', { class: 'help' }, 'Regroupez les personnes qui ont besoin des mêmes accès, puis attribuez ces accès au groupe sur les dossiers.'),
    h('details', { class: 'card rules' }, h('summary', {}, 'Règles d’héritage des droits'), h('ul', {}, RULES_HELP.map((t) => h('li', {}, t)))),
    msg, createForm(), listHost, detailHost);
  let users = [];
  let groups = [];
  const pathText = (id) => folderPath(state.folders, id).map((f) => f.name).join(' › ');

  function createForm() {
    const name = h('input', { type: 'text', id: 'grp-name', maxlength: '100', autocomplete: 'off' });
    const description = h('input', { type: 'text', id: 'grp-desc', maxlength: '500', autocomplete: 'off' });
    const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Créer le groupe');
    const local = h('div', {});
    const form = h('form', { class: 'card', novalidate: true, 'aria-labelledby': 'h-grp-new' }, h('h2', { id: 'h-grp-new' }, 'Nouveau groupe'),
      h('div', { class: 'inline-form' }, field({ label: 'Nom', input: name }), field({ label: 'Description (facultative)', input: description })), local, submit);
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      name.removeAttribute('aria-invalid');
      if (!name.value.trim()) { markInvalid(name, 'Saisissez un nom.'); name.focus(); return; }
      busy(submit, true, 'Création…');
      try {
        const g = await api.createGroup({ name: name.value, description: description.value });
        form.reset();
        formMessage(msg, 'ok', `Groupe « ${g.name} » créé : ajoutez des membres et attribuez-lui des accès.`);
        await load(g.id);
      } catch (err) {
        if (err.fields?.name) markInvalid(name, err.fields.name);
        formMessage(local, 'error', err.message);
      }
      busy(submit, false);
    });
    return form;
  }

  async function load(openId = params.group) {
    try { [groups, users] = await Promise.all([api.groups(), api.users()]); } catch (err) {
      replace(listHost, errorState(err, { onRetry: () => load(openId), what: 'les groupes' }));
      return;
    }
    replace(listHost, h('section', { 'aria-labelledby': 'h-grp-list' }, h('h2', { id: 'h-grp-list' }, 'Groupes existants'),
      groups.length ? h('div', { class: 'table-wrap' }, h('table', {},
        h('caption', {}, `${groups.length} groupe${groups.length > 1 ? 's' : ''}`),
        h('thead', {}, h('tr', {}, ['Nom', 'Description', 'Membres', 'Dossiers', ''].map((c) => h('th', { scope: 'col' }, c)))),
        h('tbody', {}, groups.map((g) => h('tr', { 'aria-current': g.id === openId ? 'true' : null },
          h('th', { scope: 'row' }, g.name), h('td', {}, g.description || '—'), h('td', { class: 'num' }, String(g.members)),
          h('td', { class: 'num' }, String(g.grants)),
          h('td', {}, h('button', { type: 'button', class: 'btn btn-small', 'data-group': g.id, onclick: () => openGroup(g.id) }, 'Gérer')))))))
        : stateBox({ kind: 'empty', title: 'Aucun groupe', message: 'Créez un groupe ci-dessus.' })));
    if (openId && groups.some((g) => g.id === openId)) await openGroup(openId, false);
    else replace(detailHost);
  }

  async function openGroup(id, focus = true) {
    replace(detailHost, loadingState('Chargement du groupe…'));
    let g;
    try { g = await api.group(id); } catch (err) {
      replace(detailHost, errorState(err, { onRetry: () => openGroup(id), what: 'le groupe' }));
      return;
    }
    const local = h('div', { 'aria-live': 'polite' });
    const refresh = async (text) => { if (text) { formMessage(msg, 'ok', text); announce(text); } await load(id); };
    const fail = (err) => formMessage(local, 'error', err.message);

    // Nom et description
    const name = h('input', { type: 'text', id: 'grp-edit-name', maxlength: '100', value: g.name });
    const description = h('input', { type: 'text', id: 'grp-edit-desc', maxlength: '500', value: g.description || '' });
    const save = h('button', { type: 'submit', class: 'btn requires-online' }, 'Enregistrer');
    const editForm = h('form', { class: 'inline-form', novalidate: true },
      field({ label: 'Nom', input: name }), field({ label: 'Description', input: description }), save);
    editForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (!name.value.trim()) { markInvalid(name, 'Saisissez un nom.'); name.focus(); return; }
      busy(save, true);
      try { const r = await api.updateGroup(id, { name: name.value, description: description.value }); await refresh(`Groupe « ${r.name} » enregistré.`); }
      catch (err) { busy(save, false); if (err.fields?.name) markInvalid(name, err.fields.name); fail(err); }
    });

    // Membres
    const memberIds = new Set(g.member_list.map((m) => m.user_id));
    const candidates = users.filter((u) => !memberIds.has(u.id));
    const who = h('select', { id: 'grp-add-member' }, h('option', { value: '' }, 'Choisir un compte…'),
      candidates.map((u) => h('option', { value: u.id }, `${u.username}${u.is_active ? '' : ' (désactivé)'}`)));
    const addMember = h('form', { class: 'inline-form', novalidate: true }, field({ label: 'Ajouter un membre', input: who }),
      h('button', { type: 'submit', class: 'btn btn-primary requires-online', disabled: !candidates.length }, 'Ajouter'));
    addMember.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (!who.value) { markInvalid(who, 'Choisissez un compte.'); who.focus(); return; }
      const email = users.find((u) => u.id === who.value)?.username;
      try { await api.addGroupMember(id, who.value); await refresh(`${email} ajouté au groupe « ${g.name} » : il hérite de ses accès.`); }
      catch (err) { fail(err); }
    });
    const members = g.member_list.length ? h('div', { class: 'table-wrap' }, h('table', {},
      h('caption', { class: 'visually-hidden' }, 'Membres du groupe'),
      h('thead', {}, h('tr', {}, ['Membre', 'Compte', 'Ajouté le', ''].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', {}, g.member_list.map((m) => h('tr', {},
        h('th', { scope: 'row' }, m.username),
        h('td', {}, m.is_admin ? h('span', { class: 'badge badge-admin' }, 'Administrateur') : null,
          m.is_active ? null : h('span', { class: 'badge badge-error' }, 'Désactivé')),
        h('td', {}, formatDate(m.added_at)),
        h('td', {}, h('button', { type: 'button', class: 'btn btn-small requires-online', 'aria-label': `Retirer ${m.username} du groupe`, onclick: async () => {
          const ok = await confirmDialog({ title: `Retirer ${m.username} du groupe « ${g.name} » ?`, confirmLabel: 'Retirer',
            consequences: ['Cette personne perd aussitôt les accès que ce groupe lui donnait.', 'Ses accès directs et ceux de ses autres groupes sont conservés.'] });
          if (!ok) return;
          try { await api.removeGroupMember(id, m.user_id); await refresh(`${m.username} retiré du groupe « ${g.name} ».`); } catch (err) { fail(err); }
        } }, 'Retirer'))))))) : stateBox({ kind: 'empty', title: 'Aucun membre', message: 'Ajoutez des comptes : ils hériteront des accès du groupe.' });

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

    const del = h('button', { type: 'button', class: 'btn btn-danger requires-online', onclick: async () => {
      const ok = await confirmDialog({ title: `Supprimer le groupe « ${g.name} » ?`, confirmLabel: 'Supprimer le groupe', danger: true,
        consequences: [`${g.members} membre(s) perdent aussitôt les accès que ce groupe leur donnait sur ${g.grants} dossier(s).`,
          'Les comptes, leurs accès directs et leurs autres groupes ne sont pas modifiés.', 'Cette action ne peut pas être annulée.'] });
      if (!ok) return;
      try { await api.deleteGroup(id); formMessage(msg, 'ok', `Groupe « ${g.name} » supprimé.`); announce(`Groupe ${g.name} supprimé.`); await load(null); }
      catch (err) { fail(err); }
    } }, 'Supprimer le groupe');

    replace(detailHost, h('section', { class: 'card group-detail', 'aria-labelledby': 'h-grp-detail' },
      h('h2', { id: 'h-grp-detail', tabindex: '-1' }, `Groupe « ${g.name} »`), local, editForm,
      h('h3', {}, `Membres (${g.members})`), members, addMember,
      h('h3', {}, `Accès par dossier (${g.grants})`),
      h('p', { class: 'help' }, 'Un accès s’applique au dossier et à ses sous-dossiers ; les membres le cumulent avec leurs autres accès (le plus permissif l’emporte). « Interdit » pour un groupe n’annule que ce que ce groupe donnait.'),
      grantRows.length ? h('div', { class: 'table-wrap' }, h('table', {}, h('caption', { class: 'visually-hidden' }, 'Accès du groupe'),
        h('thead', {}, h('tr', {}, ['Dossier', 'Accès', 'Modifié le', ''].map((c) => h('th', { scope: 'col' }, c)))), h('tbody', {}, grantRows)))
        : stateBox({ kind: 'empty', title: 'Aucun accès', message: 'Ce groupe ne donne encore aucun droit.' }),
      addGrant, h('div', { class: 'actions' }, del)));
    if (focus) detailHost.querySelector('#h-grp-detail')?.focus();
  }

  await load();
  return undefined;
}
