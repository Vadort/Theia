// Dossiers et droits : arborescence, création, renommage, suppression, rôles par utilisateur.
// Visible des administrateurs et des responsables (droit « administrer ») ; l'API revérifie tout.
import { busy, confirmDialog, deniedState, errorState, field, formMessage, h, loadingState, missingApi, pageHeader, replace, stateBox } from '../dom.js';
import { ADVANCED_ROLES, LEVEL_ROLES, ROLE_HELP, ROLE_LABELS, accessLabel, formatDate, rightsText } from '../format.js';
import { buildTree, can, folderPath, managedFolders } from '../perm.js';
import { folderById, refreshFolders } from '../store.js';
import { alertError } from './account.js';

export async function render(ctx) {
  const { state, params, main, navigate } = ctx;
  const isAdmin = state.me.is_admin;
  if (!isAdmin && !managedFolders(state.folders).length) {
    replace(main, pageHeader('Dossiers et droits'), deniedState('Vous n’êtes responsable d’aucun dossier.'));
    return;
  }
  const selected = params.id ? folderById(params.id) : null;
  const tree = h('nav', { class: 'card', 'aria-label': 'Dossiers' });
  const node = (n) => h('li', {},
    h('button', { type: 'button', 'aria-current': n.id === params.id ? 'true' : null, onclick: () => navigate('/admin/folders', { id: n.id }) },
      n.name, can(n.rights, 'admin') ? '' : h('span', { class: 'visually-hidden' }, ' (consultation)')),
    n.children.length ? h('ul', {}, n.children.map(node)) : null);
  tree.append(h('ul', { class: 'tree' }, buildTree(state.folders).map(node)));
  if (!state.folders.length) tree.append(h('p', { class: 'help' }, 'Aucun dossier.'));

  const detail = h('div', {});
  replace(main, pageHeader('Dossiers et droits'),
    isAdmin ? createRoot(ctx) : null,
    h('div', { class: 'library' }, tree, detail));
  if (!selected) {
    replace(detail, params.id
      ? stateBox({ kind: 'empty', title: 'Dossier introuvable', message: 'Ce dossier n’existe pas ou vous n’y avez pas accès.' })
      : stateBox({ kind: 'info', title: 'Choisissez un dossier', message: 'Sélectionnez un dossier pour voir ses droits et le gérer.' }));
    return;
  }
  await renderDetail(ctx, selected, detail);
}

async function afterChange(ctx, nextId) {
  await refreshFolders(ctx.api);
  ctx.refreshHeader();
  if (nextId === undefined) ctx.refresh(); else ctx.navigate('/admin/folders', nextId ? { id: nextId } : {});
}

function createRoot(ctx) {
  const name = h('input', { type: 'text', required: true, maxlength: '255' });
  const submit = h('button', { type: 'submit', class: 'btn requires-online' }, 'Créer un dossier racine');
  const msg = h('div', {});
  const form = h('form', { class: 'card inline-form', novalidate: true }, field({ label: 'Nouveau dossier racine', input: name }), submit, msg);
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!name.value.trim()) { formMessage(msg, 'error', 'Saisissez un nom.'); return; }
    busy(submit, true);
    try { const f = await ctx.api.createFolder(name.value.trim(), null); await afterChange(ctx, f.id); }
    catch (err) { busy(submit, false); formMessage(msg, 'error', err.message); }
  });
  return form;
}

async function renderDetail(ctx, folder, container) {
  const { api, state } = ctx;
  const isManager = can(folder.rights, 'admin');
  const path = folderPath(state.folders, folder.id).map((f) => f.name).join(' › ');
  const parts = [h('h2', {}, folder.name), h('p', { class: 'muted' }, path),
    h('p', {}, 'Votre accès ici : ', h('strong', {}, accessLabel(folder)), ` (${rightsText(folder.rights) || 'aucun droit'}).`),
    h('p', {}, h('a', { href: `#/library?folder=${folder.id}` }, 'Voir les médias de ce dossier'))];
  if (!isManager) {
    replace(container, ...parts, h('p', { class: 'notice' }, 'Vous pouvez consulter ce dossier, mais pas gérer ses droits (rôle « Gestion du dossier » requis).'));
    return;
  }
  const grants = h('section', { 'aria-labelledby': 'h-grants' }, h('h3', { id: 'h-grants' }, 'Droits attribués sur ce dossier'), loadingState());
  replace(container, ...parts, folderActions(ctx, folder), grants,
    missingApi('Déplacement de dossier', 'l’API ne permet pas encore de déplacer un dossier.'));
  await loadGrants(ctx, folder, grants);
}

