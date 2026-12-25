// Fiche média : onglet « Workflows » — les jobs de workflow du média, en cours et passés, avec leurs étapes à la demande.
// Suivi toutes les 5 s tant qu'un job est actif ; ensuite, plus rien n'est demandé.
import { announce, busy, h, replace, statusBadge } from './dom.js';
import { formatDate, formatElapsed, parseApiDate, progressLabel, shortDuration } from './format.js';
import { icon } from './icons.js';
import { formatTimecode, parseFps } from './player.js';
import { isGone, retryDelay } from './polling.js';

const PAGE = 20;
const EVERY_MS = 5000;
const isActive = (r) => r.status === 'pending' || r.status === 'running';

const TRIGGERS = {
  manual: 'lancé à la main', 'asset.ready': 'à l’arrivée du média', 'search.match': 'recherche enregistrée', 'schedule.interval': 'planifié',
  'webhook.receive': 'webhook', 'folder.watch': 'watch folder', 'workflow.call': 'appelé par un autre workflow',
};
/** Ce qui a lancé le job. Fonction pure, testée. */
export const triggerLabel = (key) => TRIGGERS[key] || key;

/** Durée d'un job : terminé, le temps passé ; en cours, depuis quand. Fonction pure, testée. */
export function runTime(run, now = Date.now()) {
  if (!run.created_at) return '';
  if (run.finished_at) return shortDuration(Math.max(0, (parseApiDate(run.finished_at) - parseApiDate(run.created_at)) / 1000));
  return isActive(run) ? `depuis ${formatElapsed(run.created_at, now)}` : '';
}

