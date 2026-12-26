// Dossiers : explorateur familier. Arborescence (icônes, clavier), contenu du dossier (sous-dossiers puis
// médias), création, renommage, suppression selon les droits renvoyés par l'API, classement des médias par
// glisser-déposer (ou « Déplacer vers… » au clavier). Un déplacement ne change que le dossier dans Theia :
// le fichier physique, ses métadonnées, son historique et son emplacement sur un stockage sont conservés.
// Confirmation seulement pour les déplacements sensibles (plusieurs médias, ou accès différents).
import { announce, busy, confirmDialog, errorState, formMessage, h, loadingState, markInvalid, pageHeader, replace, stateBox } from '../dom.js';
import { accessLabel, formatBytes, formatDate, mediaTypeLabel } from '../format.js';
import { beginDrag, draggedAssets } from '../drag.js';
import { buildTree, can, canMoveTo, folderPath, hasCap } from '../perm.js';
import { folderById, refreshFolders } from '../store.js';
import { stateDots } from '../marks.js';
import { projectLogo } from '../projectlogo.js';
import { icon } from '../icons.js';
import { assetMenuItems, attachAssetMenu } from '../regenerate.js';
import { applySelection, clickMode, failureDetails, isSelectAll, pickSelection, selectAllCheckbox, selectionState, summarizeBulk } from '../bulk.js';

const PAGE = 100;

/** Contrôle d'un nom de dossier (l'API refait les contrôles, y compris pour les dossiers invisibles). */
export function folderNameError(name, siblings = []) {
  const v = name.split(/\s+/).filter(Boolean).join(' ');
  if (!v) return 'Saisissez un nom.';
  if (v.length > 255) return '255 caractères au plus.';
  if (/[/\\]/.test(v) || v === '.' || v === '..') return 'Les caractères « / » et « \\ », ainsi que « . » et « .. », sont interdits.';
  if (/[\u0000-\u001f\u007f]/.test(v)) return 'Caractère de contrôle interdit.';
  if (siblings.some((s) => s.toLocaleLowerCase('fr') === v.toLocaleLowerCase('fr'))) return `Un dossier « ${v} » existe déjà à cet endroit.`;
  return null;
}

/** Un déplacement demande-t-il confirmation ? Plusieurs médias, ou des accès qui changent pour d'autres personnes. */
export function needsConfirmation(count, impact) {
  return count > 1 || !impact || !impact.same_access;
}

/** Conséquences lisibles d'un déplacement (pour la confirmation). */
export function impactLines(impact) {
  if (!impact) return ['Impossible de vérifier l’effet sur les accès : les droits du dossier de destination s’appliqueront.'];
  if (impact.same_access) return ['Les mêmes personnes y ont accès, au même niveau.'];
  const out = [];
  const n = (k, one, many) => (impact[k] ? out.push(`${impact[k]} ${impact[k] > 1 ? many : one}`) : null);
  n('newly_visible', 'personne pourra le voir alors qu’elle ne le voyait pas', 'personnes pourront le voir alors qu’elles ne le voyaient pas');
  n('no_longer_visible', 'personne ne pourra plus le voir', 'personnes ne pourront plus le voir');
  n('level_changed', 'personne passera de « Lecture seule » à « Modification » ou inversement', 'personnes passeront de « Lecture seule » à « Modification » ou inversement');
  return out;
}

