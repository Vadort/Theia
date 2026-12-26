// Activité, en trois onglets : « Travaux » (ce que Theia fait maintenant et ce qui a échoué), « État du système » (services et workers) et
// « Journal » (qui a fait quoi ; droit audit.view). Un résumé en haut dit si tout va bien, quel que soit l'onglet.
// Seules des informations non sensibles sont affichées (aucun hôte, aucune configuration).
import { buildHash } from '../router.js';
import { renderStats } from '../stats.js';
import { errorState, field, h, loadingState, pageHeader, replace, stateBox } from '../dom.js';
import { SERVICE_LABELS, AUDIT_LABELS, formatAgo, formatDate, mediaTypeLabel, shortDuration } from '../format.js';
import { accelList } from '../pad-qc.js';
import { hasCap } from '../perm.js';
import { tabbed } from '../tabs.js';

const REFRESH_MS = 15000;

export const WORKER_LABELS = {
  indexer: { name: 'Indexation', role: 'analyse ffprobe, scans des stockages' },
  transcoder: { name: 'Transcodage', role: 'vignettes, proxys H.264, formats pivot' },
  'search-sync': { name: 'Synchronisation de la recherche', role: 'mise à jour de l’index Elasticsearch' },
};
export const AUX_LABELS = { ingest: 'Ingest (SRT, RTMP, MXL)', 'storage-mounter': 'Montage des stockages SMB/NFS', workflow: 'Moteur de workflows', 'mos-gateway': 'Conduites (MOS)' };
const WORKER_STATES = {
  ok: { label: 'Actif', badge: 'ok' },
  late: { label: 'Sans nouvelles', badge: 'warn' },
  down: { label: 'Arrêté', badge: 'error' },
};

export { formatAgo };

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

/** État du système, regroupé : lignes { group, name, role, badge, state, load, queues, seen }. Fonction pure (testée). */
export function systemRows(ready, system, searchDegraded) {
  const rows = [];
  for (const [name, value] of Object.entries(ready?.checks || {})) {
    rows.push({ group: 'Base technique', name: SERVICE_LABELS[name] || name, badge: value === 'ok' ? 'ok' : 'error', state: value === 'ok' ? 'Disponible' : 'Indisponible' });
  }
  if (ready && searchDegraded !== undefined) {
    rows.push({ group: 'Base technique', name: 'Moteur de recherche', badge: searchDegraded ? 'error' : 'ok', state: searchDegraded ? 'Mode dégradé' : 'Disponible' });
  }
  for (const w of system?.workers || []) {
    const st = workerState(w);
    rows.push({ group: 'Traitement des médias', name: WORKER_LABELS[w.service].name, role: WORKER_LABELS[w.service].role, badge: st.badge, state: st.label,
      load: w.instances ? `${w.busy} / ${w.threads} occupé${w.busy > 1 ? 's' : ''}` : '—', queues: w.queues, seen: formatAgo(w.last_seen_seconds) });
  }
  for (const x of system?.services || []) {
    rows.push({ group: x.service === 'workflow' ? 'Traitement des médias' : x.service === 'mos-gateway' ? 'Rédaction' : 'Entrées et stockages', name: AUX_LABELS[x.service] || x.service,
      badge: x.online ? 'ok' : 'warn', state: x.online ? 'En ligne' : 'Hors ligne' });
  }
  for (const n of system?.newsrooms || []) {
    rows.push({ group: 'Rédaction', name: n.id, role: n.pending ? `${n.pending} message${n.pending > 1 ? 's' : ''} en attente d’envoi` : null,
      badge: !n.connected ? 'error' : n.error ? 'warn' : 'ok', state: !n.connected ? 'Hors ligne' : n.error ? 'Échange refusé' : 'Reliée', seen: formatAgo(n.last_seen_seconds) });
  }
  const order = ['Base technique', 'Traitement des médias', 'Entrées et stockages', 'Rédaction'];
  return rows.sort((a, b) => order.indexOf(a.group) - order.indexOf(b.group));
}

export function systemTable(rows) {
  const groups = [...new Set(rows.map((r) => r.group))];
  return h('div', { class: 'table-wrap' }, h('table', { class: 'workers-table' },
    h('caption', { class: 'visually-hidden' }, 'État du système'),
    h('thead', {}, h('tr', {}, ['Service', 'État', 'Occupation', 'File de tâches', 'Dernier signal'].map((c) => h('th', { scope: 'col' }, c)))),
    groups.map((g) => h('tbody', {}, h('tr', { class: 'row-group' }, h('th', { colspan: '5', scope: 'rowgroup' }, g)),
      rows.filter((r) => r.group === g).map((r) => h('tr', {},
        h('th', { scope: 'row' }, r.name, r.role ? h('div', { class: 'muted' }, r.role) : null),
        h('td', {}, h('span', { class: `badge badge-${r.badge}` }, r.state)),
        h('td', { class: 'num' }, r.load || ''), r.queues ? queueCell(r.queues) : h('td', {}), h('td', {}, r.seen || '')))))));
}

