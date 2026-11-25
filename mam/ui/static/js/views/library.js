// Bibliothèque : dossiers, recherche, filtres, tri, pagination serveur, vues liste / vignettes.
import { announce, errorState, field, h, loadingState, missingApi, pageHeader, replace, stateBox, statusBadge } from '../dom.js';
import { formatBytes, formatDate, formatDuration, mediaTypeLabel, pageInfo } from '../format.js';
import { buildTree, can, folderPath } from '../perm.js';
import { folderById } from '../store.js';

const PAGE_SIZE = 24;
const VIEW_KEY = 'mam.libraryView';
const SORTS = [['', 'Par défaut'], ['relevance', 'Pertinence'], ['newest', 'Plus récents'], ['oldest', 'Plus anciens'], ['title', 'Titre (A→Z)']];
const TYPES = [['', 'Tous les types'], ['video', 'Vidéo'], ['audio', 'Audio'], ['image', 'Image'], ['application', 'Document']];
const STATUSES = [['', 'Tous les statuts'], ['pending', 'En attente'], ['processing', 'En cours'], ['indexed', 'Indexé'], ['failed', 'En échec']];

function preferredView(params) {
  if (params.view === 'grid' || params.view === 'list') return params.view;
  try { return localStorage.getItem(VIEW_KEY) || 'list'; } catch { return 'list'; }
}

const select = (name, options, value, label) => field({ label,
  input: h('select', { name }, options.map(([v, l]) => h('option', { value: v, selected: v === (value || '') }, l))) });

export async function render({ api, state, params, main, signal, navigate }) {
  const page = Math.max(1, Number(params.page) || 1);
  const view = preferredView(params);
  const folder = params.folder ? folderById(params.folder) : null;
  const go = (changes) => navigate('/library', { ...params, page: undefined, ...changes });

  const canUploadHere = folder ? can(folder.rights, 'upload') : state.folders.some((f) => can(f.rights, 'upload'));
  const header = pageHeader(folder ? `Bibliothèque — ${folder.name}` : 'Bibliothèque',
    canUploadHere ? h('a', { class: 'btn btn-primary', href: `#/upload${folder ? `?folder=${folder.id}` : ''}` }, 'Déposer ici') : null);

  if (!state.folders.length) {
    replace(main, header, stateBox({ kind: 'info', title: 'Aucun dossier accessible',
      message: 'Vous n’avez encore de droits sur aucun dossier. Demandez un rôle à un administrateur ou au responsable d’un dossier.' }));
    return;
  }

  // --- Arborescence ---
  const treeNav = h('nav', { class: 'card', 'aria-label': 'Dossiers' }, h('h2', { class: 'visually-hidden' }, 'Dossiers'));
  const node = (n) => h('li', {},
    h('button', { type: 'button', 'aria-current': n.id === params.folder ? 'true' : null, onclick: () => go({ folder: n.id }) }, n.name),
    n.children.length ? h('ul', {}, n.children.map(node)) : null);
  treeNav.append(h('ul', { class: 'tree' },
    h('li', {}, h('button', { type: 'button', 'aria-current': params.folder ? null : 'true', onclick: () => go({ folder: undefined }) },
      'Tous mes dossiers')),
    buildTree(state.folders).map(node)));

  // --- Recherche et filtres ---
  const q = h('input', { type: 'search', name: 'q', value: params.q || '', placeholder: 'Titre, nom de fichier…' });
  const form = h('form', { role: 'search', class: 'card', 'aria-label': 'Rechercher des médias' },
    h('div', { class: 'filters' },
      field({ label: 'Rechercher', input: q }),
      select('type', TYPES, params.type, 'Type'),
      select('status', STATUSES, params.status, 'Statut'),
      select('sort', SORTS, params.sort, 'Tri')),
    h('div', { class: 'actions' },
      h('button', { type: 'submit', class: 'btn btn-primary' }, 'Rechercher'),
      (params.q || params.type || params.status || params.sort)
        ? h('a', { class: 'btn btn-quiet', href: `#/library${params.folder ? `?folder=${params.folder}` : ''}` }, 'Effacer les filtres') : null));
  const values = () => Object.fromEntries(new FormData(form).entries());
  form.addEventListener('submit', (e) => { e.preventDefault(); go(values()); });
  form.querySelectorAll('select').forEach((s) => s.addEventListener('change', () => go(values())));

  // --- Choix de la vue (groupe de boutons radio : accessible au clavier) ---
  const viewSwitch = h('fieldset', { class: 'segmented' }, h('legend', { class: 'visually-hidden' }, 'Affichage'),
    [['list', 'Liste'], ['grid', 'Vignettes']].map(([v, label]) => h('label', {},
      h('input', { type: 'radio', name: 'view', value: v, checked: v === view, onchange: () => {
        try { localStorage.setItem(VIEW_KEY, v); } catch { /* stockage indisponible */ }
        navigate('/library', { ...params, view: v });
      } }), h('span', {}, label))));

  const results = h('section', { 'aria-labelledby': 'h-results' }, loadingState('Recherche en cours…'));
  const breadcrumb = folder ? h('nav', { class: 'breadcrumb', 'aria-label': 'Fil d’Ariane' }, h('ol', {},
    h('li', {}, h('a', { href: '#/library' }, 'Tous mes dossiers')),
    folderPath(state.folders, folder.id).map((f) => h('li', {}, f.id === folder.id
      ? h('span', { 'aria-current': 'page' }, f.name) : h('a', { href: `#/library?folder=${f.id}` }, f.name))))) : null;

  replace(main, header, breadcrumb, h('div', { class: 'library' }, treeNav, h('div', {}, form, results)));
  if (params.folder && !folder) {
    replace(results, stateBox({ kind: 'empty', title: 'Dossier introuvable',
      message: 'Ce dossier n’existe pas ou vous n’y avez pas accès.', actions: [h('a', { class: 'btn', href: '#/library' }, 'Tous mes dossiers')] }));
    return;
  }

  const load = async () => {
    replace(results, loadingState('Recherche en cours…'));
    let data;
    try {
      data = await api.searchAssets({ q: params.q, type: params.type, status: params.status, sort: params.sort,
        folder_id: params.folder, limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE }, signal);
    } catch (err) {
      if (err.name === 'AbortError' || signal.aborted) return;
      replace(results, errorState(err, { onRetry: load, what: 'les résultats' }));
      return;
    }
    state.search = { backend: data.backend, degraded: data.degraded, at: new Date() };
    renderResults(data);
  };

  function renderResults(data) {
    const info = pageInfo(data.total, PAGE_SIZE, (page - 1) * PAGE_SIZE);
    const filtered = Boolean(params.q || params.type || params.status);
    const count = data.total >= 10000 ? 'Plus de 10 000 médias' : `${data.total} média${data.total > 1 ? 's' : ''}`;
    const children = [h('div', { class: 'results-bar' },
      h('h2', { id: 'h-results', class: 'visually-hidden' }, 'Résultats'),
      h('p', { role: 'status' }, count, data.total > PAGE_SIZE ? ` — page ${info.page} sur ${info.pages}` : ''),
      viewSwitch)];
    if (data.degraded) {
      children.push(h('p', { class: 'notice notice-warn', role: 'status' },
        'Recherche simplifiée : le moteur de recherche est momentanément indisponible. Les résultats viennent de la base (recherche par portion de texte, sans tri par pertinence).'));
    }
    if (!data.items.length) {
      children.push(filtered
        ? stateBox({ kind: 'empty', title: 'Aucun média ne correspond à ces critères',
          actions: [h('a', { class: 'btn', href: `#/library${params.folder ? `?folder=${params.folder}` : ''}` }, 'Effacer les filtres')] })
        : stateBox({ kind: 'empty', title: folder ? 'Ce dossier ne contient aucun média' : 'Aucun média',
          message: folder ? 'Les sous-dossiers ne sont pas inclus : choisissez-les dans l’arborescence.' : null,
          actions: canUploadHere ? [h('a', { class: 'btn', href: `#/upload${folder ? `?folder=${folder.id}` : ''}` }, 'Déposer un média')] : [] }));
      replace(results, ...children);
      announce('Aucun résultat.');
      return;
    }
    children.push(view === 'grid' ? gridView(data.items) : listView(data.items));
    if (view === 'grid') children.push(missingApi('Vignettes', 'l’API ne fournit pas encore l’accès aux images des vignettes ; un symbole indique le type de média.'));
    if (info.pages > 1) {
      children.push(h('nav', { class: 'pager', 'aria-label': 'Pagination' },
        h('button', { type: 'button', class: 'btn', disabled: !info.hasPrev, onclick: () => navigate('/library', { ...params, page: page - 1 }) }, '← Précédente'),
        h('span', {}, `Page ${info.page} sur ${info.pages}`),
        h('button', { type: 'button', class: 'btn', disabled: !info.hasNext, onclick: () => navigate('/library', { ...params, page: page + 1 }) }, 'Suivante →')));
    }
    replace(results, ...children);
    announce(`${count} trouvé${data.total > 1 ? 's' : ''}.`);
  }

  await load();
}