export function workflowRunsSection({ api, asset, signal, manage }) {
  const node = h('div', {});
  const label = h('span', {}, 'Workflows');
  const rate = () => parseFps(asset.media_metadata || {}) || 25;
  const open = new Map();              // job ouvert → ses étapes (null : en chargement)
  let data = null;
  let limit = PAGE;
  let timer = null;
  let failures = 0;
  let shown = null;
  let request = 0;

  const act = async (e, call, done) => {
    const button = e.currentTarget;
    busy(button, true);
    try { await call(); announce(done); shown = null; await load(); } catch (err) { busy(button, false); button.title = err.message; announce(err.message, true); }
  };

  const steps = (list) => (list ? h('ol', { class: 'steps wf-run-steps run-steps' }, list.map((s) => h('li', {},
    statusBadge(s.status === 'ready' || (s.status === 'running' && s.output?.waiting) ? 'waiting' : s.status), ' ', h('strong', {}, s.label),
    s.created_at ? h('span', { class: 'muted' }, ' · ', h('span', {}, s.finished_at ? shortDuration(Math.max(0, (parseApiDate(s.finished_at) - parseApiDate(s.created_at)) / 1000)) : `depuis ${formatElapsed(s.created_at)}`)) : null,
    s.status === 'running' && s.output?.progress != null ? h('span', { class: 'muted' }, ` · ${s.output.progress} %`) : null,
    s.error ? h('p', { class: s.status === 'cancelled' ? 'muted' : 'field-error' }, s.error) : null))) : h('p', { class: 'help' }, 'Chargement…'));

  const toggle = async (run) => {
    if (open.has(run.id)) { open.delete(run.id); draw(); return; }
    open.set(run.id, null);
    draw();
    await loadSteps(run.id);
    draw();
  };
  const loadSteps = async (id) => {
    try { const run = await api.workflowRun(id, signal); if (open.has(id)) open.set(id, run.steps || []); } catch { open.delete(id); }
  };

  function draw() {
    const key = JSON.stringify([data, [...open]]);
    if (key === shown && !data.items.some(isActive)) return;
    shown = key;
    const focused = node.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    const active = data.items.filter(isActive).length;
    replace(label, 'Workflows', active ? [' ', h('span', { class: 'badge badge-processing' }, `${active} en cours`)] : null);
    replace(node, data.items.length ? h('ul', { class: 'run-list' }, data.items.map((r) => h('li', {},
      h('div', { class: 'run-row' },
        h('button', { type: 'button', class: 'btn btn-small btn-quiet', 'data-key': `steps-${r.id}`, 'aria-expanded': String(open.has(r.id)),
          'aria-label': `Étapes du job du ${formatDate(r.created_at)}`, onclick: () => toggle(r) }, icon('chevron')),
        h('div', { class: 'run-main' }, r.builtin ? h('span', {}, r.workflow_name) : h('a', { href: `#/workflows?id=${encodeURIComponent(r.workflow_id)}` }, r.workflow_name),
          r.clip_in != null ? h('div', { class: 'run-clip' }, h('span', { class: 'badge badge-clip' }, 'Lancé sur le subclip'), ' ', h('strong', {}, r.subclip_title || '—'),
            h('span', { class: 'mono muted' }, ` ${formatTimecode(r.clip_in, rate())} → ${formatTimecode(r.clip_out, rate())}`)) : null,
          h('div', { class: 'muted' }, formatDate(r.created_at), ' · ', h('span', {}, triggerLabel(r.triggered_by)), r.finished_at || isActive(r) ? [' · ', h('span', {}, runTime(r))] : null)),
        h('div', { class: 'muted' }, h('span', {}, progressLabel(r)), isActive(r) && r.current.length ? [' · ', r.current.map((c, i) => [i ? ', ' : '', h('span', {}, c)])] : null),
        statusBadge(r.state),
        manage && isActive(r) ? h('button', { type: 'button', class: 'btn btn-small requires-online', 'data-key': `cancel-${r.id}`,
          onclick: (e) => act(e, () => api.cancelWorkflowRun(r.id), 'Job annulé.') }, 'Annuler') : null,
        manage && r.status === 'failed' ? h('button', { type: 'button', class: 'btn btn-small requires-online', 'data-key': `retry-${r.id}`,
          onclick: (e) => act(e, () => api.retryWorkflowRun(r.id), 'Job relancé.') }, icon('retry', { size: 15 }), 'Relancer') : null),
      r.error ? h('p', { class: 'field-error' }, r.error) : null,
      open.has(r.id) ? steps(open.get(r.id)) : null))) : h('p', { class: 'help' }, 'Ce média n’est passé par aucun workflow.'),
    data.total > data.items.length ? h('div', { class: 'actions' }, h('button', { type: 'button', class: 'btn btn-small', 'data-key': 'more',
      onclick: (e) => { busy(e.currentTarget, true); limit = Math.min(200, limit + 50); load(); } }, 'Afficher plus')) : null);
    if (focused) node.querySelector(`[data-key="${focused}"]`)?.focus({ preventScroll: true });
  }

  async function load() {
    clearTimeout(timer);
    const mine = ++request;
    try {
      if (data && document.hidden) { plan(); return; }
      const fresh = await api.workflowRuns({ asset_id: asset.id, limit }, signal);
      if (mine !== request) return;
      const moving = new Set(fresh.items.filter(isActive).map((r) => r.id).concat((data?.items || []).filter(isActive).map((r) => r.id)));
      await Promise.all([...open.keys()].filter((id) => moving.has(id)).map(loadSteps));
      if (mine !== request) return;
      data = fresh;
      failures = 0;
      draw();
    } catch (err) {
      if (signal.aborted || mine !== request) return;
      failures += 1;
      if (isGone(err)) return;
      if (!data) replace(node, h('p', { class: 'form-msg form-msg-error', role: 'alert' }, `Workflows indisponibles : ${err.message}`),
        h('button', { type: 'button', class: 'btn btn-small', onclick: () => load() }, 'Réessayer'));
    }
    plan();
  }
  function plan() {
    clearTimeout(timer);
    if (!signal.aborted && data?.items.some(isActive)) timer = setTimeout(load, retryDelay(EVERY_MS, failures));
  }
  signal.addEventListener('abort', () => clearTimeout(timer), { once: true });

  replace(node, h('p', { class: 'help' }, 'Chargement…'));
  load();
  return { node, label, reload: load, update(fresh) { if (fresh.updated_at !== asset.updated_at) { asset = fresh; load(); } } };
}
