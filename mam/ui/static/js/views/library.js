// Médias : arborescence, recherche et filtres sur une ligne (filtres actifs retirables), liste avec
// vignettes ou mosaïque, panneau d'aperçu (lecture du proxy, informations clés) sans quitter la liste,
// navigation au clavier (↑ ↓ sélection, Entrée ouvre la fiche, Échap ferme l'aperçu), glisser-déposer
// vers un dossier. Pagination, filtres et tri côté serveur (API) ; droits revérifiés par l'API.
import { mediaUrl } from '../api.js';
import { announce, confirmDialog, errorState, formMessage, h, loadingState, pageHeader, replace, stateBox, statusBadge } from '../dom.js';
import { idWithCopy } from '../copy.js';
import { applySelection, clickMode, failureDetails, isSelectAll, pickSelection, pruneSelection, renderBulkBar, rowCheckbox, runEach, selectAllCheckbox,
  selectionState, summarizeBulk } from '../bulk.js';
import { beginDrag, draggedAssets, dropPlan } from '../drag.js';
import { accessLabel, formatBytes, formatClock, formatDate, formatDuration, mediaTypeLabel, pageInfo, statusLabel } from '../format.js';
import { icon } from '../icons.js';
import { translate } from '../i18n.js';
import { buildTree, can, canMoveTo, canRunWorkflows, folderPath, hasCap } from '../perm.js';
import { parseFps } from '../player.js';
import { assetMarks, dotsLegend, marksOf, stateDots } from '../marks.js';
import { projectKind, projectLogo } from '../projectlogo.js';
import { sendToWorkflow } from '../workflow-send.js';
import { folderById, mediaToken } from '../store.js';
import { previewNode as assetPreview, previewState } from './asset.js';
import { assetMenuItems, attachAssetMenu } from '../regenerate.js';
import { LEGACY_KEYS, STATUSES, TYPES, criteriaBuilder, criterionFields, criterionLabel, formatWhere, legacyCriteria, parseWhere } from '../criteria.js';
import { savedSearchBar } from '../saved-searches.js';

const PAGE_SIZE = 24;
const VIEW_KEY = 'mam.libraryView';
const FOLDERS_KEY = 'theia.library.foldersFolded';
/** Filtres des champs Oui / non : « pad=oui;pret=non » → { pad: 'oui', pret: 'non' } (anciens liens). Fonction pure (testée). */
export function parseBools(text) {
  const out = {};
  for (const part of String(text || '').split(';')) {
    const [k, v] = part.split('=').map((x) => (x || '').trim());
    if (k && (v === 'oui' || v === 'non')) out[k] = v;
  }
  return out;
}
export const SORTS = [['', 'Tri par défaut'], ['relevance', 'Pertinence'], ['newest', 'Plus récents'], ['oldest', 'Plus anciens'], ['title', 'Titre (A→Z)']];
const TYPE_ICON = { Vidéo: 'media', Audio: 'activity', Image: 'grid', Document: 'list' };

function preferredView(params) {
  if (params.view === 'grid' || params.view === 'list') return params.view;
  try { return localStorage.getItem(VIEW_KEY) || 'list'; } catch { return 'list'; }
}

// Filtres de métadonnées descriptives (paramètres de GET /assets) et leur libellé.
export const META_FILTERS = [['tag', 'Mot-clé'], ['programme', 'Émission'], ['author', 'Journaliste / auteur'], ['location', 'Lieu']];
const frDate = (iso) => (/^\d{4}-\d{2}-\d{2}$/.test(iso || '') ? iso.split('-').reverse().join('/') : iso);

/** Filtres actifs affichés en pastilles retirables : [{ key, label }]. `fieldLabels` : clé → libellé des champs du
 *  schéma (filtre « field »). Fonction pure (testée). */
export function activeFilters(params, fieldLabels = {}, fields = criterionFields()) {
  const label = (list, v) => (list.find(([k]) => k === v) || [v, v])[1];
  const out = [];
  if (params.q) out.push({ key: 'q', label: `« ${params.q} »` });
  if (params.type) out.push({ key: 'type', label: label(TYPES, params.type) });
  if (params.status) out.push({ key: 'status', label: label(STATUSES, params.status) });
  for (const [k, l] of META_FILTERS) if (params[k]) out.push({ key: k, label: `${l} : ${params[k]}` });
  if (params.shot_from || params.shot_to) {
    const text = params.shot_from && params.shot_to ? `du ${frDate(params.shot_from)} au ${frDate(params.shot_to)}`
      : params.shot_from ? `à partir du ${frDate(params.shot_from)}` : `jusqu’au ${frDate(params.shot_to)}`;
    out.push({ key: ['shot_from', 'shot_to'], label: `Tournage ${text}` });
  }
  if (params.field && params.field.includes('=')) {
    const [k, ...rest] = params.field.split('=');
    out.push({ key: 'field', label: `${fieldLabels[k] || k} : ${rest.join('=')}` });
  }
  const bools = parseBools(params.bools);
  if (Object.keys(bools).length) {
    out.push({ key: 'bools', label: Object.entries(bools).map(([k, v]) => `${fieldLabels[k] || k} : ${v === 'oui' ? 'Oui' : 'Non'}`).join(', ') });
  }
  parseWhere(params.where).forEach((c, index) => out.push({ key: 'where', index, label: criterionLabel(c, fields) }));
  if (params.sort) out.push({ key: 'sort', label: label(SORTS, params.sort) });
  return out;
}

/** Les filtres de métadonnées sont-ils renseignés ? (bloc déplié à l'ouverture) */
export const hasMetaFilters = (params) => Boolean(META_FILTERS.some(([k]) => params[k]) || params.shot_from || params.shot_to || params.field || params.bools || params.where);

