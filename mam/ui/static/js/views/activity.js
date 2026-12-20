// Activité et observabilité : services, workers et files de tâches, traitements, journal d'audit (admin).
// Seules des informations non sensibles sont affichées (aucun hôte, aucune configuration).
import { errorState, field, h, loadingState, pageHeader, replace, stateBox } from '../dom.js';
import { AUDIT_LABELS, formatDate, mediaTypeLabel } from '../format.js';
import { accelList } from '../pad-qc.js';
import { hasCap } from '../perm.js';

export const SERVICE_LABELS = { postgres: 'Base de données', redis: 'File de tâches', storage: 'Stockage des médias' };
const REFRESH_MS = 15000;

export const WORKER_LABELS = {
  indexer: { name: 'Indexation', role: 'analyse ffprobe, scans des stockages' },
  transcoder: { name: 'Transcodage', role: 'vignettes, proxys H.264, formats pivot' },
  'search-sync': { name: 'Synchronisation de la recherche', role: 'mise à jour de l’index Elasticsearch' },
};
export const AUX_LABELS = { ingest: 'Ingest (SRT, MXL)', 'storage-mounter': 'Montage des stockages SMB/NFS', workflow: 'Moteur de workflows' };
const WORKER_STATES = {
  ok: { label: 'Actif', badge: 'ok' },
  late: { label: 'Sans nouvelles', badge: 'warn' },
  down: { label: 'Arrêté', badge: 'error' },
};

export function serviceRows(ready, searchDegraded) {
  const rows = Object.entries(ready.checks || {}).map(([name, value]) => [SERVICE_LABELS[name] || name, value === 'ok']);
  if (searchDegraded !== undefined) rows.push(['Moteur de recherche', !searchDegraded]);
  return h('div', { class: 'table-wrap' }, h('table', {},
    h('caption', {}, ready.status === 'ready' ? 'Tous les services essentiels répondent.' : 'Au moins un service essentiel ne répond pas.'),
    h('thead', {}, h('tr', {}, h('th', { scope: 'col' }, 'Service'), h('th', { scope: 'col' }, 'État'))),
    h('tbody', {}, rows.map(([label, ok]) => h('tr', {}, h('td', {}, label),
      h('td', {}, h('span', { class: `badge badge-${ok ? 'ok' : 'error'}` }, ok ? 'Disponible' : (label === 'Moteur de recherche' ? 'Mode dégradé' : 'Indisponible'))))))));
}

/** « il y a 8 s », « il y a 3 min », « jamais » (secondes écoulées, ou null). */
export function formatAgo(seconds) {
  if (seconds === null || seconds === undefined) return 'jamais';
  if (seconds < 60) return `il y a ${Math.round(seconds)} s`;
  if (seconds < 3600) return `il y a ${Math.round(seconds / 60)} min`;
  return `il y a ${Math.round(seconds / 3600)} h`;
}

/** Libellé et couleur de l'état d'un worker. */
export const workerState = (w) => WORKER_STATES[w.state] || WORKER_STATES.down;

/** Totaux des files d'un worker (transcoder : derive + derive-live). `failed` : abandons des dernières 24 h
 * seulement (failed_recent) ; l'historique plus ancien n'est plus signalé ici. */
export function queueTotals(queues) {
  return queues.reduce((t, q) => ({ pending: t.pending + q.pending, processing: t.processing + q.processing,
    failed: t.failed + (q.failed_recent ?? q.failed), stale: t.stale + q.stale }), { pending: 0, processing: 0, failed: 0, stale: 0 });
}