/** Tout ce qui demande une attention, tous services confondus (fonction pure, testée). */
export function allAlerts({ ready, system, stats, searchDegraded }) {
  const down = systemRows(ready, null, searchDegraded).filter((r) => r.badge !== 'ok').map((r) => `${r.name} : ${r.state.toLowerCase()}.`);
  const online = system?.services.find((x) => x.service === 'workflow')?.online;
  const offline = (system?.services || []).filter((x) => !x.online && x.service !== 'workflow').map((x) => `${AUX_LABELS[x.service] || x.service} : hors ligne.`);
  const newsrooms = (system?.newsrooms || []).filter((n) => !n.connected).map((n) => `Rédaction ${n.id} : hors ligne. Les messages attendent son retour.`);
  return [...down, ...(system ? workerSummary(system).alerts : []), ...offline, ...newsrooms, ...(stats ? workflowAlerts(stats, online) : [])];
}

function ffmpegMeter(f, accel) {
  return h('div', { class: 'ffmpeg-meter' },
    h('label', { for: 'ffmpeg-slots' }, h('strong', {}, 'Conteneurs FFmpeg : '), `${f.active} / ${f.limit} en cours`,
      h('span', { class: 'muted' }, ` (limite configurée ; ${f.absolute_max} au maximum)`)),
    h('progress', { id: 'ffmpeg-slots', max: String(f.limit), value: String(Math.min(f.active, f.limit)) }),
    f.accel ? h('details', { class: 'accel-details', open: Boolean(accel?.closest('details')?.open) }, h('summary', {}, 'Accélérations GPU et CPU par conteneur'), accel) : null);
}

export { shortDuration };

/** Alertes de la section Workflows (fonction pure, testée). */
export function workflowAlerts(stats, online) {
  const out = [];
  if (online === false) out.push('Moteur de workflows arrêté : les jobs n’avancent plus. Vérifiez le service « workflow ».');
  if (stats.oldest_ready_seconds > 120) out.push(`Une étape attend son tour depuis ${shortDuration(stats.oldest_ready_seconds)} : le moteur est saturé ou bloqué.`);
  if (stats.awaiting_approval) out.push(`${stats.awaiting_approval} validation(s) attendent une décision (page Workflows).`);
  return out;
}

/** Travaux : une ligne par sorte de travail, mêmes colonnes partout, chaque nombre ouvre la liste correspondante. */
function workTable(rows) {
  const cell = (value, href, failed) => h('td', { class: 'num' }, value === null ? '—'
    : h('a', { href, class: `work-count${value ? '' : ' is-zero'}${failed && value ? ' is-failed' : ''}` }, String(value)));
  return h('div', { class: 'table-wrap' }, h('table', { class: 'work-table' },
    h('caption', { class: 'visually-hidden' }, 'Travaux'),
    h('thead', {}, h('tr', {}, ['Travail', 'En attente', 'En cours', 'En échec'].map((c, i) => h('th', { scope: 'col', class: i ? 'num' : null }, c)))),
    h('tbody', {}, rows.map((r) => h('tr', {}, h('th', { scope: 'row' }, r.name, h('div', { class: 'muted' }, r.role)),
      cell(r.pending, r.href('pending')), cell(r.running, r.href('processing')), cell(r.failed, r.href('failed'), true))))));
}

function workflowDetails(stats) {
  const plural = (n) => (n > 1 ? 's' : '');
  const list = (title, items, empty) => h('div', { class: 'card' }, h('h3', {}, title),
    items.length ? h('ol', { class: 'wf-stat-list' }, items.map((b) => h('li', {}, b.label, h('span', { class: 'muted' }, ` — ${b.count}`))))
      : h('p', { class: 'muted' }, empty));
  return [
    h('p', {}, `${stats.workflows_enabled} workflow${plural(stats.workflows_enabled)} actif${plural(stats.workflows_enabled)} sur ${stats.workflows_total}. `,
      `Dernières 24 h : ${stats.last_24h.succeeded} réussi${plural(stats.last_24h.succeeded)}, ${stats.last_24h.failed} en échec`,
      stats.avg_duration_seconds !== null ? `, durée moyenne ${shortDuration(stats.avg_duration_seconds)}` : '', '. ',
      `En pause : ${stats.on_hold}. À valider : ${stats.awaiting_approval}.`),
    h('div', { class: 'wf-stat-grid' },
      list('Briques les plus chargées', stats.busy_bricks, 'Aucun job actif.'),
      list('Briques en échec (24 h)', stats.failing_bricks, 'Aucun échec ces dernières 24 h.')),
  ];
}