/** Index de la sélection après une touche ↑ ↓ Début Fin (bornée). Fonction pure (testée). */
export function moveSelection(index, key, count) {
  if (!count) return -1;
  if (key === 'ArrowDown') return Math.min(count - 1, index + 1);
  if (key === 'ArrowUp') return Math.max(0, index < 0 ? 0 : index - 1);
  if (key === 'Home') return 0;
  if (key === 'End') return count - 1;
  return index;
}

const compactSelect = (name, options, value, label) => {
  const id = `flt-${name}`;
  return h('div', { class: 'field' }, h('label', { for: id, class: 'visually-hidden' }, label),
    h('select', { name, id }, options.map(([v, l]) => h('option', { value: v, selected: v === (value || '') }, l))));
};

export async function render({ api, state, params, main, signal, navigate }) {
  const page = Math.max(1, Number(params.page) || 1);
  const view = preferredView(params);
  const folder = params.folder ? folderById(params.folder) : null;
  const go = (changes) => navigate('/library', { ...params, page: undefined, ...changes });
  const cleanups = [];

  const canUploadHere = folder ? can(folder.rights, 'upload') : state.folders.some((f) => can(f.rights, 'upload'));
  const header = pageHeader(folder ? `Médias — ${folder.name}` : 'Médias',
    folder && folder.access ? h('span', { class: `badge badge-access badge-${folder.access}`, title: 'Votre accès à ce dossier' },
      `Votre accès : ${accessLabel(folder)}`) : null,
    // Dépôt dans le dossier affiché seulement : sans dossier, c'est le bouton « Déposer » de l'en-tête.
    folder && canUploadHere ? h('a', { class: 'btn btn-primary', href: `#/upload?folder=${folder.id}` }, icon('upload'), 'Déposer ici') : null);

  if (!state.folders.length) {
    replace(main, header, stateBox({ kind: 'info', title: 'Aucun dossier accessible',
      message: 'Vous n’avez encore accès à aucun dossier. Demandez un accès (Lecture seule ou Modification) à un administrateur ou au responsable d’un dossier.' }));
    return undefined;
  }

  // --- Arborescence (et cibles du glisser-déposer) ---
  const treeNav = h('nav', { class: 'card', 'aria-label': 'Dossiers' }, h('h2', { class: 'visually-hidden' }, 'Dossiers'));
  const moveMsg = h('div', { 'aria-live': 'polite' });
  let dragged = null;   // médias en cours de glissement (dragover ne donne pas accès aux données)
  let endLook = null;
  let reopened = false;   // colonne repliée, ouverte le temps du glissement
  const targets = () => [...treeNav.querySelectorAll('button[data-folder]')];
  const planFor = (folderId) => dropPlan(dragged, folderById(folderId), state.folders, state.me);
  const markTargets = () => {
    treeNav.classList.add('drag-active');
    layout.classList.add('is-moving');
    if (foldersFolded) { reopened = true; foldFolders(false, false); }
    for (const b of targets()) {
      const { ok } = planFor(b.dataset.folder);
      b.classList.toggle('drop-ok', ok);
      b.classList.toggle('drop-no', !ok);
    }
  };
  const clearTargets = () => {
    dragged = null;
    if (endLook) endLook();
    endLook = null;
    treeNav.classList.remove('drag-active');
    layout.classList.remove('is-moving');
    if (reopened) { reopened = false; foldFolders(true, false); }
    for (const b of targets()) b.classList.remove('drop-ok', 'drop-no', 'drop-hover');
  };
  /** Classe des médias dans un dossier ; « Annuler le déplacement » remet chacun dans son dossier d'origine. */
  const moveTo = async (assets, target) => {
    formMessage(moveMsg, 'info', assets.length > 1 ? `Déplacement de ${assets.length} médias…` : 'Déplacement…');
    const result = await runEach(assets.map((a) => a.id), (id) => api.moveAsset(id, target.id));
    const done = assets.filter((a) => result.succeeded.includes(a.id));
    const title = (id) => `« ${assets.find((a) => a.id === id)?.title ?? id} »`;
    const { kind, text, reasons } = summarizeBulk(result, { verb: 'classé', where: ` dans « ${target.name} »`, one: 'média', many: 'médias', nameOf: title });
    formMessage(moveMsg, kind, assets.length === 1 && done.length ? `« ${assets[0].title} » classé dans « ${target.name} ».` : text);
    const details = failureDetails(reasons);
    if (details) moveMsg.append(details);
    if (done.length) {
      moveMsg.firstChild.append(' ', h('button', { type: 'button', class: 'btn btn-small', id: 'undo-move', onclick: async (e) => {
        e.currentTarget.disabled = true;
        const back = await runEach(done.map((a) => a.id), (id) => api.moveAsset(id, done.find((a) => a.id === id).folder_id));
        const r = summarizeBulk(back, { verb: 'remis', where: ' à sa place', one: 'média', many: 'médias', nameOf: title });
        formMessage(moveMsg, r.kind, r.kind === 'ok' ? 'Déplacement annulé.' : r.text);
        const refused = failureDetails(r.reasons);
        if (refused) moveMsg.append(refused);
        announce('Déplacement annulé.');
        await load();
      } }, 'Annuler le déplacement'));
    }
    announce(text);
    done.forEach((a) => checked.delete(a.id));
    await load();
  };
  const dropTarget = (btn, folderNode) => {
    const over = (e) => {
      if (!dragged) return;
      const { ok } = planFor(folderNode.id);
      e.dataTransfer.dropEffect = ok ? 'move' : 'none';
      if (ok) { e.preventDefault(); btn.classList.add('drop-hover'); }
    };
    btn.addEventListener('dragenter', over);
    btn.addEventListener('dragover', over);
    btn.addEventListener('dragleave', (e) => { if (!btn.contains(e.relatedTarget)) btn.classList.remove('drop-hover'); });
    btn.addEventListener('drop', (e) => {
      e.preventDefault();
      if (!dragged) return;
      const { ok, moving } = planFor(folderNode.id);
      clearTargets();
      if (ok) moveTo(moving, folderById(folderNode.id));
    });
    return btn;
  };
  /** Rend un média glissable si l'on peut le modifier dans son dossier actuel. Coché : toute la sélection suit. */
  const draggable = (el, asset) => {
    const source = folderById(asset.folder_id);
    if (!source || !can(source.rights, 'edit')) return el;
    el.setAttribute('draggable', 'true');
    el.classList.add('is-draggable');
    el.addEventListener('dragstart', (e) => {
      dragged = draggedAssets(asset, items, checked);
      endLook = beginDrag(e, dragged, (id) => results.querySelector(`[data-asset="${id}"]`));
      setTimeout(() => { if (dragged) markTargets(); });      // changer la page pendant « dragstart » annule le geste (Chrome)
    });
    el.addEventListener('dragend', clearTargets);
    return el;
  };
  const node = (n) => h('li', {},
    dropTarget(h('button', { type: 'button', 'data-folder': n.id, 'aria-current': n.id === params.folder ? 'true' : null,
      onclick: () => go({ folder: n.id }) }, icon('folder', { size: 16 }), n.name), n),
    n.children.length ? h('ul', {}, n.children.map(node)) : null);
  treeNav.append(h('ul', { class: 'tree' },
    h('li', {}, h('button', { type: 'button', 'aria-current': params.folder ? null : 'true', onclick: () => go({ folder: undefined }) },
      icon('media', { size: 16 }), 'Tous mes dossiers')),
    buildTree(state.folders).map(node)));

  // Colonne repliable (bouton ou touche E, comme les panneaux des workflows) : plus de place pour les médias. Choix gardé sur ce poste.
  let foldersFolded = false;
  try { foldersFolded = localStorage.getItem(FOLDERS_KEY) === '1'; } catch { /* stockage indisponible */ }
  const foldButton = h('button', { type: 'button', class: 'btn btn-small btn-quiet wf-fold', 'aria-controls': 'library-folders', 'aria-keyshortcuts': 'E',
    onclick: () => foldFolders(!foldersFolded) });
  treeNav.prepend(foldButton);
  treeNav.querySelector('.tree').id = 'library-folders';
  function foldFolders(on, save = true) {
    foldersFolded = on;
    if (save) try { localStorage.setItem(FOLDERS_KEY, on ? '1' : '0'); } catch { /* stockage indisponible */ }
    const label = on ? 'Déplier les dossiers' : 'Replier les dossiers';
    foldButton.setAttribute('aria-expanded', String(!on));
    foldButton.setAttribute('aria-label', label);
    foldButton.title = `${translate(label)} (E)`;
    replace(foldButton, icon('chevron', { cls: `wf-fold-icon wf-fold-side${on ? ' wf-folded' : ''}` }));
    treeNav.querySelector('.tree').hidden = on;
    layout.classList.toggle('folders-folded', on);
  }
  document.addEventListener('keydown', (e) => {
    if (e.key.toLowerCase() !== 'e' || e.ctrlKey || e.metaKey || e.altKey || e.repeat || document.querySelector('dialog[open]')) return;
    const el = document.activeElement;
    if (el && (el.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName))) return;
    e.preventDefault();
    foldFolders(!foldersFolded);
  }, { signal });

  // --- Recherche et filtres (une ligne) ---
  const q = h('input', { type: 'search', name: 'q', id: 'flt-q', value: params.q || '', placeholder: 'Titre, nom de fichier, premiers mots, ID…',
    'aria-describedby': 'flt-help', autocomplete: 'off' });
  const fieldDefs = await api.metadataFields(signal).catch(() => []);    // filtre « autre champ » (repli : aucun)
  const fieldLabels = Object.fromEntries(fieldDefs.map((f) => [f.key, f.label]));
  const filters = activeFilters(params, fieldLabels, criterionFields(fieldDefs));
  // Recherche avancée : les filtres d'anciens liens (tag=, field=…) y sont repris en critères.
  const builder = criteriaBuilder({ criteria: [...legacyCriteria(params), ...parseWhere(params.where)], defs: fieldDefs });
  const metaBlock = h('details', { class: 'meta-filters', open: hasMetaFilters(params) }, h('summary', {}, 'Recherche avancée'), builder.node);
  const form = h('form', { role: 'search', class: 'card filter-bar', 'aria-label': 'Rechercher des médias' },
    h('div', { class: 'filters' },
      h('div', { class: 'search-field' }, h('label', { for: 'flt-q', class: 'visually-hidden' }, 'Rechercher'), icon('search'), q),
      compactSelect('type', TYPES, params.type, 'Type'),
      compactSelect('status', STATUSES, params.status, 'Statut'),
      compactSelect('sort', SORTS, params.sort, 'Tri'),
      h('button', { type: 'submit', class: 'btn' }, icon('search', { size: 15 }), 'Rechercher')),
    h('div', { class: 'filter-more' }, metaBlock, savedSearchBar({ api, params, navigate, signal })),
    h('p', { class: 'visually-hidden', id: 'flt-help' }, 'Début du nom ou premiers mots (« reu », « réunion éq ») ; majuscules et accents indifférents.'),
    filters.length ? h('ul', { class: 'active-filters', 'aria-label': 'Filtres actifs' },
      filters.map((f) => h('li', { class: 'filter-chip' }, f.label,
        h('button', { type: 'button', 'aria-label': `Retirer le filtre ${f.label}`, title: 'Retirer ce filtre',
          onclick: () => go(f.key === 'where' ? { where: formatWhere(parseWhere(params.where).filter((_, i) => i !== f.index)) }
            : Object.fromEntries([f.key].flat().map((k) => [k, undefined]))) }, icon('close', { size: 14 })))),
      h('li', {}, h('a', { class: 'btn btn-quiet btn-small', href: `#/library${params.folder ? `?folder=${params.folder}` : ''}` }, 'Effacer les filtres'))) : null);
  const values = () => {
    const where = builder.read();
    if (where === null) return null;                     // valeur à corriger : signalée dans la ligne
    const v = { ...Object.fromEntries(new FormData(form).entries()), ...Object.fromEntries(LEGACY_KEYS.map((k) => [k, undefined])), where };
    for (const k of Object.keys(v)) if (v[k] === '') v[k] = undefined;
    return v;
  };
  const apply = () => {
    const v = values();
    if (!v) return;
    const before = location.hash;
    go(v);
    if (location.hash === before) load();                 // même recherche relancée : la liste est relue
  };
  form.addEventListener('submit', (e) => { e.preventDefault(); apply(); });
  form.querySelectorAll('.filters select').forEach((s) => s.addEventListener('change', apply));

  // --- Choix de la vue (boutons radio : accessible au clavier) ---
  const viewSwitch = h('fieldset', { class: 'segmented' }, h('legend', { class: 'visually-hidden' }, 'Affichage'),
    [['list', 'Liste', 'list'], ['grid', 'Vignettes', 'grid']].map(([v, label, ic]) => h('label', {},
      h('input', { type: 'radio', name: 'view', value: v, checked: v === view, onchange: () => {
        try { localStorage.setItem(VIEW_KEY, v); } catch { /* stockage indisponible */ }
        navigate('/library', { ...params, view: v });
      } }), icon(ic, { size: 15 }), h('span', {}, label))));

  const results = h('section', { 'aria-labelledby': 'h-results', class: 'results' }, loadingState('Recherche en cours…'));
  const pane = h('aside', { class: 'card preview-pane', 'aria-labelledby': 'pane-title', hidden: true });
  const layout = h('div', { class: 'library' }, treeNav, h('div', {}, form, moveMsg, results), pane);
  foldFolders(foldersFolded, false);
  // Même bouton de retour que la fiche d'un média : le dossier parent, ou tous les dossiers.
  const parent = folder ? folderPath(state.folders, folder.id).at(-2) : null;
  const back = folder ? h('a', { class: 'back-link', href: parent ? `#/library?folder=${parent.id}` : '#/library' },
    icon('back', { size: 16 }), h('span', {}, parent ? `Dossier ${parent.name}` : 'Tous mes dossiers')) : null;
  replace(main, back, header, layout);
  if (params.folder && !folder) {
    replace(results, stateBox({ kind: 'empty', title: 'Dossier introuvable',
      message: 'Ce dossier n’existe pas ou vous n’y avez pas accès.', actions: [h('a', { class: 'btn', href: '#/library' }, 'Tous mes dossiers')] }));
    return undefined;
  }

  // --- Sélection et panneau d'aperçu ---
  let items = [];
  let token = null;
  let selected = -1;
  let single = null;                   // média du dernier clic simple : Ctrl + clic sur un autre les prend tous les deux
  let paneSeq = 0;
  let paneCleanup = null;
  const rows = () => [...results.querySelectorAll('[data-asset]')];
  const closePane = () => {
    paneCleanup?.();
    paneCleanup = null;
    pane.hidden = true;
    layout.classList.remove('with-preview');
    replace(pane);
    rows().forEach((r) => r.setAttribute('aria-selected', 'false'));
    selected = -1;
    single = null;
  };
  /** Focus sans ouvrir l'aperçu (souris, sélection multiple) : les touches de la liste suivent. */
  let quiet = false;
  const focusRow = (index) => {
    quiet = true;
    rows().forEach((r, i) => { r.tabIndex = i === index ? 0 : -1; if (i === index) r.focus({ preventScroll: r.matches(':hover') }); });
    quiet = false;
  };
  const select = (index, { focus = false } = {}) => {
    const list = rows();
    if (index < 0 || index >= list.length) return;
    selected = index;
    single = items[index].id;
    list.forEach((r, i) => { r.setAttribute('aria-selected', String(i === index)); r.tabIndex = i === index ? 0 : -1; });
    if (focus) list[index].focus();
    showPane(items[index]);
  };
  async function showPane(asset) {
    const seq = ++paneSeq;
    paneCleanup?.();
    paneCleanup = null;
    pane.hidden = false;
    layout.classList.add('with-preview');
    const close = h('button', { type: 'button', class: 'btn btn-quiet btn-icon', 'aria-label': 'Fermer l’aperçu', title: 'Fermer l’aperçu (Échap)',
      onclick: () => { const i = selected; closePane(); focusRow(i); } }, icon('close'));
    const head = h('div', { class: 'pane-head' }, h('h2', { id: 'pane-title' }, asset.title), close);
    const body = h('div', { class: 'pane-body' }, loadingState('Chargement de l’aperçu…'));
    replace(pane, head, body);
    let detail;
    try {
      detail = await api.asset(asset.id, signal);
    } catch (err) {
      if (seq !== paneSeq || signal.aborted) return;
      replace(body, errorState(err, { onRetry: () => showPane(asset), what: 'l’aperçu' }));
      return;
    }
    if (seq !== paneSeq || signal.aborted) return;
    if (!token && (detail.derivatives || []).some((d) => d.status === 'ready')) {
      try { token = await mediaToken(api); } catch { token = null; }
    }
    replace(body, ...paneContent(detail));
  }
  function paneContent(a) {
    const st = previewState(a);
    const meta = a.media_metadata || {};
    const video = (meta.streams || []).find((s) => s.codec_type === 'video');
    let previewNode;
    if ((st.mode === 'video' && token) || st.mode === 'live') {
      // Lecteur commun de Theia (celui de la fiche) : proxy définitif, ou proxy provisoire d'un ingest en direct.
      previewNode = assetPreview(a, token, null, false, () => showPane(a), api, { scope: 'container', container: pane });
      paneCleanup = previewNode.destroy || null;
    } else if ((st.mode === 'image' || st.mode === 'video') && token) {
      previewNode = h('div', { class: 'preview has-media' }, h('img', { src: mediaUrl(a.id, 'thumbnail', token), alt: `Vignette de « ${a.title} »` }));
    } else {
      const text = st.mode === 'pending' ? 'Aperçu en préparation.' : st.mode === 'failed' ? 'Aperçu indisponible : le traitement a échoué.'
          : 'Pas d’aperçu pour ce type de média.';
      previewNode = h('div', { class: 'preview' }, projectLogo(a.filename, 96) || h('p', {}, text));
    }
    const f = a.folder_id ? folderById(a.folder_id) : null;
    const pair = (k, v) => [h('dt', {}, k), h('dd', {}, v ?? '—')];
    return [previewNode,
      h('div', { class: 'actions' },
        h('a', { class: 'btn btn-primary', href: `#/assets/${a.id}` }, icon('open'), 'Ouvrir la fiche'),
        token && hasCap(state.me, 'assets.download') ? h('a', { class: 'btn', href: mediaUrl(a.id, 'original', token), download: a.filename }, icon('download'), 'Original') : null),
      h('dl', { class: 'meta' },
        ...pair('ID', h('span', { class: 'mono asset-code' }, idWithCopy(a.code))),
        ...pair('Statut', [statusBadge(a.status), assetMarks(a)]),
        ...pair('Type', mediaTypeLabel(a.mime_type)),
        ...pair('Durée', formatDuration(a.duration_seconds)),
        ...pair('Image', video ? `${video.width || '?'}×${video.height || '?'} · ${video.codec_name || ''}${video.r_frame_rate ? ` · ${String(parseFps(meta)).replace('.', ',')} i/s` : ''}` : null),
        ...pair('Taille', formatBytes(a.size_bytes)),
        ...pair('Fichier', h('span', { class: 'mono' }, a.filename)),
        ...pair('Dossier', f ? folderPath(state.folders, f.id).map((x) => x.name).join(' › ') : null),
        ...pair('Déposé le', formatDate(a.created_at))),
      a.error ? h('p', { class: 'field-error' }, a.error) : null];
  }
  results.addEventListener('keydown', (e) => {
    const list = rows();
    if (list.length && isSelectAll(e)) {                               // Ctrl/Cmd + A : tous les médias affichés
      e.preventDefault();
      sel.setAll(true);
      announce(`${items.length} média${items.length > 1 ? 's' : ''} sélectionné${items.length > 1 ? 's' : ''}.`);
      return;
    }
    if (e.key === 'Escape' && pane.hidden && checked.size) {           // Échap : vider la sélection
      e.preventDefault();
      sel.setAll(false);
      announce('Sélection vidée.');
      return;
    }
    const inRow = e.target.closest?.('[data-asset]');
    if (!list.length || (!inRow && e.target !== results)) return;
    if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(e.key)) {
      e.preventDefault();
      const current = inRow ? list.indexOf(inRow) : selected;
      const next = moveSelection(current, e.key, list.length);
      if (e.shiftKey) {                                                // Maj + flèche : étend la sélection
        if (!checked.size) anchor = items[Math.max(0, current)]?.id;
        sel.pick(items[next].id, 'range', false);
        focusRow(next);
      } else select(next, { focus: true });
    } else if (e.key === 'Enter' && inRow && e.target === inRow) {
      e.preventDefault();
      navigate(`/assets/${inRow.dataset.asset}`);
    } else if (e.key === ' ' && inRow && e.target === inRow) {          // Espace : cocher / décocher ; Maj + Espace : plage
      e.preventDefault();
      sel.gesture(inRow.dataset.asset, e.shiftKey ? 'range' : 'toggle');

    } else if (e.key === 'Escape' && !pane.hidden) {
      e.preventDefault();
      const i = selected;
      closePane();
      focusRow(i);
    }
  });
  const onEsc = (e) => { if (e.key === 'Escape' && !pane.hidden && pane.contains(e.target)) { const i = selected; closePane(); focusRow(i); } };
  document.addEventListener('keydown', onEsc);
  cleanups.push(() => document.removeEventListener('keydown', onEsc), () => paneCleanup?.());

  const load = async () => {
    replace(results, loadingState('Recherche en cours…'));
    closePane();
    let data;
    try {
      data = await api.searchAssets({ q: params.q, type: params.type, status: params.status, sort: params.sort,
        folder_id: params.folder, tag: params.tag, programme: params.programme, author: params.author, location: params.location,
        shot_from: params.shot_from, shot_to: params.shot_to, field: [params.field, ...Object.entries(parseBools(params.bools)).map(([k, v]) => `${k}=${v}`)], where: params.where, limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE }, signal);
    } catch (err) {
      if (err.name === 'AbortError' || signal.aborted) return;
      replace(results, errorState(err, { onRetry: load, what: 'les résultats' }));
      return;
    }
    state.search = { backend: data.backend, degraded: data.degraded, at: new Date() };
    if (data.items.some((a) => a.thumbnail_ready)) {
      try { token = await mediaToken(api); } catch { token = null; }  // sans jeton : symboles du type de média
    }
    if (signal.aborted) return;
    items = data.items;
    renderResults(data);
  };

  // --- Sélection multiple et actions groupées (page affichée) ---
  const checked = new Set();
  const bulkHost = h('div', { hidden: true });
  const bulkMsg = h('div', { 'aria-live': 'polite' });
  const nameOf = (id) => `« ${items.find((a) => a.id === id)?.title ?? id} »`;
  let anchor = null;                // dernier élément coché ou décoché (point de départ de Maj + clic)
  const ids = () => items.map((a) => a.id);
  const sel = {
    isChecked: (id) => checked.has(id),
    // Case cochée : Maj = plage depuis l'ancre ; sinon l'élément seul (Ctrl/Cmd ou non : les autres restent cochés).
    toggle(id, on, e) {
      if (e?.shiftKey && anchor) applySelection(checked, ids(), id, { mode: 'range', anchor });
      else { if (on) checked.add(id); else checked.delete(id); anchor = id; }
      this.refresh();
    },
    // Clic sur le média : seul, il devient le point de départ (la sélection précédente est oubliée) ; Ctrl et Maj la composent.
    start(id) { anchor = id; if (checked.size) { checked.clear(); this.refresh(); } },
    pick(id, mode, keep) {
      anchor = pickSelection(checked, ids(), id, { mode, anchor, current: single, keep });
      single = null;
      rows().forEach((r) => r.setAttribute('aria-selected', 'false'));     // seule la sélection reste en surbrillance
      this.refresh();
    },
    gesture(id, mode) { anchor = applySelection(checked, ids(), id, { mode, anchor }); this.refresh(); },
    setAll(on) { for (const a of items) { if (on) checked.add(a.id); else checked.delete(a.id); } if (!on) anchor = null; this.refresh(); },
    refresh() {
      for (const box of results.querySelectorAll('.row-check[data-id]')) box.checked = checked.has(box.dataset.id);
      const all = results.querySelector('.row-check[data-all]');
      if (all) { const st = selectionState(items.map((a) => a.id), checked); all.checked = st === 'all'; all.indeterminate = st === 'some'; }
      drawBulk();
    },
  };
  function report(result, verb, where = '') {
    const { kind, text, reasons } = summarizeBulk(result, { verb, where, one: 'média', many: 'médias', nameOf });
    replace(bulkMsg, h('p', { class: `form-msg form-msg-${kind === 'ok' ? 'ok' : 'error'}`, role: kind === 'ok' ? 'status' : 'alert' }, text), failureDetails(reasons));
    announce(text);
  }
  function drawBulk() {
    const chosen = items.filter((a) => checked.has(a.id));
    const deletable = hasCap(state.me, 'assets.delete') ? chosen.filter((a) => can(folderById(a.folder_id)?.rights, 'delete')) : [];
    const targets = state.folders.filter((f) => chosen.length && chosen.every((a) => canMoveTo(a, f, state.folders, state.me)))
      .map((f) => ({ f, label: folderPath(state.folders, f.id).map((x) => x.name).join(' › ') })).sort((x, y) => x.label.localeCompare(y.label, 'fr'));
    const target = h('select', { id: 'bulk-move-target', 'aria-label': 'Dossier de destination', disabled: !targets.length },
      targets.length ? targets.map(({ f, label }) => h('option', { value: f.id }, label)) : h('option', {}, 'Aucun dossier possible'));
    const hasProject = chosen.some((a) => projectKind(a.filename));
    renderBulkBar(bulkHost, { count: chosen.length, noun: 'média', onClear: () => { checked.clear(); sel.refresh(); },
      actions: [
        h('span', { class: 'bulk-move' }, target, h('button', { type: 'button', class: 'btn btn-small requires-online', disabled: !targets.length,
          title: targets.length ? null : 'Aucun dossier où vous pouvez classer tous ces médias (droit Modification sur les dossiers d’origine et de destination).',
          onclick: async (e) => {
            const btn = e.currentTarget; btn.disabled = true;
            const dest = folderById(target.value);
            const result = await runEach(chosen.map((a) => a.id), (id) => api.moveAsset(id, dest.id));
            report(result, 'classé', ` dans « ${dest.name} »`);
            checked.clear(); await load();
          } }, 'Déplacer')),
        canRunWorkflows(state.me) ? h('button', { type: 'button', class: 'btn btn-small requires-online', id: 'bulk-workflow', disabled: hasProject,
          title: hasProject ? 'Un projet de montage ne s’envoie pas vers un workflow : retirez-le de la sélection.' : null,
          onclick: () => sendToWorkflow({ api, assets: chosen, host: bulkMsg, onDone: () => { checked.clear(); sel.refresh(); } }) },
          icon('flow'), 'Envoyer vers un workflow…') : null,
        h('button', { type: 'button', class: 'btn btn-danger btn-small requires-online', disabled: !deletable.length,
          title: deletable.length ? null : 'Droit de suppression absent sur les dossiers de ces médias.',
          onclick: async () => {
            const refused = chosen.length - deletable.length;
            const ok = await confirmDialog({ title: `Supprimer ${chosen.length} média${chosen.length > 1 ? 's' : ''} ?`, confirmLabel: `Supprimer ${chosen.length} média${chosen.length > 1 ? 's' : ''}`,
              message: 'Suppression définitive : fiche, vignette, proxy, format pivot et fichier original déposé dans Theia.',
              consequences: [
                `${chosen.length} média${chosen.length > 1 ? 's sélectionnés' : ' sélectionné'} sur cette page.`,
                refused ? `${refused} sans droit de suppression : ${refused > 1 ? 'ils seront refusés' : 'il sera refusé'} et ${refused > 1 ? 'resteront' : 'restera'} en place.` : null,
                'Les fichiers indexés sur un stockage réseau (SMB/NFS) ne sont pas supprimés de ce stockage.',
                'Cette action est irréversible.'].filter(Boolean) });
            if (!ok) return;
            let result;
            try { result = await api.deleteAssets(chosen.map((a) => a.id)); } catch (err) { formMessage(bulkMsg, 'error', `Suppression impossible : ${err.message}`); return; }
            report(result, 'supprimé');
            checked.clear(); await load();
          } }, `Supprimer${deletable.length ? ` (${deletable.length})` : ''}…`),
      ] });
  }

  function renderResults(data) {
    pruneSelection(checked, data.items.map((a) => a.id));
    if (anchor && !checked.has(anchor) && !data.items.some((a) => a.id === anchor)) anchor = null;
    const info = pageInfo(data.total, PAGE_SIZE, (page - 1) * PAGE_SIZE);
    const filtered = Boolean(params.q || params.type || params.status || hasMetaFilters(params));
    const count = data.total >= 10000 ? 'Plus de 10 000 médias' : `${data.total} média${data.total > 1 ? 's' : ''}`;
    const children = [h('div', { class: 'results-bar' },
      h('h2', { id: 'h-results', class: 'visually-hidden' }, 'Résultats'),
      h('p', { role: 'status' }, count, data.total > PAGE_SIZE ? ` — page ${info.page} sur ${info.pages}` : ''),
      data.items.length ? h('span', { class: 'kbd-help' }, h('kbd', {}, '↑'), h('kbd', {}, '↓'), ' aperçu · ', h('kbd', {}, 'Entrée'), ' ouvrir · clic droit ou ', h('kbd', {}, 'Maj+F10'), ' actions') : null,
      viewSwitch)];
    if (data.degraded) {
      children.push(h('p', { class: 'notice notice-warn', role: 'status' },
        'Recherche simplifiée : le moteur de recherche est momentanément indisponible. Les résultats viennent de la base : chaque mot est cherché n’importe où dans le titre ou le nom de fichier, sans tri par pertinence.'));
    }
    // Compte-rendu de la dernière action groupée et barre d'actions : présents même si la liste est désormais vide
    // (barre alors masquée, sélection vide).
    children.push(bulkMsg);
    drawBulk();
    if (!data.items.length) {
      children.push(filtered
        ? stateBox({ kind: 'empty', title: 'Aucun média ne correspond à ces critères',
          message: 'Essayez le début d’un autre mot, retirez un filtre ou utilisez « Effacer les filtres » ci-dessus.' })
        : stateBox({ kind: 'empty', title: folder ? 'Ce dossier ne contient aucun média' : 'Aucun média',
          message: [folder ? 'Les sous-dossiers ne sont pas inclus : choisissez-les dans l’arborescence.' : null,
            canUploadHere ? (folder ? 'Pour y importer un média : « Déposer ici ».' : 'Pour importer un média : « Déposer » en haut de la page.') : null]
            .filter(Boolean).join(' ') || null }));
      replace(results, ...children, bulkHost);
      announce('Aucun résultat.');
      return;
    }
    const decorate = (el, a, i) => {
      draggable(el, a);
      el.setAttribute('aria-selected', 'false');
      el.tabIndex = i === 0 ? 0 : -1;
      // Maj, Ctrl : pas de sélection de texte. Clic droit : pas de focus, l'aperçu décalerait la liste et le menu serait celui d'un autre média.
      // Bouton gauche : l'aperçu attend la fin du clic, il gênerait un glissement.
      el.addEventListener('mousedown', (e) => {
        if (clickMode(e) || e.button === 2) { e.preventDefault(); return; }
        if (e.button === 0 && !e.target.closest('a, button, .row-check')) { quiet = true; setTimeout(() => { quiet = false; }); }
      });
      el.addEventListener('click', (e) => {
        if (e.target.closest('.row-check, button')) return;
        const mode = clickMode(e);                  // Ctrl/Cmd + clic : ajoute ou retire ; Maj + clic : plage, même sur le titre
        if (mode) { e.preventDefault(); sel.pick(a.id, mode, e.ctrlKey || e.metaKey); focusRow(i); return; }
        if (e.target.closest('a')) return;
        if (e.pointerType !== 'touch') sel.start(a.id);         // au doigt, sans Ctrl : les cases cochées restent
        select(i, { focus: true });                 // clic simple : aperçu, comme avant
      });
      el.addEventListener('dblclick', (e) => { if (!e.target.closest('a')) navigate(`/assets/${a.id}`); });
      el.addEventListener('focus', () => { if (!quiet && selected !== i && document.activeElement === el) select(i); });
      attachAssetMenu(el, () => assetMenuItems({ api, asset: a, folder: folderById(a.folder_id), host: moveMsg, navigate, me: state.me }), a);
      return el;
    };
    if (view === 'grid') {
      children.push(h('div', { class: 'grid-select' }, h('label', {},
        selectAllCheckbox('Sélectionner tous les médias de la page', selectionState(data.items.map((a) => a.id), checked), (on) => sel.setAll(on)), ' Tout sélectionner (page)')));
    }
    children.push(view === 'grid' ? gridView(data.items, token, decorate, sel) : listView(data.items, decorate, token, sel), dotsLegend());
    if (info.pages > 1) {
      children.push(h('nav', { class: 'pager', 'aria-label': 'Pagination' },
        h('button', { type: 'button', class: 'btn', disabled: !info.hasPrev, onclick: () => navigate('/library', { ...params, page: page - 1 }) }, '← Précédente'),
        h('span', {}, `Page ${info.page} sur ${info.pages}`),
        h('button', { type: 'button', class: 'btn', disabled: !info.hasNext, onclick: () => navigate('/library', { ...params, page: page + 1 }) }, 'Suivante →')));
    }
    if (state.folders.some((f) => can(f.rights, 'edit'))) {
      children.push(h('p', { class: 'help' }, 'Classer : glissez un média sur un dossier de l’arborescence (droit « Modification » sur les deux dossiers). Sans souris : « Déplacer vers » sur la fiche du média.'));
    }
    replace(results, ...children, bulkHost);
    sel.refresh();
    announce(`${count} trouvé${data.total > 1 ? 's' : ''}.`);
  }

  await load();
  return () => cleanups.forEach((fn) => fn());
}

