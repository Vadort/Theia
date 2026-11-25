// Accueil : point d'entrée vers les quatre espaces du MAM — recherche, médias, jobs et dossiers —
// puis l'état des services. Données réelles uniquement, limitées aux droits de la personne.
import { errorState, h, loadingState, pageHeader, replace, stateBox, statusBadge } from '../dom.js';
import { accessLabel, formatDate, mediaTypeLabel, statusLabel } from '../format.js';
import { canUpload, folderPath, managedFolders } from '../perm.js';
import { serviceRows } from './activity.js';

const STATUSES = ['pending', 'processing', 'indexed', 'failed'];
const JOB_STATES = [['processing', 'En cours'], ['pending', 'En attente'], ['failed', 'En échec'], ['ready', 'Terminés']];
const MAX_FOLDERS = 12;

export async function render({ api, state, main, signal, navigate }) {
  const uploadAllowed = canUpload(state.folders);
  const header = pageHeader('Accueil');  // « Déposer » est dans l'en-tête, sur toutes les pages
  if (!state.folders.length) {
    replace(main, header, stateBox({ kind: 'info', title: 'Aucun dossier accessible',
      message: 'Vous n’avez encore accès à aucun dossier. Demandez un accès (Lecture seule ou Modification) à un administrateur ou au responsable d’un dossier.' }));
    return;
  }

  // 1. Recherche
  const query = h('input', { type: 'search', name: 'q', id: 'hub-search', 'aria-label': 'Rechercher un média', placeholder: 'Début du nom ou premiers mots…' });
  const searchForm = h('form', { role: 'search', class: 'hub-search', 'aria-label': 'Rechercher des médias' }, query,
    h('button', { type: 'submit', class: 'btn btn-primary' }, 'Rechercher'));
  searchForm.addEventListener('submit', (e) => {
    e.preventDefault();
    navigate('/library', query.value.trim() ? { q: query.value.trim() } : {});
  });
  const searchSection = h('section', { 'aria-labelledby': 'h-search' }, h('h2', { id: 'h-search' }, 'Rechercher'), searchForm,
    h('p', { class: 'help' }, 'Majuscules et accents indifférents. Aussi depuis n’importe quelle page : champ de recherche en haut, ou touche « / ».'));

  // 2. Médias, 3. Jobs, 4. Dossiers, 5. Services
  const counts = h('section', { 'aria-labelledby': 'h-counts' }, h('h2', { id: 'h-counts' }, 'Médias'), loadingState());
  const jobs = h('section', { 'aria-labelledby': 'h-jobs' }, h('h2', { id: 'h-jobs' }, 'Jobs'), loadingState());
  const folders = foldersSection(state);
  const recent = h('section', { 'aria-labelledby': 'h-recent' }, h('h2', { id: 'h-recent' }, 'Derniers médias'), loadingState());
  const services = h('section', { 'aria-labelledby': 'h-services' }, h('h2', { id: 'h-services' }, 'Services'), loadingState());
  replace(main, header, searchSection, counts, jobs, folders, recent, services);

  const load = async () => {
    const [byStatus, latest, jobList, ready] = await Promise.allSettled([
      Promise.all(STATUSES.map((status) => api.searchAssets({ status, limit: 1 }, signal))),
      api.searchAssets({ limit: 6, sort: 'newest' }, signal),
      api.jobs({ limit: 1 }, signal),
      api.ready(),
    ]);
    if (signal.aborted) return;
    renderCounts(byStatus);
    renderJobs(jobList);
    renderRecent(latest);
    const degraded = [byStatus, latest].some((r) => r.status === 'fulfilled' && [].concat(r.value).some((v) => v.degraded));
    replace(services, h('h2', { id: 'h-services' }, 'Services'),
      ready.status === 'fulfilled' ? serviceRows(ready.value, degraded) : errorState(ready.reason, { onRetry: load, what: 'l’état des services' }),
      h('p', {}, h('a', { href: '#/activity' }, 'Voir l’activité')));
  };

  function renderCounts(result) {
    const title = h('h2', { id: 'h-counts' }, 'Médias');
    if (result.status === 'rejected') { replace(counts, title, errorState(result.reason, { onRetry: load, what: 'les compteurs' })); return; }
    replace(counts, title, h('div', { class: 'cards' }, STATUSES.map((status, i) =>
      h('a', { class: 'card stat-link', href: `#/library?status=${status}` },
        h('span', {}, statusBadge(status)),
        h('p', { class: 'stat' }, String(result.value[i].total)),
        h('span', { class: 'visually-hidden' }, `médias ${statusLabel(status).toLowerCase()} — voir la liste`)))),
    h('p', {}, h('a', { href: '#/library' }, 'Tous les médias'), ' · comptes limités aux dossiers auxquels vous avez accès.'));
  }

  function renderJobs(result) {
    const title = h('h2', { id: 'h-jobs' }, 'Jobs');
    if (result.status === 'rejected') { replace(jobs, title, errorState(result.reason, { onRetry: load, what: 'les jobs' })); return; }
    const c = result.value.counts;
    replace(jobs, title, h('div', { class: 'cards' }, JOB_STATES.map(([s, label]) =>
      h('a', { class: 'card stat-link', href: `#/jobs?status=${s}` },
        h('span', {}, statusBadge(s), h('span', { class: 'visually-hidden' }, ` ${label}`)),
        h('p', { class: 'stat' }, String(c[s] || 0)),
        h('span', { class: 'visually-hidden' }, `jobs ${label.toLowerCase()} — voir la liste`)))),
    h('p', {}, h('a', { href: '#/jobs' }, 'Voir les jobs'),
      c.failed ? h('span', { class: 'help' }, ` · ${c.failed} job${c.failed > 1 ? 's' : ''} en échec à relancer`) : ''));
  }

  function renderRecent(result) {
    const title = h('h2', { id: 'h-recent' }, 'Derniers médias');
    if (result.status === 'rejected') { replace(recent, title, errorState(result.reason, { onRetry: load, what: 'les derniers médias' })); return; }
    const items = result.value.items;
    if (!items.length) {
      replace(recent, title, stateBox({ kind: 'empty', title: 'Aucun média pour l’instant',
        actions: uploadAllowed ? [h('a', { class: 'btn', href: '#/upload' }, 'Déposer un premier média')] : [] }));
      return;
    }
    replace(recent, title, h('div', { class: 'table-wrap' }, h('table', {},
      h('caption', {}, 'Les 6 médias les plus récents'),
      h('thead', {}, h('tr', {}, ['Titre', 'Type', 'Statut', 'Déposé le'].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', {}, items.map((a) => h('tr', {},
        h('td', {}, h('a', { href: `#/assets/${a.id}` }, a.title)), h('td', {}, mediaTypeLabel(a.mime_type)),
        h('td', {}, statusBadge(a.status)), h('td', {}, formatDate(a.created_at))))))));
  }

  await load();
}

/** Dossiers accessibles, avec le niveau d'accès : ouvre les médias du dossier. */
function foldersSection(state) {
  const list = [...state.folders]
    .map((f) => ({ f, path: folderPath(state.folders, f.id).map((x) => x.name).join(' › ') }))
    .sort((a, b) => a.path.localeCompare(b.path, 'fr'));
  const shown = list.slice(0, MAX_FOLDERS);
  const canManage = state.me.is_admin || managedFolders(state.folders).length > 0;
  return h('section', { 'aria-labelledby': 'h-folders' }, h('h2', { id: 'h-folders' }, 'Dossiers'),
    h('ul', { class: 'folder-list' }, shown.map(({ f, path }) => h('li', {},
      h('a', { class: 'card', href: `#/library?folder=${f.id}` }, h('span', {}, path),
        h('span', { class: `badge badge-access badge-${f.access}` }, accessLabel(f)))))),
    h('p', {}, list.length > MAX_FOLDERS ? `${list.length - MAX_FOLDERS} autre(s) dossier(s) dans « Médias ». ` : '',
      canManage ? h('a', { href: '#/admin/folders' }, 'Gérer les dossiers et les accès') : null));
}