export async function render(ctx) {
  const { api, state, params, main, signal, navigate } = ctx;
  const current = params.id ? folderById(params.id) : null;
  const pathLabel = (id) => folderPath(state.folders, id).map((f) => f.name).join(' › ');
  const msg = h('div', { 'aria-live': 'polite' });
  const dropStatus = h('p', { class: 'drop-status', 'aria-live': 'polite' });
  const formHost = h('div');
  const contents = h('section', { 'aria-labelledby': 'h-contents', class: 'explorer-contents' });
  let expanded = new Set(current ? folderPath(state.folders, current.id).map((f) => f.id) : []);
  let selected = new Set();
  let anchor = null;             // dernier média coché ou décoché (point de départ de Maj + clic)
  let items = [];
  let dragged = null;            // médias en cours de glissement
  let undo = null;
  let endLook = null;            // remet l'aspect des lignes emportées

  const reload = async (id = params.id) => {
    await refreshFolders(api);
    ctx.refreshHeader();
    if ((id || undefined) === (params.id || undefined)) ctx.refresh();   // même adresse : pas de hashchange
    else navigate('/folders', id ? { id } : {});
  };

  // --- Arborescence ---------------------------------------------------------------------------------
  const tree = h('nav', { class: 'card explorer-tree', 'aria-label': 'Arborescence des dossiers' });
  const treeItem = (n, level) => {
    const open = expanded.has(n.id);
    const f = folderById(n.id);
    const btn = h('button', { type: 'button', role: 'treeitem', 'data-folder': n.id, tabindex: n.id === (current?.id) ? '0' : '-1',
      'aria-level': String(level), 'aria-selected': n.id === current?.id ? 'true' : 'false',
      'aria-expanded': n.children.length ? String(open) : null, onclick: () => navigate('/folders', { id: n.id }) },
      h('span', { class: 'twisty', 'aria-hidden': 'true', onclick: (e) => { if (!n.children.length) return; e.stopPropagation(); toggle(n.id); } },
        n.children.length ? (open ? '▾' : '▸') : ''),
      h('span', { class: 'folder-icon', 'aria-hidden': 'true' }, icon('folder', { size: 16 })),
      h('span', { class: 'folder-name' }, n.name),
      f && !can(f.rights, 'edit') ? h('span', { class: 'lock', title: accessLabel(f), 'aria-label': `(${accessLabel(f)})` }, icon('lock', { size: 14 })) : null);
    dropTarget(btn, n.id);
    return h('li', { role: 'none' }, btn, n.children.length && open ? h('ul', { role: 'group' }, n.children.map((c) => treeItem(c, level + 1))) : null);
  };
  const toggle = (id) => { if (expanded.has(id)) expanded.delete(id); else expanded.add(id); drawTree(); tree.querySelector(`[data-folder="${id}"]`)?.focus(); };
  const drawTree = () => {
    const roots = buildTree(state.folders);
    replace(tree, roots.length ? h('ul', { class: 'tree', role: 'tree', 'aria-label': 'Dossiers' }, roots.map((n) => treeItem(n, 1)))
      : h('p', { class: 'help' }, 'Aucun dossier accessible.'));
    const items_ = [...tree.querySelectorAll('[role=treeitem]')];
    if (items_.length && !items_.some((b) => b.tabIndex === 0)) items_[0].tabIndex = 0;
  };
  // Clavier (motif « tree » WAI-ARIA) : haut/bas, droite (ouvrir, enfant), gauche (fermer, parent), début/fin.
  tree.addEventListener('keydown', (e) => {
    const all = [...tree.querySelectorAll('[role=treeitem]')];
    const i = all.indexOf(document.activeElement);
    if (i < 0) return;
    const el = all[i];
    const id = el.dataset.folder;
    const f = folderById(id);
    const go = (target) => { if (target) { all.forEach((b) => { b.tabIndex = -1; }); target.tabIndex = 0; target.focus(); } e.preventDefault(); };
    if (e.key === 'ArrowDown') go(all[i + 1]);
    else if (e.key === 'ArrowUp') go(all[i - 1]);
    else if (e.key === 'Home') go(all[0]);
    else if (e.key === 'End') go(all[all.length - 1]);
    else if (e.key === 'ArrowRight' && el.getAttribute('aria-expanded') === 'false') { e.preventDefault(); toggle(id); }
    else if (e.key === 'ArrowRight' && el.getAttribute('aria-expanded') === 'true') go(all[i + 1]);
    else if (e.key === 'ArrowLeft' && el.getAttribute('aria-expanded') === 'true') { e.preventDefault(); toggle(id); }
    else if (e.key === 'ArrowLeft' && f?.parent_id) go(tree.querySelector(`[data-folder="${f.parent_id}"]`));
  });

  // --- Glisser-déposer -------------------------------------------------------------------------------
  const allowed = (targetId) => dragged && dragged.every((a) => canMoveTo(a, folderById(targetId), state.folders, state.me));
  const targets = () => [...main.querySelectorAll('[data-drop]')];
  const startDrag = () => {
    main.classList.add('drag-active');
    for (const t of targets()) {
      const ok = allowed(t.dataset.drop);
      t.classList.toggle('drop-ok', ok);
      t.classList.toggle('drop-no', !ok);
    }
    replace(dropStatus, `Glissez ${dragged.length > 1 ? `les ${dragged.length} médias` : `« ${dragged[0].title} »`} sur un dossier en surbrillance verte.`);
  };
  const endDrag = () => {
    dragged = null;
    if (endLook) endLook();
    endLook = null;
    main.classList.remove('drag-active');
    for (const t of targets()) t.classList.remove('drop-ok', 'drop-no', 'drop-hover');
    replace(dropStatus);
  };
  function dropTarget(el, folderId) {
    el.dataset.drop = folderId;
    el.addEventListener('dragover', (e) => {
      if (!dragged) return;
      if (allowed(folderId)) {
        e.preventDefault();
        e.dataTransfer.dropEffect = 'move';
        el.classList.add('drop-hover');
        replace(dropStatus, h('strong', {}, `Déposer dans « ${pathLabel(folderId)} »`));
      } else {
        e.dataTransfer.dropEffect = 'none';
        const f = folderById(folderId);
        replace(dropStatus, dragged.some((a) => a.folder_id === folderId) ? 'Le média est déjà dans ce dossier.'
          : `Impossible : « Modification » requise sur « ${f ? pathLabel(folderId) : 'ce dossier'} » (vous : ${f ? accessLabel(f) : 'aucun accès'}).`);
      }
    });
    el.addEventListener('dragleave', () => el.classList.remove('drop-hover'));
    el.addEventListener('drop', (e) => {
      e.preventDefault();
      const moving = dragged;
      endDrag();
      if (moving && moving.every((a) => canMoveTo(a, folderById(folderId), state.folders, state.me))) move(moving, folderId);
    });
    return el;
  }

  // --- Déplacement -------------------------------------------------------------------------------------
  async function move(assets, targetId, { confirm = true, isUndo = false } = {}) {
    const target = folderById(targetId);
    const sourceId = assets[0].folder_id;
    if (confirm) {
      const impact = await api.moveImpact(targetId, sourceId).catch(() => null);
      if (needsConfirmation(assets.length, impact)) {
        const ok = await confirmDialog({ title: `Déplacer ${assets.length > 1 ? `${assets.length} médias` : `« ${assets[0].title} »`} vers « ${target.name} » ?`,
          message: `De « ${pathLabel(sourceId)} » vers « ${pathLabel(targetId)} ».`,
          consequences: [...impactLines(impact), 'Seul le classement change dans Theia : le fichier physique n’est ni déplacé ni modifié ; métadonnées, historique et emplacement sur le stockage sont conservés.'],
          confirmLabel: 'Déplacer', danger: false });
        if (!ok) { announce('Déplacement annulé.'); return; }
      }
    }
    const done = [];
    const refused = [];
    for (const a of assets) {
      try { await api.moveAsset(a.id, targetId); done.push(a); } catch (err) { refused.push(`« ${a.title} » : ${err.message}`); }
    }
    const text = done.length ? `${done.length > 1 ? `${done.length} médias déplacés` : `« ${done[0].title} » déplacé`} vers « ${target.name} ».` : '';
    if (refused.length) formMessage(msg, 'error', `${text} ${refused.length} refusé${refused.length > 1 ? 's' : ''} : ${refused.join(' ; ')}`.trim());
    else formMessage(msg, 'ok', text);
    announce(text || 'Déplacement refusé.');
    undo = !isUndo && done.length ? { assets: done.map((a) => ({ ...a, folder_id: targetId })), back: sourceId } : null;
    if (undo) {
      msg.append(' ', h('button', { type: 'button', class: 'btn btn-small', id: 'undo-move', onclick: async () => {
        const u = undo; undo = null;
        await move(u.assets, u.back, { confirm: false, isUndo: true });
      } }, 'Annuler le déplacement'));
    }
    selected = new Set();
    anchor = null;
    await loadContents();
  }

  // --- Barre d'outils : créer, renommer, supprimer ----------------------------------------------------
  const siblingsOf = (parentId, exclude) => state.folders.filter((f) => (f.parent_id || null) === (parentId || null) && f.id !== exclude).map((f) => f.name);
  const nameForm = ({ title, initial = '', submitLabel, parentId, exclude, onSubmit }) => {
    const input = h('input', { type: 'text', id: 'folder-name', maxlength: '255', value: initial, autocomplete: 'off' });
    const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, submitLabel);
    const form = h('form', { class: 'card inline-form', 'aria-label': title, novalidate: true },
      h('div', { class: 'field' }, h('label', { for: input.id }, title), input), submit,
      h('button', { type: 'button', class: 'btn', onclick: () => replace(formHost) }, 'Annuler'));
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      form.querySelectorAll('.field-error').forEach((x) => x.remove());
      input.removeAttribute('aria-invalid');
      const error = folderNameError(input.value, siblingsOf(parentId, exclude));
      if (error) { markInvalid(input, error); input.focus(); return; }
      busy(submit, true, 'Enregistrement…');
      try { await onSubmit(input.value.split(/\s+/).filter(Boolean).join(' ')); } catch (err) {
        busy(submit, false);
        markInvalid(input, err.fields?.name || err.message);
        input.focus();
      }
    });
    replace(formHost, form);
    input.focus();
    input.select();
  };
  const toolbar = () => {
    const canCreate = current ? current.can_create_child : state.me.is_admin;
    const parent = current?.parent_id ? folderById(current.parent_id) : null;
    const buttons = [
      h('button', { type: 'button', class: 'btn', id: 'new-folder', disabled: !canCreate,
        title: canCreate ? null : current ? '« Modification » requise sur ce dossier' : 'Seul un administrateur crée un dossier à la racine',
        onclick: () => nameForm({ title: current ? `Nouveau sous-dossier dans « ${current.name} »` : 'Nouveau dossier racine', submitLabel: 'Créer',
          parentId: current?.id, onSubmit: async (name) => {
            const f = await api.createFolder(name, current?.id ?? null);
            formMessage(msg, 'ok', `Dossier « ${f.name} » créé.`);
            announce(`Dossier ${f.name} créé.`);
            await reload(current ? current.id : f.id);
          } }) }, icon('folder'), 'Nouveau dossier'),
    ];
    if (current) {
      buttons.push(h('button', { type: 'button', class: 'btn', id: 'rename-folder', disabled: !current.can_rename,
        title: current.can_rename ? null : '« Modification » requise sur ce dossier et sur son dossier parent',
        onclick: () => nameForm({ title: `Renommer « ${current.name} »`, initial: current.name, submitLabel: 'Renommer', parentId: current.parent_id, exclude: current.id,
          onSubmit: async (name) => {
            await api.renameFolder(current.id, name);
            formMessage(msg, 'ok', `Dossier renommé en « ${name} ».`);
            await reload(current.id);
          } }) }, icon('move'), 'Renommer'));
      buttons.push(h('button', { type: 'button', class: 'btn btn-danger requires-online', id: 'delete-folder', disabled: !current.can_rename,
        title: current.can_rename ? null : '« Modification » requise sur ce dossier et sur son dossier parent',
        onclick: async () => {
          const ok = await confirmDialog({ title: `Supprimer le dossier « ${current.name} » ?`, message: pathLabel(current.id),
            consequences: ['Seul un dossier vide peut être supprimé : aucun média ni fichier n’est supprimé.', 'Les droits définis sur ce dossier sont effacés.'],
            confirmLabel: 'Supprimer le dossier' });
          if (!ok) return;
          try {
            await api.deleteFolder(current.id);
            formMessage(msg, 'ok', `Dossier « ${current.name} » supprimé.`);
            announce(`Dossier ${current.name} supprimé.`);
            await reload(parent?.id);
          } catch (err) { formMessage(msg, 'error', `Suppression impossible : ${err.message}`); }
        } }, icon('trash'), 'Supprimer'));
      if (can(current.rights, 'admin')) buttons.push(h('a', { class: 'btn btn-quiet', href: `#/admin/folders?id=${current.id}` }, 'Gérer les accès'));
    }
    return h('div', { class: 'actions explorer-toolbar', role: 'toolbar', 'aria-label': 'Actions sur le dossier' }, buttons);
  };

  // --- Contenu ----------------------------------------------------------------------------------------
  async function loadContents(offset = 0) {
    if (!current) {
      const known = new Set(state.folders.map((f) => f.id));        // racine visible : le parent peut être un dossier interdit
      const roots = state.folders.filter((f) => !known.has(f.parent_id)).sort((a, b) => a.name.localeCompare(b.name, 'fr'));
      replace(contents, h('h2', { id: 'h-contents', class: 'visually-hidden' }, 'Dossiers'), roots.length ? h('ul', { class: 'folder-tiles', 'aria-label': 'Dossiers' }, roots.map((f) => {
        const n = state.folders.filter((x) => x.parent_id === f.id).length;
        return h('li', {}, h('a', { class: 'folder-tile', href: `#/folders?id=${f.id}` },
          icon('folder', { size: 16 }), h('span', {}, f.name),
          n ? h('span', { class: 'help' }, `${n} sous-dossier${n > 1 ? 's' : ''}`) : null));
      })) : stateBox({ kind: 'empty', title: 'Aucun dossier', message: 'Aucun dossier ne vous est ouvert pour l’instant.' }));
      return;
    }
    if (!offset) replace(contents, h('h2', { id: 'h-contents' }, current.name), loadingState('Chargement du dossier…'));
    let data;
    try { data = await api.searchAssets({ folder_id: current.id, limit: PAGE, offset, sort: 'title' }, signal); } catch (err) {
      if (signal.aborted) return;
      replace(contents, h('h2', { id: 'h-contents' }, current.name), errorState(err, { onRetry: () => loadContents(), what: 'le contenu du dossier' }));
      return;
    }
    if (signal.aborted) return;
    items = offset ? [...items, ...data.items] : data.items;
    const children = state.folders.filter((f) => f.parent_id === current.id).sort((a, b) => a.name.localeCompare(b.name, 'fr'));
    const folderTiles = children.length ? h('ul', { class: 'folder-tiles', 'aria-label': 'Sous-dossiers' }, children.map((f) =>
      h('li', {}, dropTarget(h('a', { class: 'folder-tile', href: `#/folders?id=${f.id}` },
        icon('folder', { size: 16 }), h('span', {}, f.name),
        !can(f.rights, 'edit') ? h('span', { class: 'help' }, accessLabel(f)) : null), f.id)))) : null;
    const editable = can(current.rights, 'edit') || can(current.rights, 'delete');
    const canDelete = can(current.rights, 'delete') && hasCap(state.me, 'assets.delete');
    const rows = items.map((a) => {
      const box = editable ? h('input', { type: 'checkbox', class: 'row-check', 'data-id': a.id, 'aria-label': `Sélectionner « ${a.title} »`, checked: selected.has(a.id),
        onclick: (e) => {                     // Maj + clic sur la case : plage depuis l'ancre
          if (e.shiftKey && anchor) gesture(a.id, 'range');
          else { if (e.target.checked) selected.add(a.id); else selected.delete(a.id); anchor = a.id; drawSelection(); }
        } }) : null;
      const tr = h('tr', { 'data-asset': a.id, tabindex: '0', class: selected.has(a.id) ? 'is-checked' : null, 'aria-label': `« ${a.title} ». Clic droit, touche Menu ou Maj+F10 pour les actions.` },
        h('td', {}, box), h('td', {}, h('span', { 'aria-hidden': 'true' }, projectLogo(a.filename, 18) || icon('media', { size: 15 }), ' '), h('a', { href: `#/assets/${a.id}` }, a.title), h('div', { class: 'muted mono' }, a.code ? `${a.code} · ${a.filename}` : a.filename)),
        h('td', {}, mediaTypeLabel(a.mime_type)), h('td', {}, stateDots(a)), h('td', { class: 'num' }, formatBytes(a.size_bytes)), h('td', {}, formatDate(a.created_at)));
      attachAssetMenu(tr, () => assetMenuItems({ api, asset: a, folder: current, host: msg, navigate, me: state.me }), a);
      if (editable) {
        tr.addEventListener('mousedown', (e) => { if (clickMode(e)) e.preventDefault(); });   // pas de sélection de texte
        tr.addEventListener('click', (e) => {   // clic : ce média seul ; Ctrl/Cmd + clic : ajoute ou retire ; Maj + clic : plage, même sur le titre
          const mode = clickMode(e);
          if (e.target.closest('.row-check, button') || (!mode && (e.target.closest('a') || e.pointerType === 'touch'))) return;
          e.preventDefault();
          if (mode) anchor = pickSelection(selected, items.map((x) => x.id), a.id, { mode, anchor, keep: e.ctrlKey || e.metaKey });
          else { selected.clear(); selected.add(a.id); anchor = a.id; }
          drawSelection();
          tr.focus({ preventScroll: true });
        });
        tr.addEventListener('keydown', (e) => {  // Espace : cocher / décocher ; Maj + Espace : plage
          if (e.key === ' ' && e.target === tr) { e.preventDefault(); gesture(a.id, e.shiftKey ? 'range' : 'toggle'); }
        });
        tr.setAttribute('draggable', 'true');
        tr.classList.add('is-draggable');
        tr.addEventListener('dragstart', (e) => {
          dragged = draggedAssets(a, items, selected);
          endLook = beginDrag(e, dragged, (id) => contents.querySelector(`[data-asset="${id}"]`));
          setTimeout(() => { if (dragged) startDrag(); });      // changer la page pendant « dragstart » annule le geste (Chrome)
        });
        tr.addEventListener('dragend', endDrag);
      }
      return tr;
    });
    const selectionBar = h('div', { class: 'selection-bar', 'aria-live': 'polite' });
    function gesture(id, mode) {
      anchor = applySelection(selected, items.map((x) => x.id), id, { mode, anchor });
      drawSelection();
    }
    function drawSelection() {
      for (const b of contents.querySelectorAll('tbody .row-check[data-id]')) b.checked = selected.has(b.dataset.id);
      for (const tr of contents.querySelectorAll('tbody tr[data-asset]')) tr.classList.toggle('is-checked', selected.has(tr.dataset.asset));
      if (!editable || !items.length) { replace(selectionBar); return; }
      const chosen = items.filter((x) => selected.has(x.id));
      const targetsOk = state.folders.filter((f) => chosen.length && chosen.every((a) => canMoveTo(a, f, state.folders, state.me)))
        .map((f) => ({ f, label: pathLabel(f.id) })).sort((x, y) => x.label.localeCompare(y.label, 'fr'));
      const sel = h('select', { id: 'move-select', disabled: !targetsOk.length }, targetsOk.map(({ f, label }) => h('option', { value: f.id }, label)));
      const all = contents.querySelector('.row-check[data-all]');
      if (all) { const st = selectionState(items.map((x) => x.id), selected); all.checked = st === 'all'; all.indeterminate = st === 'some'; }
      replace(selectionBar,
        h('span', {}, chosen.length ? `${chosen.length} sélectionné${chosen.length > 1 ? 's' : ''}` : 'Cliquez sur des médias (Ctrl ou Maj pour plusieurs), ou glissez-les sur un dossier.'),
        chosen.length ? [h('label', { for: sel.id }, ' Déplacer vers '), sel,
          h('button', { type: 'button', class: 'btn btn-small requires-online', disabled: !targetsOk.length, onclick: () => move(chosen, sel.value) }, 'Déplacer'),
          canDelete ? h('button', { type: 'button', class: 'btn btn-danger btn-small requires-online', onclick: () => removeChosen(chosen) }, `Supprimer (${chosen.length})…`) : null,
          h('button', { type: 'button', class: 'btn btn-quiet btn-small', onclick: () => { selected.clear(); anchor = null; drawSelection(); } }, 'Tout désélectionner')] : null);
    }
    async function removeChosen(chosen) {
      const n = chosen.length;
      const ok = await confirmDialog({ title: `Supprimer ${n} média${n > 1 ? 's' : ''} de « ${current.name} » ?`, confirmLabel: `Supprimer ${n} média${n > 1 ? 's' : ''}`,
        message: 'Suppression définitive : fiche, vignette, proxy, format pivot et fichier original déposé dans Theia.',
        consequences: [`${n} média${n > 1 ? 's sélectionnés' : ' sélectionné'}.`, 'Les fichiers indexés sur un stockage réseau (SMB/NFS) ne sont pas supprimés de ce stockage.', 'Cette action est irréversible.'] });
      if (!ok) return;
      let result;
      try { result = await api.deleteAssets(chosen.map((a) => a.id)); } catch (err) { formMessage(msg, 'error', `Suppression impossible : ${err.message}`); return; }
      const nameOf = (id) => `« ${items.find((x) => x.id === id)?.title ?? id} »`;
      const { kind, text, reasons } = summarizeBulk(result, { verb: 'supprimé', one: 'média', many: 'médias', nameOf });
      replace(msg, h('p', { class: `form-msg form-msg-${kind === 'ok' ? 'ok' : 'error'}`, role: kind === 'ok' ? 'status' : 'alert' }, text), failureDetails(reasons));
      announce(text);
      selected.clear();
      await loadContents();
    }
    drawSelection();
    const empty = !children.length && !items.length;
    replace(contents, h('h2', { id: 'h-contents' }, current.name),
      h('p', { class: 'help' }, `Votre accès : ${accessLabel(current)}.`, editable ? ' Glissez des médias sur un dossier (arborescence ou liste) pour les classer.' : ''),
      empty ? stateBox({ kind: 'empty', title: 'Ce dossier est vide',
        message: current.can_create_child ? 'Créez un sous-dossier ou déposez des médias ici.' : 'Aucun sous-dossier ni média.' }) : null,
      folderTiles,
      items.length ? [selectionBar, h('div', { class: 'table-wrap' }, h('table', {},
        h('caption', {}, `${data.total} média${data.total > 1 ? 's' : ''} dans ce dossier (sans les sous-dossiers)`),
        h('thead', {}, h('tr', {}, h('th', { scope: 'col', class: 'check-cell' }, editable ? selectAllCheckbox('Sélectionner tous les médias affichés', selectionState(items.map((x) => x.id), selected), (on) => {
          for (const x of items) { if (on) selected.add(x.id); else selected.delete(x.id); }
          for (const b of contents.querySelectorAll('tbody .row-check')) b.checked = on;
          drawSelection();
        }) : ''),
          ['Titre', 'Type', 'Statut'].map((c) => h('th', { scope: 'col' }, c)), h('th', { scope: 'col', class: 'num' }, 'Taille'), h('th', { scope: 'col' }, 'Déposé le'))),
        h('tbody', { onkeydown: (e) => {      // Ctrl/Cmd + A : médias affichés ; Échap : vider la sélection
          if (!editable) return;
          if (isSelectAll(e)) {
            e.preventDefault();
            items.forEach((x) => selected.add(x.id));
            drawSelection();
            announce(`${items.length} média${items.length > 1 ? 's' : ''} sélectionné${items.length > 1 ? 's' : ''}.`);
          } else if (e.key === 'Escape' && selected.size && !e.defaultPrevented) {
            e.preventDefault();
            selected.clear();
            anchor = null;
            drawSelection();
            announce('Sélection vidée.');
          }
        } }, rows))),
      items.length < data.total ? h('button', { type: 'button', class: 'btn', onclick: () => loadContents(items.length) }, `Afficher plus (${data.total - items.length} restants)`) : null] : null);
  }

  // --- Page ---------------------------------------------------------------------------------------------
  if (params.id && !current) {
    replace(main, pageHeader('Dossiers'), stateBox({ kind: 'empty', title: 'Dossier introuvable',
      message: 'Ce dossier n’existe pas, a été supprimé, ou vous n’y avez pas accès.', actions: [h('a', { class: 'btn', href: '#/folders' }, 'Tous les dossiers')] }));
    return undefined;
  }
  const crumbs = current ? h('nav', { class: 'breadcrumb', 'aria-label': 'Emplacement' }, h('ol', {},
    h('li', {}, h('a', { href: '#/folders' }, 'Dossiers')),
    folderPath(state.folders, current.id).map((f) => h('li', {}, f.id === current.id ? h('span', { 'aria-current': 'page' }, f.name)
      : dropTarget(h('a', { href: `#/folders?id=${f.id}` }, f.name), f.id))))) : null;
  drawTree();
  replace(main, crumbs, pageHeader('Dossiers', toolbar()), msg, formHost, dropStatus,
    h('div', { class: 'library explorer' }, tree, contents));
  await loadContents();
  return () => { endDrag(); };
}