const settled = (r) => (r.status === 'fulfilled' ? r.value : null);

export async function render({ api, state, main, params = {}, signal }) {
  const refresh = h('button', { type: 'button', class: 'btn', onclick: () => load() }, 'Actualiser');
  const checked = h('p', { class: 'help' });
  const summary = h('div', { 'aria-live': 'polite' }, loadingState());
  const showWf = hasCap(state.me, 'workflows.view');
  let accelNode = null;                       // gardé d'une actualisation à l'autre (essai du GPU en cours)
  const work = h('div', {}, loadingState());
  const system = h('div', {}, loadingState());
  const audit = hasCap(state.me, 'audit.view') ? h('div', {}) : null;
  const stats = hasCap(state.me, 'stats.view') ? h('div', {}) : null;
  if (!hasCap(state.me, 'activity.view')) {      // statistiques seules
    replace(main, pageHeader('Statistiques'), stats);
    renderStats(api, stats, signal);
    return undefined;
  }
  let statsReady = false;
  let auditReady = false;
  const tabs = tabbed([
    { id: 'work', label: 'Travaux', node: work },
    { id: 'system', label: 'État du système', node: system },
    ...(stats ? [{ id: 'stats', label: 'Statistiques', node: stats }] : []),
    ...(audit ? [{ id: 'audit', label: 'Journal', node: audit }] : []),
  ], { label: 'Activité', selected: params.tab, onSelect: (id) => {
    history.replaceState(null, '', buildHash('/activity', id === 'work' ? {} : { tab: id }));
    if (id === 'stats' && !statsReady) { statsReady = true; renderStats(api, stats, signal); }
    if (id === 'audit' && !auditReady) { auditReady = true; renderAudit(api, audit, signal); }
  } });
  replace(main, pageHeader('Activité', refresh), summary, tabs, checked);
  let timer = null;

  async function load() {
    clearTimeout(timer);
    const results = await Promise.allSettled([
      api.ready(),
      Promise.all(['pending', 'processing', 'failed'].map((status) => api.searchAssets({ status, limit: 1 }, signal))),
      api.searchAssets({ status: 'failed', limit: 10, sort: 'newest' }, signal),
      api.systemWorkers(signal),
      api.jobs({ limit: 1 }, signal),
      showWf ? api.workflowStats(signal) : Promise.resolve(null),
    ]);
    if (signal.aborted) return;
    const [ready, counts, failed, workers, jobs, stats] = results.map(settled);
    const error = (i, what) => (results[i].status === 'rejected' ? errorState(results[i].reason, { onRetry: load, what }) : null);
    checked.textContent = `Vérifié le ${formatDate(new Date().toISOString())} · actualisation automatique toutes les ${REFRESH_MS / 1000} s.`;
    const searchDegraded = counts ? counts.some((r) => r.degraded) : undefined;

    const alerts = allAlerts({ ready, system: workers, stats, searchDegraded });
    const unknown = !ready || !workers;
    replace(summary, alerts.length ? h('ul', { class: 'notice-list' }, alerts.map((a) => h('li', { class: 'notice notice-warn' }, a)))
      : h('p', { class: `notice ${unknown ? 'notice-warn' : 'notice-ok'}` }, unknown ? 'L’état du système n’a pas pu être vérifié en entier.' : 'Tout fonctionne : aucun service arrêté, aucune tâche bloquée.'));

    if (workers?.ffmpeg.accel) {
      if (accelNode) accelNode.update(workers.ffmpeg.accel);
      else accelNode = accelList(workers.ffmpeg.accel, { api: hasCap(state.me, 'settings.manage') ? api : null, signal });
    }
    const rows = [];
    if (counts) {
      rows.push({ name: 'Indexation', role: 'analyse des médias déposés', pending: counts[0].total, running: counts[1].total, failed: counts[2].total,
        href: (st) => `#/library?status=${st}` });
    }
    if (jobs) {
      rows.push({ name: 'Vignettes, proxys, formats pivot', role: 'page Jobs', pending: jobs.counts.pending || 0, running: jobs.counts.processing || 0,
        failed: jobs.counts.failed || 0, href: (st) => `#/jobs?status=${st}` });
    }
    if (stats) {
      rows.push({ name: 'Workflows', role: 'page Workflows', pending: stats.runs.pending || 0, running: stats.runs.running || 0, failed: stats.runs.failed || 0,
        href: () => '#/workflows' });
      rows.push({ name: 'Travaux média des workflows', role: 'transcodage, analyse, transcription…', pending: stats.media_jobs.pending, running: stats.media_jobs.processing,
        failed: null, href: () => '#/workflows' });
    }
    replace(work, rows.length ? workTable(rows) : null, error(1, 'l’état des médias'), error(4, 'les jobs'), error(5, 'l’état des workflows'),
      workers ? ffmpegMeter(workers.ffmpeg, accelNode) : null,
      h('section', { 'aria-labelledby': 'h-failed' }, h('h2', { id: 'h-failed' }, 'Derniers médias en échec'),
        failed ? (failed.items.length ? h('ul', { class: 'plain-list' }, failed.items.map((a) => h('li', {},
          h('a', { href: `#/assets/${a.id}` }, a.title), h('span', { class: 'muted' }, ` — ${mediaTypeLabel(a.mime_type)}, ${formatDate(a.created_at)}`))))
          : h('p', { class: 'muted' }, 'Aucun média en échec.')) : error(2, 'les médias en échec'),
        failed?.items.length ? h('p', { class: 'help' }, 'Ouvrez la fiche d’un média pour voir l’erreur et le relancer.') : null),
      stats ? h('section', { 'aria-labelledby': 'h-workflows' }, h('h2', { id: 'h-workflows' }, 'Workflows'), ...workflowDetails(stats)) : null);

    replace(system, ready || workers ? systemTable(systemRows(ready, workers, searchDegraded)) : null, error(0, 'l’état des services'), error(3, 'l’état des workers'),
      h('p', { class: 'help' }, 'Un worker envoie un signal toutes les 15 s. Une tâche abandonnée par un worker arrêté est reprise automatiquement.'));

    timer = setTimeout(function tick() {
      if (signal.aborted) return;
      if (document.hidden) { timer = setTimeout(tick, REFRESH_MS); return; }
      load();
    }, REFRESH_MS);
  }
  signal.addEventListener('abort', () => clearTimeout(timer));
  await load();
}

