// Accueil de l'opérateur : recherche, indicateurs (jobs et médias), ce qui demande une action (jobs en
// échec, relance directe), derniers médias en vignettes, dossiers accessibles et état des services.
// Données réelles uniquement, limitées aux droits de la personne (l'API filtre).
import { mediaUrl } from '../api.js';
import { announce, busy, errorState, h, loadingState, pageHeader, replace, stateBox, statusBadge } from '../dom.js';
import { KIND_LABELS, accessLabel, formatClock, formatRelative, mediaTypeLabel, statusLabel } from '../format.js';
import { icon } from '../icons.js';
import { canUpload, folderPath, managedFolders } from '../perm.js';
import { mediaToken } from '../store.js';
import { serviceRows } from './activity.js';

const STATUSES = ['pending', 'processing', 'indexed', 'failed'];
const JOB_STATES = [['failed', 'En échec'], ['processing', 'En cours'], ['pending', 'En attente'], ['ready', 'Terminés']];
const MAX_FOLDERS = 12;

const section = (id, title, ...content) => h('section', { 'aria-labelledby': id }, h('h2', { id }, title), ...content);

export async function render({ api, state, main, signal, navigate }) {
  const uploadAllowed = canUpload(state.folders);
  const header = pageHeader('Accueil', h('p', { class: 'page-sub' }, 'Vue d’ensemble de vos médias et des traitements en cours.'));
  if (!state.folders.length) {
    replace(main, header, stateBox({ kind: 'info', title: 'Aucun dossier accessible',
      message: 'Vous n’avez encore accès à aucun dossier. Demandez un accès (Lecture seule ou Modification) à un administrateur ou au responsable d’un dossier.' }));
    return;
  }

  const query = h('input', { type: 'search', name: 'q', id: 'hub-search', 'aria-label': 'Rechercher un média', placeholder: 'Début du nom ou premiers mots…' });
  const searchForm = h('form', { role: 'search', class: 'hub-search', 'aria-label': 'Rechercher des médias' }, query,
    h('button', { type: 'submit', class: 'btn btn-primary' }, icon('search'), 'Rechercher'));
  searchForm.addEventListener('submit', (e) => {
    e.preventDefault();
    navigate('/library', query.value.trim() ? { q: query.value.trim() } : {});
  });
  const searchSection = section('h-search', 'Rechercher', searchForm,
    h('p', { class: 'help' }, 'Majuscules et accents indifférents. Depuis n’importe quelle page : champ en haut, ou touche « / ».'));

  const jobs = section('h-jobs', 'Jobs', loadingState());
  const counts = section('h-counts', 'Médias', loadingState());
  const todo = section('h-todo', 'À traiter', loadingState());
  const recent = section('h-recent', 'Derniers médias', loadingState());
  const folders = foldersSection(state);
  const services = section('h-services', 'Services', loadingState());
  replace(main, header, searchSection, jobs, counts,
    h('div', { class: 'home-grid' }, h('div', {}, todo, recent), h('div', {}, folders, services)));

  const load = async () => {
    const [byStatus, latest, jobList, failedJobs, ready] = await Promise.allSettled([
      Promise.all(STATUSES.map((status) => api.searchAssets({ status, limit: 1 }, signal))),
      api.searchAssets({ limit: 8, sort: 'newest' }, signal),
      api.jobs({ limit: 1 }, signal),
      api.jobs({ status: 'failed', limit: 5 }, signal),
      api.ready(),
    ]);
    if (signal.aborted) return;
    let token = null;
    if (latest.status === 'fulfilled' && latest.value.items.some((a) => a.thumbnail_ready)) {
      try { token = await mediaToken(api); } catch { token = null; }
    }
    if (signal.aborted) return;
    renderJobs(jobList);
    renderCounts(byStatus);
    renderTodo(failedJobs);
    renderRecent(latest, token);
    const degraded = [byStatus, latest].some((r) => r.status === 'fulfilled' && [].concat(r.value).some((v) => v.degraded));
    replace(services, h('h2', { id: 'h-services' }, 'Services'),
      ready.status === 'fulfilled' ? serviceRows(ready.value, degraded) : errorState(ready.reason, { onRetry: load, what: 'l’état des services' }),
      h('p', {}, h('a', { href: '#/activity' }, 'Voir l’activité')));
  };

  function renderJobs(result) {
    const title = h('h2', { id: 'h-jobs' }, 'Jobs');
    if (result.status === 'rejected') { replace(jobs, title, errorState(result.reason, { onRetry: load, what: 'les jobs' })); return; }
    const c = result.value.counts;
    replace(jobs, title, h('div', { class: 'cards' }, JOB_STATES.map(([s, label]) =>
      h('a', { class: `card kpi kpi-${s}`, href: `#/jobs?status=${s}` },
        h('span', { class: 'kpi-label' }, h('span', { class: `badge badge-${s}` }, label)),
        h('span', { class: 'kpi-value' }, String(c[s] || 0)),
        h('span', { class: 'visually-hidden' }, `jobs ${label.toLowerCase()} — voir la liste`)))));
  }

  function renderCounts(result) {
    const title = h('h2', { id: 'h-counts' }, 'Médias');
    if (result.status === 'rejected') { replace(counts, title, errorState(result.reason, { onRetry: load, what: 'les compteurs' })); return; }
    replace(counts, title, h('div', { class: 'cards' }, STATUSES.map((status, i) =>
      h('a', { class: `card kpi kpi-${status}`, href: `#/library?status=${status}` },
        h('span', { class: 'kpi-label' }, statusBadge(status)),
        h('span', { class: 'kpi-value' }, String(result.value[i].total)),
        h('span', { class: 'visually-hidden' }, `médias ${statusLabel(status).toLowerCase()} — voir la liste`)))),
    h('p', { class: 'help' }, h('a', { href: '#/library' }, 'Tous les médias'), ' · comptes limités aux dossiers auxquels vous avez accès.'));
  }

  function renderTodo(result) {
    const title = h('h2', { id: 'h-todo' }, 'À traiter');
    if (result.status === 'rejected') { replace(todo, title, errorState(result.reason, { onRetry: load, what: 'les jobs en échec' })); return; }
    const items = result.value.items;
    if (!items.length) {
      replace(todo, title, stateBox({ kind: 'info', title: 'Aucun job en échec', message: 'Les vignettes, proxys et formats pivot de vos médias sont à jour ou en cours.' }));
      return;
    }
    const total = result.value.counts.failed || items.length;
    replace(todo, title, h('ul', { class: 'todo-list' }, items.map((job) => {
      const retry = job.can_retry ? h('button', { type: 'button', class: 'btn btn-small requires-online', onclick: async (e) => {
        const btn = e.currentTarget;
        busy(btn, true, 'Relance…');
        try {
          await api.retryJob(job.id);
          announce(`Relance demandée : ${KIND_LABELS[job.kind].toLowerCase()} de « ${job.asset.title} ».`);
          renderTodo({ status: 'fulfilled', value: await api.jobs({ status: 'failed', limit: 5 }, signal) });
        } catch (err) { busy(btn, false); btn.title = err.message; announce(`Relance impossible : ${err.message}`, true); }
      } }, icon('retry', { size: 15 }), 'Relancer') : null;
      return h('li', {},
        h('div', { class: 'todo-main' },
          h('a', { href: `#/assets/${job.asset.id}` }, job.asset.title), ` · ${KIND_LABELS[job.kind]}`,
          h('div', { class: 'todo-err truncate', title: job.error || '' }, job.error || 'Échec sans détail', ' · ',
            h('time', { datetime: job.updated_at }, formatRelative(job.updated_at)))),
        retry);
    })), h('p', { class: 'help' }, h('a', { href: '#/jobs?status=failed' }, total > items.length ? `Voir les ${total} jobs en échec` : 'Voir les jobs en échec')));
  }

  function renderRecent(result, token) {
    const title = h('h2', { id: 'h-recent' }, 'Derniers médias');
    if (result.status === 'rejected') { replace(recent, title, errorState(result.reason, { onRetry: load, what: 'les derniers médias' })); return; }
    const items = result.value.items;
    if (!items.length) {
      replace(recent, title, stateBox({ kind: 'empty', title: 'Aucun média pour l’instant',
        actions: uploadAllowed ? [h('a', { class: 'btn', href: '#/upload' }, 'Déposer un premier média')] : [] }));
      return;
    }
    replace(recent, title, h('ul', { class: 'grid' }, items.map((a) => {
      const thumb = h('div', { class: 'thumb', 'aria-hidden': 'true' }, icon('media', { size: 28 }));
      if (token && a.thumbnail_ready) {
        const img = h('img', { src: mediaUrl(a.id, 'thumbnail', token), alt: '', loading: 'lazy' });
        img.addEventListener('error', () => replace(thumb, icon('media', { size: 28 })));
        thumb.classList.add('has-img');
        replace(thumb, img);
      }
      if (a.duration_seconds) thumb.append(h('span', { class: 'duration' }, formatClock(a.duration_seconds)));
      return h('li', {}, h('a', { class: 'card tile', href: `#/assets/${a.id}` }, thumb,
        h('span', { class: 'tile-title' }, a.title),
        h('span', { class: 'tile-meta' }, h('span', {}, `${mediaTypeLabel(a.mime_type)} · ${formatRelative(a.created_at)}`), statusBadge(a.status))));
    })), h('p', { class: 'help' }, h('a', { href: '#/library?sort=newest' }, 'Tous les médias récents')));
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
  return section('h-folders', 'Dossiers',
    h('ul', { class: 'folder-list' }, shown.map(({ f, path }) => h('li', {},
      h('a', { class: 'card', href: `#/library?folder=${f.id}` }, h('span', {}, icon('folder', { size: 16 }), ' ', path),
        h('span', { class: `badge badge-access badge-${f.access}` }, accessLabel(f)))))),
    h('p', { class: 'help' }, list.length > MAX_FOLDERS ? `${list.length - MAX_FOLDERS} autre(s) dossier(s) dans « Médias ». ` : '',
      h('a', { href: '#/folders' }, 'Explorateur de dossiers'),
      canManage ? [' · ', h('a', { href: '#/admin/folders' }, 'Gérer les accès')] : null));
}