function listView(items) {
  return h('div', { class: 'table-wrap' }, h('table', {},
    h('caption', { class: 'visually-hidden' }, 'Médias'),
    h('thead', {}, h('tr', {}, ['Titre', 'Type', 'Statut'].map((c) => h('th', { scope: 'col' }, c)),
      h('th', { scope: 'col', class: 'num' }, 'Taille'), h('th', { scope: 'col', class: 'num' }, 'Durée'), h('th', { scope: 'col' }, 'Déposé le'))),
    h('tbody', {}, items.map((a) => h('tr', {},
      h('td', {}, h('a', { href: `#/assets/${a.id}` }, a.title), h('div', { class: 'muted mono' }, a.filename)),
      h('td', {}, mediaTypeLabel(a.mime_type)), h('td', {}, statusBadge(a.status)),
      h('td', { class: 'num' }, formatBytes(a.size_bytes)), h('td', { class: 'num' }, formatDuration(a.duration_seconds)),
      h('td', {}, formatDate(a.created_at)))))));
}

const TYPE_SYMBOL = { Vidéo: '🎞', Audio: '♪', Image: '🖼', Document: '📄' };

function gridView(items) {
  return h('ul', { class: 'grid' }, items.map((a) => {
    const type = mediaTypeLabel(a.mime_type);
    return h('li', {}, h('a', { class: 'card tile', href: `#/assets/${a.id}` },
      h('div', { class: 'thumb', 'aria-hidden': 'true' }, h('span', {}, TYPE_SYMBOL[type] || '◻')),
      h('span', { class: 'tile-title' }, a.title),
      h('span', { class: 'muted' }, `${type} · ${formatBytes(a.size_bytes)}`),
      h('span', {}, statusBadge(a.status))));
  }));
}

export { listView, gridView };