function folderActions(ctx, folder) {
  const { api } = ctx;
  const sub = h('input', { type: 'text', maxlength: '255' });
  const rename = h('input', { type: 'text', maxlength: '255', value: folder.name });
  const msg = h('div', {});
  const subForm = h('form', { class: 'inline-form', novalidate: true }, field({ label: 'Nouveau sous-dossier', input: sub }),
    h('button', { type: 'submit', class: 'btn requires-online' }, 'Créer'));
  subForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!sub.value.trim()) { formMessage(msg, 'error', 'Saisissez un nom de sous-dossier.'); return; }
    try { const f = await api.createFolder(sub.value.trim(), folder.id); await afterChange(ctx, f.id); }
    catch (err) { formMessage(msg, 'error', err.message); }
  });
  const renameForm = h('form', { class: 'inline-form', novalidate: true }, field({ label: 'Renommer', input: rename }),
    h('button', { type: 'submit', class: 'btn requires-online' }, 'Renommer'));
  renameForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    try { await api.renameFolder(folder.id, rename.value.trim()); await afterChange(ctx); formMessage(msg, 'ok', 'Dossier renommé.'); }
    catch (err) { formMessage(msg, 'error', err.message); }
  });
  const del = h('button', { type: 'button', class: 'btn btn-danger requires-online', onclick: async () => {
    const ok = await confirmDialog({ title: `Supprimer le dossier « ${folder.name} » ?`, confirmLabel: 'Supprimer le dossier',
      message: 'Seul un dossier vide (sans média ni sous-dossier) peut être supprimé.',
      consequences: ['Les droits attribués sur ce dossier sont supprimés.', 'Les tokens limités à ce dossier sont supprimés.'] });
    if (!ok) return;
    try { await api.deleteFolder(folder.id); await afterChange(ctx, folder.parent_id || null); }
    catch (err) {
      formMessage(msg, 'error', err.kind === 'conflict' ? 'Ce dossier n’est pas vide : déplacez ou supprimez d’abord ses médias et sous-dossiers.' : err.message);
    }
  } }, 'Supprimer le dossier');
  return h('div', { class: 'card' }, subForm, renameForm, h('div', { class: 'actions' }, del), msg);
}