/** Phrase de synthèse et alertes à afficher sous le tableau (fonction pure, testée). */
export function workerSummary(data) {
  const down = data.workers.filter((w) => w.state === 'down');
  const late = data.workers.filter((w) => w.state === 'late');
  const stale = data.workers.filter((w) => queueTotals(w.queues).stale > 0);
  const alerts = [
    ...down.map((w) => `${WORKER_LABELS[w.service].name} : aucun worker en marche. Les tâches de sa file attendent ; vérifiez le service « ${w.service} ».`),
    ...late.map((w) => `${WORKER_LABELS[w.service].name} : pas de signal depuis ${formatAgo(w.last_seen_seconds).replace('il y a ', '')}. Le service est peut-être bloqué ou en cours de redémarrage.`),
    ...stale.map((w) => `${WORKER_LABELS[w.service].name} : ${queueTotals(w.queues).stale} tâche(s) en cours sans nouvelles ; elles seront reprises automatiquement.`),
  ];
  const ok = !down.length && !late.length;
  return { ok, title: ok ? 'Tous les workers sont actifs.' : 'Au moins un worker ne répond pas.', alerts };
}

function queueCell(queues) {
  const t = queueTotals(queues);
  return h('td', {},
    h('span', { class: 'queue-counts' }, `${t.pending} en attente · ${t.processing} en cours`),
    t.failed ? h('span', { class: 'badge badge-error', title: 'tâches abandonnées après plusieurs tentatives, dans les dernières 24 h' }, `${t.failed} en échec`) : null,
    t.stale ? h('span', { class: 'badge badge-warn', title: 'tâches en cours dont le worker ne donne plus signe de vie' }, `${t.stale} bloquée(s)`) : null);
}

export function workerTable(data) {
  const summary = workerSummary(data);
  return h('div', { class: 'table-wrap' }, h('table', { class: 'workers-table' },
    h('caption', {}, summary.title),
    h('thead', {}, h('tr', {}, ['Worker', 'État', 'Instances', 'Occupation', 'Dernier signal', 'File de tâches']
      .map((c) => h('th', { scope: 'col' }, c)))),
    h('tbody', {}, data.workers.map((w) => {
      const st = workerState(w);
      const label = WORKER_LABELS[w.service];
      return h('tr', { 'data-worker': w.service },
        h('th', { scope: 'row' }, label.name, h('div', { class: 'muted' }, label.role)),
        h('td', {}, h('span', { class: `badge badge-${st.badge}` }, st.label)),
        h('td', { class: 'num' }, String(w.instances)),
        h('td', { class: 'num' }, w.instances ? `${w.busy} / ${w.threads} occupé${w.busy > 1 ? 's' : ''}` : '—'),
        h('td', {}, formatAgo(w.last_seen_seconds)),
        queueCell(w.queues));
    }))));
}

export function auxTable(services) {
  return h('div', { class: 'table-wrap' }, h('table', {},
    h('caption', { class: 'visually-hidden' }, 'Services d’ingest et de stockage'),
    h('thead', {}, h('tr', {}, h('th', { scope: 'col' }, 'Service'), h('th', { scope: 'col' }, 'État'))),
    h('tbody', {}, services.map((s) => h('tr', {}, h('th', { scope: 'row' }, AUX_LABELS[s.service] || s.service),
      h('td', {}, h('span', { class: `badge badge-${s.online ? 'ok' : 'warn'}` }, s.online ? 'En ligne' : 'Hors ligne')))))));
}

function ffmpegMeter(f) {
  return h('div', { class: 'ffmpeg-meter' },
    h('label', { for: 'ffmpeg-slots' }, h('strong', {}, 'Conteneurs FFmpeg : '), `${f.active} / ${f.limit} en cours`,
      h('span', { class: 'muted' }, ` (limite configurée ; ${f.absolute_max} au maximum)`)),
    h('progress', { id: 'ffmpeg-slots', max: String(f.limit), value: String(Math.min(f.active, f.limit)) }),
    f.accel ? h('details', { class: 'accel-details' }, h('summary', {}, 'Accélérations GPU et CPU par conteneur'), accelList(f.accel)) : null);
}