function thumbFor(a, token) {
  const type = mediaTypeLabel(a.mime_type);
  const symbol = projectLogo(a.filename, 32) || icon(TYPE_ICON[type] || 'empty', { size: 16 });
  const box = h('span', { class: 'row-thumb', 'aria-hidden': 'true' }, symbol);
  if (token && a.thumbnail_ready) {
    const img = h('img', { src: mediaUrl(a.id, 'thumbnail', token), alt: '', loading: 'lazy', decoding: 'async' });
    img.addEventListener('error', () => replace(box, symbol));
    replace(box, img);
  }
  return box;
}

function checkCell(sel, a, tag = 'td') {
  if (!sel) return null;
  const box = rowCheckbox(`Sélectionner « ${a.title} »`, sel.isChecked(a.id), (on, e) => sel.toggle(a.id, on, e));
  box.dataset.id = a.id;
  return h(tag, { class: 'check-cell' }, box);
}

function listView(items, decorate = (el) => el, token = null, sel = null) {
  const allBox = sel ? selectAllCheckbox('Sélectionner tous les médias de la page', 'none', (on) => sel.setAll(on)) : null;
  return h('div', { class: 'table-wrap' }, h('table', { class: 'media-table' },
    h('caption', { class: 'visually-hidden' }, 'Médias (↑ ↓ pour l’aperçu, Espace pour cocher, Entrée pour ouvrir la fiche)'),
    h('thead', {}, h('tr', {}, sel ? h('th', { scope: 'col', class: 'check-cell' }, allBox) : null, h('th', { scope: 'col' }, 'Titre'), h('th', { scope: 'col' }, 'Type'), h('th', { scope: 'col' }, 'Statut'),
      h('th', { scope: 'col', class: 'num' }, 'Durée'), h('th', { scope: 'col', class: 'num' }, 'Taille'), h('th', { scope: 'col' }, 'Déposé le'))),
    h('tbody', {}, items.map((a, i) => decorate(h('tr', { 'data-asset': a.id, 'aria-label': `${a.title}, ${statusLabel(a.status)}` },
      checkCell(sel, a),
      h('td', {}, h('div', { class: 'media-title' }, thumbFor(a, token),
        h('div', { class: 'truncate' }, h('a', { href: `#/assets/${a.id}` }, a.title), h('div', { class: 'muted mono truncate' }, idWithCopy(a.code), a.code ? ` · ${a.filename}` : a.filename)))),
      h('td', {}, mediaTypeLabel(a.mime_type)), h('td', {}, stateDots(a)),
      h('td', { class: 'num' }, formatClock(a.duration_seconds)), h('td', { class: 'num' }, formatBytes(a.size_bytes)),
      h('td', { class: 'num' }, formatDate(a.created_at))), a, i)))));
}