async function loadGrants(ctx, folder, section) {
  const { api, state } = ctx;
  const title = h('h3', { id: 'h-grants' }, 'Droits attribués sur ce dossier');
  let grants;
  let users = null;
  let groupGrants = [];
  let groups = [];
  try {
    [grants, users, groupGrants, groups] = await Promise.all([api.grants(folder.id), state.me.is_admin ? api.users() : Promise.resolve(null),
      api.groupGrants(folder.id), api.groups()]);
  } catch (err) {
    replace(section, title, errorState(err, { onRetry: () => loadGrants(ctx, folder, section), what: 'les droits' }));
    return;
  }
  const reload = () => loadGrants(ctx, folder, section);
  const msg = h('div', {});
  const option = (r, value) => h('option', { value: r, selected: r === value, title: ROLE_HELP[r] }, ROLE_LABELS[r]);
  const roleSelect = (value, labelText) => h('select', { 'aria-label': labelText },
    h('optgroup', { label: 'Niveaux d’accès' }, LEVEL_ROLES.map((r) => option(r, value))),
    h('optgroup', { label: 'Rôles avancés' }, ADVANCED_ROLES.map((r) => option(r, value))));

  const table = grants.length ? h('div', { class: 'table-wrap' }, h('table', {},
    h('caption', { class: 'visually-hidden' }, 'Droits explicites'),
    h('thead', {}, h('tr', {}, ['Utilisateur', 'Accès', 'Modifié le', ''].map((c) => h('th', { scope: 'col' }, c)))),
    h('tbody', {}, grants.map((g) => {
      const sel = roleSelect(g.role, `Accès de ${g.email}`);
      sel.addEventListener('change', async () => {
        try { await api.setGrant(folder.id, g.user_id, sel.value); formMessage(msg, 'ok', `Accès de ${g.email} : ${ROLE_LABELS[sel.value]}.`); }
        catch (err) { sel.value = g.role; formMessage(msg, 'error', err.message); }
      });
      return h('tr', {}, h('td', {}, g.email), h('td', {}, sel), h('td', {}, formatDate(g.updated_at)),
        h('td', {}, h('button', { type: 'button', class: 'btn btn-small requires-online', onclick: async () => {
          const ok = await confirmDialog({ title: `Retirer l’accès attribué à ${g.email} ?`, confirmLabel: 'Retirer',
            consequences: ['Cette personne retrouvera les droits hérités des dossiers parents (ou aucun).'] });
          if (!ok) return;
          try { await api.removeGrant(folder.id, g.user_id); reload(); } catch (err) { alertError(err); }
        } }, 'Retirer')));
    })))) : stateBox({ kind: 'empty', title: 'Aucun droit explicite', message: 'Les droits viennent uniquement des dossiers parents.' });

  // Ajout : les administrateurs choisissent dans la liste ; les responsables doivent saisir l'identifiant.
  const who = users
    ? h('select', {}, h('option', { value: '' }, 'Choisir…'), users.filter((u) => u.is_active).map((u) => h('option', { value: u.id }, u.email)))
    : h('input', { type: 'text', inputmode: 'text', placeholder: 'Identifiant (UUID) de l’utilisateur' });
  const role = roleSelect('reader', 'Accès à attribuer');
  const add = h('form', { class: 'card inline-form', novalidate: true },
    field({ label: 'Utilisateur', input: who }), field({ label: 'Accès', input: role }),
    h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Attribuer'));
  add.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!who.value.trim()) { formMessage(msg, 'error', 'Choisissez un utilisateur.'); return; }
    try { await api.setGrant(folder.id, who.value.trim(), role.value); reload(); }
    catch (err) { formMessage(msg, 'error', err.kind === 'validation' ? 'Identifiant d’utilisateur invalide.' : err.message); }
  });
  // Accès des groupes : mêmes niveaux ; les membres les cumulent avec leurs accès directs.
  const groupTable = groupGrants.length ? h('div', { class: 'table-wrap' }, h('table', {},
    h('caption', { class: 'visually-hidden' }, 'Accès des groupes'),
    h('thead', {}, h('tr', {}, ['Groupe', 'Membres', 'Accès', 'Modifié le', ''].map((c) => h('th', { scope: 'col' }, c)))),
    h('tbody', {}, groupGrants.map((g) => {
      const sel = roleSelect(g.role, `Accès du groupe ${g.group_name}`);
      sel.addEventListener('change', async () => {
        try { await api.setGroupGrant(folder.id, g.group_id, sel.value); formMessage(msg, 'ok', `Accès du groupe ${g.group_name} : ${ROLE_LABELS[sel.value]}.`); }
        catch (err) { sel.value = g.role; formMessage(msg, 'error', err.message); }
      });
      return h('tr', {}, h('td', {}, state.me.is_admin ? h('a', { href: `#/admin/groups?group=${g.group_id}` }, g.group_name) : g.group_name),
        h('td', { class: 'num' }, String(g.members)), h('td', {}, sel), h('td', {}, formatDate(g.updated_at)),
        h('td', {}, h('button', { type: 'button', class: 'btn btn-small requires-online', 'aria-label': `Retirer l’accès du groupe ${g.group_name}`, onclick: async () => {
          const ok = await confirmDialog({ title: `Retirer l’accès du groupe ${g.group_name} ?`, confirmLabel: 'Retirer',
            consequences: [`Ses ${g.members} membre(s) perdent ce que ce groupe leur donnait ici (sous-dossiers compris), sauf accès hérité ou venant d’ailleurs.`] });
          if (!ok) return;
          try { await api.removeGroupGrant(folder.id, g.group_id); reload(); } catch (err) { alertError(err); }
        } }, 'Retirer')));
    })))) : stateBox({ kind: 'empty', title: 'Aucun accès de groupe', message: 'Aucun groupe n’a d’accès attribué sur ce dossier.' });
  const whichGroup = h('select', {}, h('option', { value: '' }, 'Choisir…'), groups.map((g) => h('option', { value: g.id }, `${g.name} (${g.members} membre${g.members > 1 ? 's' : ''})`)));
  const groupRole = roleSelect('reader', 'Accès à attribuer au groupe');
  const addGroup = h('form', { class: 'card inline-form', novalidate: true },
    field({ label: 'Groupe', input: whichGroup }), field({ label: 'Accès', input: groupRole }),
    h('button', { type: 'submit', class: 'btn btn-primary requires-online', disabled: !groups.length }, 'Attribuer au groupe'));
  addGroup.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!whichGroup.value) { formMessage(msg, 'error', 'Choisissez un groupe.'); return; }
    try { await api.setGroupGrant(folder.id, whichGroup.value, groupRole.value); reload(); }
    catch (err) { formMessage(msg, 'error', err.message); }
  });
  replace(section, title,
    h('p', { class: 'help' }, 'Un accès s’applique à ce dossier et à ses sous-dossiers. Sur un sous-dossier, il remplace l’accès hérité : « Interdit » crée une exception. Sans accès attribué, ici ou sur un dossier parent, une personne n’a aucun accès. Les administrateurs ont toujours tous les droits.'),
    h('dl', { class: 'meta levels' }, [...LEVEL_ROLES, ...ADVANCED_ROLES].flatMap((r) => [h('dt', {}, ROLE_LABELS[r]), h('dd', {}, ROLE_HELP[r])])),
    msg, table, h('h3', {}, 'Attribuer un accès'), add,
    h('h3', {}, 'Accès des groupes'),
    h('p', { class: 'help' }, 'Les membres d’un groupe cumulent l’accès du groupe et leurs accès personnels : le plus permissif l’emporte. Un « Interdit » attribué à une personne prime sur ses groupes ; « Interdit » pour un groupe n’annule que ce que ce groupe donnait.'),
    groupTable, groups.length ? addGroup : h('p', { class: 'help' }, state.me.is_admin ? h('a', { href: '#/admin/groups' }, 'Créer un groupe') : 'Aucun groupe n’existe.'),
    users ? null : missingApi('Annuaire des utilisateurs', 'seuls les administrateurs peuvent lister les comptes ; demandez l’identifiant de la personne à un administrateur.'));
}