/** Durée courte : « 42 s », « 3 min 10 s », « 2 h 05 » (null : « — »). */
export function shortDuration(seconds) {
  if (seconds === null || seconds === undefined) return '—';
  const s = Math.round(seconds);
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min${s % 60 ? ` ${s % 60} s` : ''}`;
  return `${Math.floor(s / 3600)} h ${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}`;
}

/** Alertes de la section Workflows (fonction pure, testée). */
export function workflowAlerts(stats, online) {
  const out = [];
  if (online === false) out.push('Moteur de workflows arrêté : les jobs n’avancent plus. Vérifiez le service « workflow ».');
  if (stats.oldest_ready_seconds > 120) out.push(`Une étape attend son tour depuis ${shortDuration(stats.oldest_ready_seconds)} : le moteur est saturé ou bloqué.`);
  if (stats.awaiting_approval) out.push(`${stats.awaiting_approval} validation(s) attendent une décision (page Workflows).`);
  return out;
}

export function workflowSection(stats, online) {
  const alerts = workflowAlerts(stats, online);
  const list = (title, items, empty) => h('div', {}, h('h4', {}, title),
    items.length ? h('ol', { class: 'wf-stat-list' }, items.map((b) => h('li', {}, b.label, h('span', { class: 'muted' }, ` — ${b.count}`))))
      : h('p', { class: 'muted' }, empty));
  return [
    h('div', { class: 'cards' },
      card('Jobs en cours', (stats.runs.running || 0) + (stats.runs.pending || 0), '#/workflows'),
      card('En pause', stats.on_hold, '#/workflows'),
      card('À valider', stats.awaiting_approval, '#/workflows'),
      card('En échec', stats.runs.failed || 0, '#/workflows'),
      card('Travaux média', stats.media_jobs.pending + stats.media_jobs.processing, '#/workflows')),
    h('p', {}, `${stats.workflows_enabled} workflow${stats.workflows_enabled > 1 ? 's' : ''} actif${stats.workflows_enabled > 1 ? 's' : ''} sur ${stats.workflows_total}. `,
      `Dernières 24 h : ${stats.last_24h.succeeded} terminé${stats.last_24h.succeeded > 1 ? 's' : ''}, ${stats.last_24h.failed} en échec`,
      stats.avg_duration_seconds !== null ? `, durée moyenne ${shortDuration(stats.avg_duration_seconds)}` : '', '. ',
      `Travaux média : ${stats.media_jobs.pending} en attente, ${stats.media_jobs.processing} en cours.`),
    alerts.length ? h('ul', { class: 'notice-list', role: 'status' }, alerts.map((a) => h('li', { class: 'notice notice-warn' }, a))) : null,
    h('div', { class: 'wf-stat-grid' },
      list('Briques les plus chargées', stats.busy_bricks, 'Aucun job actif.'),
      list('Briques en échec (24 h)', stats.failing_bricks, 'Aucun échec ces dernières 24 h.')),
  ];
}

export async function render({ api, state, main, signal }) {
  const refresh = h('button', { type: 'button', class: 'btn', onclick: () => load() }, 'Actualiser');
  const checked = h('p', { class: 'help', 'aria-live': 'polite' });
  const services = h('section', { 'aria-labelledby': 'h-services' }, h('h2', { id: 'h-services' }, 'Services'), loadingState());
  const workers = h('section', { 'aria-labelledby': 'h-workers' }, h('h2', { id: 'h-workers' }, 'Workers'), loadingState());
  const processing = h('section', { 'aria-labelledby': 'h-processing' }, h('h2', { id: 'h-processing' }, 'Traitements'), loadingState());
  const showWf = hasCap(state.me, 'workflows.view');
  const workflows = showWf ? h('section', { 'aria-labelledby': 'h-workflows' }, h('h2', { id: 'h-workflows' }, 'Workflows'), loadingState()) : null;
  const audit = hasCap(state.me, 'audit.view') ? h('section', { 'aria-labelledby': 'h-audit' }) : null;
  replace(main, pageHeader('Activité', refresh), checked, services, workers, processing, workflows, audit);
  let timer = null;

  async function load() {
    clearTimeout(timer);
    const [ready, counts, failed, system, jobs, wfStats] = await Promise.allSettled([
      api.ready(),
      Promise.all(['pending', 'processing', 'failed'].map((status) => api.searchAssets({ status, limit: 1 }, signal))),
      api.searchAssets({ status: 'failed', limit: 10, sort: 'newest' }, signal),
      api.systemWorkers(signal),
      api.jobs({ limit: 1 }, signal),
      showWf ? api.workflowStats(signal) : Promise.resolve(null),
    ]);
    if (signal.aborted) return;
    checked.textContent = `Vérifié le ${formatDate(new Date().toISOString())} · actualisation automatique toutes les ${REFRESH_MS / 1000} s.`;
    const degraded = counts.status === 'fulfilled' ? counts.value.some((r) => r.degraded) : undefined;
    replace(services, h('h2', { id: 'h-services' }, 'Services'),
      ready.status === 'fulfilled' ? serviceRows(ready.value, degraded) : errorState(ready.reason, { onRetry: load, what: 'l’état des services' }));

    const wTitle = h('h2', { id: 'h-workers' }, 'Workers');
    if (system.status === 'rejected') {
      replace(workers, wTitle, errorState(system.reason, { onRetry: load, what: 'l’état des workers' }));
    } else {
      const summary = workerSummary(system.value);
      replace(workers, wTitle,
        workerTable(system.value),
        summary.alerts.length ? h('ul', { class: 'notice-list', role: 'status' }, summary.alerts.map((a) => h('li', { class: 'notice notice-warn' }, a))) : null,
        ffmpegMeter(system.value.ffmpeg),
        h('h3', {}, 'Ingest et stockages'),
        auxTable(system.value.services),
        h('p', { class: 'help' }, 'Un worker envoie un signal toutes les 15 s. Les tâches en attente démarrent dès qu’un worker est libre ; une tâche abandonnée par un worker arrêté est reprise automatiquement.'));
    }

    if (workflows) {
      const wTitle2 = h('h2', { id: 'h-workflows' }, 'Workflows');
      const online = system.status === 'fulfilled' ? system.value.services.find((s) => s.service === 'workflow')?.online : undefined;
      replace(workflows, wTitle2, ...(wfStats.status === 'fulfilled' ? workflowSection(wfStats.value, online)
        : [errorState(wfStats.reason, { onRetry: load, what: 'l’état des workflows' })]));
    }

    const title = h('h2', { id: 'h-processing' }, 'Traitements');
    if (counts.status === 'rejected') { replace(processing, title, errorState(counts.reason, { onRetry: load })); }
    else {
      const [p, r, f] = counts.value.map((x) => x.total);
      const jobCards = jobs.status === 'fulfilled'
        ? h('div', { class: 'cards' },
          card('Jobs en attente', jobs.value.counts.pending || 0, '#/jobs?status=pending'),
          card('Jobs en cours', jobs.value.counts.processing || 0, '#/jobs?status=processing'),
          card('Jobs en échec', jobs.value.counts.failed || 0, '#/jobs?status=failed'))
        : errorState(jobs.reason, { onRetry: load, what: 'les jobs' });
      replace(processing, title,
        h('h3', {}, 'Médias (indexation)'),
        h('div', { class: 'cards' },
          card('En attente', p, '#/library?status=pending'), card('En cours', r, '#/library?status=processing'),
          card('En échec', f, '#/library?status=failed')),
        h('h3', {}, 'Jobs (vignettes, proxys, formats pivot)'),
        jobCards,
        h('h3', {}, 'Derniers médias en échec'),
        failed.status === 'rejected' ? errorState(failed.reason, { onRetry: load })
          : failed.value.items.length ? h('ul', {}, failed.value.items.map((a) => h('li', {},
            h('a', { href: `#/assets/${a.id}` }, a.title), ` — ${mediaTypeLabel(a.mime_type)}, ${formatDate(a.created_at)}`)))
            : stateBox({ kind: 'empty', title: 'Aucun média en échec' }),
        h('p', { class: 'help' }, 'Ouvrez la fiche d’un média en échec pour voir l’erreur et le relancer ; un job en échec se relance depuis la page Jobs, si vous en avez le droit.'));
    }
    if (!signal.aborted) {
      timer = setTimeout(function tick() {
        if (signal.aborted) return;
        if (document.hidden) { timer = setTimeout(tick, REFRESH_MS); return; }
        load();
      }, REFRESH_MS);
    }
  }
  signal.addEventListener('abort', () => clearTimeout(timer));

  if (audit) renderAudit(api, audit, signal);
  await load();
}