function gridView(items, token = null, decorate = (el) => el, sel = null) {
  return h('ul', { class: 'grid' }, items.map((a, i) => {
    const type = mediaTypeLabel(a.mime_type);
    const symbol = projectLogo(a.filename, 72) || icon(TYPE_ICON[type] || 'empty', { size: 28 });
    const thumb = h('div', { class: 'thumb', 'aria-hidden': 'true' }, symbol);
    if (token && a.thumbnail_ready) {
      // Vignette servie par l'API ; en cas d'échec, retour au symbole du type de média.
      const img = h('img', { src: mediaUrl(a.id, 'thumbnail', token), alt: '', loading: 'lazy', decoding: 'async' });
      img.addEventListener('error', () => { thumb.classList.remove('has-img'); replace(thumb, symbol); });
      thumb.classList.add('has-img');
      replace(thumb, img);
    }
    if (a.duration_seconds) thumb.append(h('span', { class: 'duration' }, formatClock(a.duration_seconds)));
    return decorate(h('li', { 'data-asset': a.id, 'aria-label': `${a.title}, ${marksOf(a).map((m) => `${m.text.toLowerCase()}, `).join('')}${statusLabel(a.status)}` }, h('div', { class: `card tile` },
      sel ? h('span', { class: 'tile-check' }, checkCell(sel, a, 'span')) : null,
      thumb,
      h('a', { class: 'tile-title', href: `#/assets/${a.id}` }, a.title),
      h('span', { class: 'tile-meta' }, (() => {
        const meta = `${a.code ? `${a.code} · ` : ''}${type} · ${formatBytes(a.size_bytes)}`;
        return h('span', { title: meta }, idWithCopy(a.code), a.code ? meta.slice(a.code.length) : meta);              // texte complet au survol s'il est tronqué
      })(), stateDots(a)))), a, i);
  }));
}

export { listView, gridView };
