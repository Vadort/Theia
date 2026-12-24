// Accueil de l'opérateur : indicateurs (jobs et médias), ce qui demande une action (jobs en échec, relance directe),
// derniers médias en vignettes, dossiers accessibles et état des services. Chaque section a un seul lien discret
// « Tout voir » dans son en-tête (pas de liens bleus en pied de section). Données réelles uniquement, limitées aux
// droits de la personne (l'API filtre).
import { mediaUrl } from '../api.js';
import { announce, busy, errorState, h, loadingState, pageHeader, replace, stateBox, statusBadge } from '../dom.js';
import { ACCESS_LABELS, KIND_LABELS, SERVICE_LABELS, accessLabel, formatClock, formatRelative, mediaTypeLabel, statusLabel } from '../format.js';
import { icon } from '../icons.js';
import { canUpload, folderPath } from '../perm.js';
import { assetMarks } from '../marks.js';
import { projectLogo } from '../projectlogo.js';
import { mediaToken } from '../store.js';

const STATUSES = ['pending', 'processing', 'indexed', 'failed'];
const JOB_STATES = [['failed', 'En échec'], ['processing', 'En cours'], ['pending', 'En attente'], ['ready', 'Terminés']];
const MAX_FOLDERS = 8;

/** Lien discret d'en-tête de section ; `context` complète le nom accessible (« Tout voir » seul serait ambigu). */
const sectionLink = (href, label, context) => h('a', { class: 'section-link', href },
  label, context ? h('span', { class: 'visually-hidden' }, ` ${context}`) : null, icon('chevron', { size: 14 }));

/** Section de l'accueil : en-tête (titre + lien) et corps remplacé au chargement. */
function homeSection(id, title, link) {
  const body = h('div', { class: 'home-body' }, loadingState());
  const el = h('section', { class: 'home-section', 'aria-labelledby': id },
    h('div', { class: 'home-head' }, h('h2', { id }, title), link), body);
  return { el, body };
}

export async function render({ api, state, main, signal }) {
  const uploadAllowed = canUpload(state.folders);
  const header = pageHeader('Accueil', h('p', { class: 'page-sub' }, 'Vue d’ensemble de vos médias et des traitements en cours. Pour rechercher : champ en haut de la page, ou touche « / ».'));
  if (!state.folders.length) {
    replace(main, h('div', { class: 'home' }, header, stateBox({ kind: 'info', title: 'Aucun dossier accessible',
      message: 'Vous n’avez encore accès à aucun dossier. Demandez un accès (Lecture seule ou Modification) à un administrateur ou au responsable d’un dossier.' })));
    return;
  }

  const jobs = homeSection('h-jobs', 'Jobs', sectionLink('#/jobs', 'Tout voir', 'les jobs'));
  const counts = homeSection('h-counts', 'Médias', sectionLink('#/library', 'Tout voir', 'les médias'));
  const todo = homeSection('h-todo', 'À traiter', sectionLink('#/jobs?status=failed', 'Jobs en échec'));
  const recent = homeSection('h-recent', 'Derniers médias', sectionLink('#/library?sort=newest', 'Tout voir', 'les médias récents'));
  const folders = foldersSection(state);
  const services = homeSection('h-services', 'Services', sectionLink('#/activity', 'Activité'));
  replace(main, h('div', { class: 'home' }, header,
    h('div', { class: 'home-kpis' }, jobs.el, counts.el),
    h('div', { class: 'home-grid' }, h('div', {}, todo.el, recent.el), h('div', {}, folders, services.el))));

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
    replace(services.body, ready.status === 'fulfilled' ? serviceList(ready.value, degraded)
      : errorState(ready.reason, { onRetry: load, what: 'l’état des services' }));
  };

  const kpi = (cls, href, label, value, hidden) => h('a', { class: `card kpi kpi-${cls}${value ? '' : ' kpi-zero'}`, href },
    h('span', { class: 'kpi-label' }, h('span', { class: 'kpi-dot', 'aria-hidden': 'true' }), label),
    h('span', { class: 'kpi-value' }, String(value)),
    h('span', { class: 'visually-hidden' }, hidden));

  function renderJobs(result) {
    if (result.status === 'rejected') { replace(jobs.body, errorState(result.reason, { onRetry: load, what: 'les jobs' })); return; }
    const c = result.value.counts;
    replace(jobs.body, h('div', { class: 'cards' }, JOB_STATES.map(([s, label]) =>
      kpi(s, `#/jobs?status=${s}`, label, c[s] || 0, `jobs ${label.toLowerCase()} — voir la liste`))));
  }

  function renderCounts(result) {
    if (result.status === 'rejected') { replace(counts.body, errorState(result.reason, { onRetry: load, what: 'les compteurs' })); return; }
    replace(counts.body, h('div', { class: 'cards' }, STATUSES.map((status, i) =>
      kpi(status, `#/library?status=${status}`, statusLabel(status), result.value[i].total,
        `médias ${statusLabel(status).toLowerCase()} — voir la liste`))),
    h('p', { class: 'home-note' }, 'Comptes limités aux dossiers auxquels vous avez accès.'));
  }

  function renderTodo(result) {
    if (result.status === 'rejected') { replace(todo.body, errorState(result.reason, { onRetry: load, what: 'les jobs en échec' })); return; }
    const items = result.value.items;
    if (!items.length) {
      replace(todo.body, h('div', { class: 'home-ok' }, icon('check', { size: 18 }),
        h('div', {}, h('strong', {}, 'Aucun job en échec'),
          h('span', {}, 'Les vignettes, proxys et formats pivot de vos médias sont à jour ou en cours.'))));
      return;
    }
    const total = result.value.counts.failed || items.length;
    replace(todo.body, h('ul', { class: 'todo-list' }, items.map((job) => {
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
        h('span', { class: 'todo-mark', 'aria-hidden': 'true' }),
        h('div', { class: 'todo-main' },
          h('a', { class: 'todo-title', href: `#/assets/${job.asset.id}` }, job.asset.title),
          h('span', { class: 'todo-kind' }, ` · ${KIND_LABELS[job.kind]}`),
          h('div', { class: 'todo-err truncate', title: job.error || '' }, job.error || 'Échec sans détail', ' · ',
            h('time', { datetime: job.updated_at }, formatRelative(job.updated_at)))),
        retry);
    })), total > items.length ? h('p', { class: 'home-note' }, `${total - items.length} autre(s) job(s) en échec.`) : null);
  }

  function renderRecent(result, token) {
    if (result.status === 'rejected') { replace(recent.body, errorState(result.reason, { onRetry: load, what: 'les derniers médias' })); return; }
    const items = result.value.items;
    if (!items.length) {
      replace(recent.body, stateBox({ kind: 'empty', title: 'Aucun média pour l’instant',
        message: uploadAllowed ? 'Utilisez « Déposer » en haut de la page pour importer un premier média.' : null }));
      return;
    }
    replace(recent.body, h('ul', { class: 'grid' }, items.map((a) => {
      const thumb = h('div', { class: 'thumb', 'aria-hidden': 'true' }, projectLogo(a.filename, 72) || icon('media', { size: 28 }));
      if (token && a.thumbnail_ready) {
        const img = h('img', { src: mediaUrl(a.id, 'thumbnail', token), alt: '', loading: 'lazy' });
        img.addEventListener('error', () => replace(thumb, icon('media', { size: 28 })));
        thumb.classList.add('has-img');
        replace(thumb, img);
      }
      if (a.duration_seconds) thumb.append(h('span', { class: 'duration' }, formatClock(a.duration_seconds)));
      const marks = assetMarks(a);
      if (marks) thumb.append(marks);
      return h('li', {}, h('a', { class: 'card tile', href: `#/assets/${a.id}` }, thumb,
        h('span', { class: 'tile-title' }, a.title),
        h('span', { class: 'tile-meta' }, h('span', {}, `${mediaTypeLabel(a.mime_type)} · ${formatRelative(a.created_at)}`), statusBadge(a.status))));
    })));
  }

  await load();
}