const card = (label, value, href) => h('a', { class: 'card stat-link', href }, h('span', {}, label), h('p', { class: 'stat' }, String(value)));

function renderAudit(api, section, signal) {
  const action = h('select', { name: 'action' }, h('option', { value: '' }, 'Toutes les actions'),
    Object.entries(AUDIT_LABELS).map(([v, l]) => h('option', { value: v }, l)));
  const outcome = h('select', { name: 'outcome' }, h('option', { value: '' }, 'Tous les résultats'),
    h('option', { value: 'success' }, 'Réussi'), h('option', { value: 'denied' }, 'Refusé'));
  const body = h('div', {}, loadingState());
  const more = h('button', { type: 'button', class: 'btn', hidden: true }, 'Événements plus anciens');
  let oldest = null;
  const rows = [];

  async function load(reset) {
    if (reset) { rows.length = 0; oldest = null; replace(body, loadingState()); }
    try {
      const page = await api.audit({ action: action.value, outcome: outcome.value, before_id: oldest, limit: 50 });
      rows.push(...page);
      oldest = page.length ? page[page.length - 1].id : oldest;
      more.hidden = page.length < 50;
      draw();
    } catch (err) {
      if (!signal.aborted) replace(body, errorState(err, { onRetry: () => load(true), what: 'le journal' }));
    }
  }
  function draw() {
    if (!rows.length) { replace(body, stateBox({ kind: 'empty', title: 'Aucun événement pour ces critères' })); return; }
    replace(body, h('div', { class: 'table-wrap' }, h('table', {},
      h('caption', { class: 'visually-hidden' }, 'Journal d’audit'),
      h('thead', {}, h('tr', {}, ['Date', 'Action', 'Résultat', 'Auteur', 'Cible', 'Détails'].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', {}, rows.map((e) => h('tr', {},
        h('td', {}, formatDate(e.created_at)), h('td', {}, AUDIT_LABELS[e.action] || e.action),
        h('td', {}, h('span', { class: `badge badge-${e.outcome === 'denied' ? 'error' : 'ok'}` }, e.outcome === 'denied' ? 'Refusé' : 'Réussi')),
        h('td', { class: 'mono' }, e.actor_user_id ? e.actor_user_id.slice(0, 8) : '—', e.actor_token_id ? ' (token)' : ''),
        h('td', { class: 'mono' }, e.target_type ? `${e.target_type} ${String(e.target_id || '').slice(0, 8)}` : '—'),
        h('td', {}, e.details ? Object.entries(e.details).map(([k, v]) => `${k} : ${Array.isArray(v) ? v.join(', ') : v}`).join(' · ') : '—')))))));
  }
  action.addEventListener('change', () => load(true));
  outcome.addEventListener('change', () => load(true));
  more.addEventListener('click', () => load(false));
  const kept = h('span', {});
  api.auditRetention().then((r) => {
    kept.textContent = r.days > 0 ? ` Conservé ${r.days} jours (ici et dans les logs Grafana / Loki), puis supprimé automatiquement.`
      : ' Conservé sans limite de durée.';
  }).catch(() => {});
  replace(section, h('h2', { id: 'h-audit' }, 'Journal d’audit'),
    h('p', { class: 'help' }, 'Réservé aux administrateurs. Les identifiants sont abrégés ; aucun secret n’est jamais enregistré.', kept),
    h('div', { class: 'inline-form' }, field({ label: 'Action', input: action }), field({ label: 'Résultat', input: outcome })),
    body, h('div', { class: 'actions' }, more));
  load(true);
}
