// Activité et observabilité : services, moteur de recherche, traitements en échec, journal d'audit (admin).
// Seules des informations non sensibles sont affichées (aucun hôte, aucune configuration).
import { errorState, field, h, loadingState, missingApi, pageHeader, replace, stateBox } from '../dom.js';
import { AUDIT_LABELS, formatDate, mediaTypeLabel } from '../format.js';

const SERVICE_LABELS = { postgres: 'Base de données', redis: 'File de tâches', storage: 'Stockage des médias' };

export function serviceRows(ready, searchDegraded) {
  const rows = Object.entries(ready.checks || {}).map(([name, value]) => [SERVICE_LABELS[name] || name, value === 'ok']);
  if (searchDegraded !== undefined) rows.push(['Moteur de recherche', !searchDegraded]);
  return h('div', { class: 'table-wrap' }, h('table', {},
    h('caption', {}, ready.status === 'ready' ? 'Tous les services essentiels répondent.' : 'Au moins un service essentiel ne répond pas.'),
    h('thead', {}, h('tr', {}, h('th', { scope: 'col' }, 'Service'), h('th', { scope: 'col' }, 'État'))),
    h('tbody', {}, rows.map(([label, ok]) => h('tr', {}, h('td', {}, label),
      h('td', {}, h('span', { class: `badge badge-${ok ? 'ok' : 'error'}` }, ok ? 'Disponible' : (label === 'Moteur de recherche' ? 'Mode dégradé' : 'Indisponible'))))))));
}

export async function render({ api, state, main, signal }) {
  const refresh = h('button', { type: 'button', class: 'btn', onclick: () => load() }, 'Actualiser');
  const services = h('section', {}, h('h2', {}, 'Services'), loadingState());
  const processing = h('section', {}, h('h2', {}, 'Traitements'), loadingState());
  const audit = state.me.is_admin ? h('section', { 'aria-labelledby': 'h-audit' }) : null;
  replace(main, pageHeader('Activité', refresh), services, processing, audit);

  async function load() {
    const [ready, counts, failed] = await Promise.allSettled([
      api.ready(),
      Promise.all(['pending', 'processing', 'failed'].map((status) => api.searchAssets({ status, limit: 1 }, signal))),
      api.searchAssets({ status: 'failed', limit: 10, sort: 'newest' }, signal),
    ]);
    if (signal.aborted) return;
    const degraded = counts.status === 'fulfilled' ? counts.value.some((r) => r.degraded) : undefined;
    replace(services, h('h2', {}, 'Services'),
      ready.status === 'fulfilled' ? serviceRows(ready.value, degraded) : errorState(ready.reason, { onRetry: load }),
      h('p', { class: 'help' }, `Vérifié le ${formatDate(new Date().toISOString())}.`),
      missingApi('Workers', 'l’état des workers (indexation, transcodage, synchronisation) n’est pas exposé par l’API.'));

    const title = h('h2', {}, 'Traitements');
    if (counts.status === 'rejected') { replace(processing, title, errorState(counts.reason, { onRetry: load })); }
    else {
      const [p, r, f] = counts.value.map((x) => x.total);
      replace(processing, title,
        h('div', { class: 'cards' },
          card('En attente', p, '#/library?status=pending'), card('En cours', r, '#/library?status=processing'),
          card('En échec', f, '#/library?status=failed')),
        h('h3', {}, 'Derniers médias en échec'),
        failed.status === 'rejected' ? errorState(failed.reason, { onRetry: load })
          : failed.value.items.length ? h('ul', {}, failed.value.items.map((a) => h('li', {},
            h('a', { href: `#/assets/${a.id}` }, a.title), ` — ${mediaTypeLabel(a.mime_type)}, ${formatDate(a.created_at)}`)))
            : stateBox({ kind: 'empty', title: 'Aucun média en échec' }),
        h('p', { class: 'help' }, 'Ouvrez la fiche d’un média en échec pour voir l’erreur et le relancer si vous en avez le droit.'),
        missingApi('Dérivés en échec et files de tâches', 'la recherche ne filtre pas encore sur l’état des vignettes et proxys, et la taille des files n’est pas exposée.'));
    }
  }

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
  replace(section, h('h2', { id: 'h-audit' }, 'Journal d’audit'),
    h('p', { class: 'help' }, 'Réservé aux administrateurs. Les identifiants sont abrégés ; aucun secret n’est jamais enregistré.'),
    h('div', { class: 'inline-form' }, field({ label: 'Action', input: action }), field({ label: 'Résultat', input: outcome })),
    body, h('div', { class: 'actions' }, more));
  load(true);
}