/** Détails d'un événement en une ligne ; identifiants techniques abrégés. Fonction pure (testée). */
export function auditDetails(details) {
  const short = (v) => String(v).replace(/\b([0-9a-f]{8})-[0-9a-f]{4}-[0-9a-f-]{22}\b/g, '$1');
  const parts = Object.entries(details || {}).filter(([, v]) => v !== null && v !== '');
  return parts.length ? parts.map(([k, v]) => `${k.replaceAll('_', ' ')} : ${short(Array.isArray(v) ? v.join(', ') : v !== null && typeof v === 'object' ? JSON.stringify(v) : v)}`).join(' · ') : '—';
}

/** Auteur et cible par leur nom, sinon par leur identifiant abrégé. */
function targetCell(e) {
  if (!e.target_type) return '—';
  const id = String(e.target_id || '');
  if (e.target_name) return e.target_name;
  if (e.target_type === 'asset' && id) return h('a', { href: `#/assets/${id}` }, 'Média');
  return [{ folder: 'Dossier', user: 'Compte', group: 'Groupe' }[e.target_type] || e.target_type, ' ', h('span', { class: 'mono' }, id.slice(0, 8))];
}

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
        h('td', {}, e.actor_name || (e.actor_user_id ? h('span', { class: 'mono' }, e.actor_user_id.slice(0, 8)) : '—'), e.actor_token_id ? ' (token)' : ''),
        h('td', {}, targetCell(e)),
        h('td', { class: 'help' }, auditDetails(e.details))))))));
  }
  action.addEventListener('change', () => load(true));
  outcome.addEventListener('change', () => load(true));
  more.addEventListener('click', () => load(false));
  const kept = h('span', {});
  api.auditRetention().then((r) => {
    kept.textContent = r.days > 0 ? ` Conservé ${r.days} jours (ici et dans les logs Grafana / Loki), puis supprimé automatiquement.`
      : ' Conservé sans limite de durée.';
  }).catch(() => {});
  replace(section, h('h2', { id: 'h-audit', class: 'visually-hidden' }, 'Journal d’audit'),
    h('p', { class: 'help' }, 'Qui a fait quoi, du plus récent au plus ancien. Aucun secret n’est jamais enregistré.', kept),
    h('div', { class: 'inline-form' }, field({ label: 'Action', input: action }), field({ label: 'Résultat', input: outcome })),
    body, h('div', { class: 'actions' }, more));
  load(true);
}