/** Dossiers accessibles : nom, dossier parent, niveau d'accès ; ouvre les médias du dossier. Le lien d'en-tête mène
 *  à l'explorateur (la gestion des accès reste dans l'explorateur, pas sur l'accueil). */
function foldersSection(state) {
  const list = [...state.folders]
    .map((f) => ({ f, path: folderPath(state.folders, f.id).map((x) => x.name) }))
    .sort((a, b) => a.path.join('/').localeCompare(b.path.join('/'), 'fr'));
  const shown = list.slice(0, MAX_FOLDERS);
  const label = list.length > MAX_FOLDERS ? `Tout voir (${list.length})` : 'Explorateur';
  return h('section', { class: 'home-section', 'aria-labelledby': 'h-folders' },
    h('div', { class: 'home-head' }, h('h2', { id: 'h-folders' }, 'Dossiers'), sectionLink('#/folders', label, 'les dossiers')),
    h('ul', { class: 'folder-list home-folders' }, shown.map(({ f, path }) => h('li', {},
      h('a', { class: 'card folder-card', href: `#/library?folder=${f.id}` },
        h('span', { class: 'folder-ico', 'aria-hidden': 'true' }, icon('folder', { size: 16 })),
        h('span', { class: 'folder-text' },
          h('span', { class: 'folder-name' }, path[path.length - 1] || f.name),
          path.length > 1 ? h('span', { class: 'folder-parent' }, path.slice(0, -1).join(' › ')) : null),
        accessBadge(f))))));
}

/** Badge d'accès court (l'accueil liste beaucoup de dossiers) ; le libellé complet en info-bulle. Droit
 *  administrer : « Accès complet » plutôt que « Gestion du dossier (tous les droits) » répété sur chaque ligne. */
function accessBadge(f) {
  const full = (f.rights || []).includes('admin');
  return h('span', { class: `badge badge-access badge-${full ? 'full' : f.access}`, title: accessLabel(f) },
    full ? 'Accès complet' : (ACCESS_LABELS[f.access] || '—'));
}

/** État des services essentiels : résumé, puis une ligne par service (pastille, nom, état). */
function serviceList(ready, searchDegraded) {
  const rows = Object.entries(ready.checks || {}).map(([name, value]) => [SERVICE_LABELS[name] || name, value === 'ok', false]);
  if (searchDegraded !== undefined) rows.push(['Moteur de recherche', !searchDegraded, true]);
  const allOk = ready.status === 'ready';
  return h('div', { class: 'card svc-card' },
    h('p', { class: `svc-summary ${allOk ? 'svc-up' : 'svc-down'}` }, icon(allOk ? 'check' : 'alert', { size: 16 }),
      allOk ? 'Tous les services essentiels répondent.' : 'Au moins un service essentiel ne répond pas.'),
    h('ul', { class: 'svc-list' }, rows.map(([label, ok, search]) => h('li', { class: ok ? 'svc-up' : 'svc-down' },
      h('span', { class: 'svc-name' }, h('span', { class: 'svc-dot', 'aria-hidden': 'true' }), label),
      h('span', { class: 'svc-state' }, ok ? 'Disponible' : (search ? 'Mode dégradé' : 'Indisponible'))))));
}
