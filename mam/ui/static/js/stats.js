// Activité → « Statistiques » : heures ingérées, livrées et stockées par mois et par service (dossier de premier niveau), et passages à
// l'antenne lus dans les journaux du playout. Graphiques en éléments HTML : ni bibliothèque, ni style en ligne (barres en SVG).
import { announce, append, busy, errorState, formMessage, h, loadingState, replace, stateBox } from './dom.js';
import { formatBytes, formatDate } from './format.js';
import { LOCALE } from './i18n.js';

export const MEASURES = [['ingested', 'Ingéré'], ['delivered', 'Livré'], ['stored', 'Stocké']];

/** « 1 250 h », « 12,5 h », « 45 min ». Fonction pure (testée). */
export function hoursText(seconds) {
  const hours = (seconds || 0) / 3600;
  if (!seconds) return '0 h';
  if (hours < 1) return `${Math.max(1, Math.round(seconds / 60))} min`;
  return `${hours.toLocaleString(LOCALE, { maximumFractionDigits: hours < 100 ? 1 : 0 })} h`;
}

/** Valeurs d'une mesure par mois, tous services ou un seul. Fonction pure (testée). */
export function series(data, key, folder = '') {
  const out = data.months.map((month) => ({ month, count: 0, seconds: 0, bytes: 0 }));
  const at = Object.fromEntries(out.map((o) => [o.month, o]));
  for (const r of data.rows) {
    if (folder && r.folder !== folder) continue;
    const o = at[r.month];
    if (o) { o.count += r[key].count; o.seconds += r[key].seconds; o.bytes += r[key].bytes; }
  }
  return out;
}

/** Haut de l'axe : 1, 2 ou 5 × une puissance de 10, jamais sous la valeur. Fonction pure (testée). */
export function niceMax(value) {
  if (!(value > 0)) return 1;
  const p = 10 ** Math.floor(Math.log10(value));
  return [1, 2, 5, 10].map((k) => k * p).find((x) => x >= value * 0.9999);
}

const monthName = (month, style = 'short') => new Date(`${month}-15T12:00:00Z`).toLocaleDateString(LOCALE, style === 'short' ? { month: 'short' } : { month: 'long', year: 'numeric' });

function svg(tag, attrs, ...children) {
  const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== null) el.setAttribute(k, String(v));
  return append(el, children);
}

/** Barre du bas vers le haut, coins arrondis en haut seulement. */
function barPath(x, w, top, bottom) {
  const r = Math.min(4, w / 2, bottom - top);
  return `M${x},${bottom}V${top + r}Q${x},${top} ${x + r},${top}H${x + w - r}Q${x + w},${top} ${x + w},${top + r}V${bottom}Z`;
}

function chart(label, points, note) {
  const W = 360, H = 170, L = 40, B = 142, T = 14, step = (W - L - 4) / points.length, w = Math.min(24, step - 3);
  const inMinutes = Math.max(...points.map((p) => p.seconds)) < 3600;
  const unit = inMinutes ? 60 : 3600;
  const max = niceMax(Math.max(...points.map((p) => p.seconds)) / unit);
  const y = (v) => B - (v / max) * (B - T);
  const num = (v) => v.toLocaleString(LOCALE, { maximumFractionDigits: 1 });
  const tip = h('p', { class: 'stat-tip', 'aria-hidden': 'true' });
  const describe = (p) => `${monthName(p.month, 'long')} : ${hoursText(p.seconds)}, ${p.count} média${p.count > 1 ? 's' : ''}, ${formatBytes(p.bytes)}`;
  const last = points[points.length - 1];
  const rest = () => { tip.textContent = describe(last); };
  rest();
  const every = points.length > 12 ? Math.ceil(points.length / 12) : 1;
  const node = svg('svg', { viewBox: `0 0 ${W} ${H}`, class: 'stat-chart', role: 'group', 'aria-label': `${label} par mois` },
    [0, max / 2, max].map((v) => [svg('line', { x1: L, x2: W, y1: y(v), y2: y(v), class: v ? 'stat-grid-line' : 'stat-axis' }),
      svg('text', { x: L - 6, y: y(v) + 3.5, class: 'stat-tick', 'text-anchor': 'end' }, `${num(v)}${v === max ? (inMinutes ? ' min' : ' h') : ''}`)]),
    points.map((p, i) => {
      const x = L + i * step + (step - w) / 2, top = Math.min(B - (p.seconds ? 1.5 : 0), y(p.seconds / unit));
      const g = svg('g', { class: 'stat-bar', tabindex: '0', role: 'img', 'aria-label': describe(p) },
        svg('rect', { x: L + i * step, y: 0, width: step, height: H, class: 'stat-hit' }),
        p.seconds ? svg('path', { d: barPath(x, w, top, B) }) : null,
        i % every === 0 ? svg('text', { x: x + w / 2, y: B + 15, class: 'stat-tick', 'text-anchor': 'middle' }, monthName(p.month)) : null);
      for (const type of ['mouseenter', 'focus']) g.addEventListener(type, () => { tip.textContent = describe(p); });
      return g;
    }));
  node.addEventListener('mouseleave', rest);
  return h('section', { class: 'card stat-card' }, h('h3', {}, label), h('p', { class: 'stat-value' }, hoursText(last.seconds),
    h('span', { class: 'muted' }, note)), node, tip);
}

function serviceTable(data) {
  const month = data.months[data.months.length - 1];
  const rows = data.folders.map((folder) => {
    const sum = Object.fromEntries(MEASURES.map(([k]) => {
      const s = series(data, k, folder);
      return [k, k === 'stored' ? s[s.length - 1] : s.reduce((a, p) => ({ count: a.count + p.count, seconds: a.seconds + p.seconds, bytes: a.bytes + p.bytes }), { count: 0, seconds: 0, bytes: 0 })];
    }));
    return { folder, ...sum };
  }).sort((a, b) => b.ingested.seconds - a.ingested.seconds || a.folder.localeCompare(b.folder));
  const cell = (a) => h('td', { class: 'num' }, hoursText(a.seconds), h('div', { class: 'muted' }, `${a.count} · ${formatBytes(a.bytes)}`));
  return h('div', { class: 'table-wrap' }, h('table', {}, h('caption', { class: 'visually-hidden' }, 'Par service'),
    h('thead', {}, h('tr', {}, h('th', { scope: 'col' }, 'Service'), h('th', { scope: 'col', class: 'num' }, 'Ingéré'), h('th', { scope: 'col', class: 'num' }, 'Livré'),
      h('th', { scope: 'col', class: 'num' }, `Stocké, ${monthName(month, 'long')}`))),
    h('tbody', {}, rows.map((r) => h('tr', {}, h('th', { scope: 'row' }, r.folder), MEASURES.map(([k]) => cell(r[k])))))));
}

function monthTable(data, folder) {
  const all = MEASURES.map(([k]) => series(data, k, folder));
  return h('details', { class: 'stat-details' }, h('summary', {}, 'Voir les chiffres mois par mois'),
    h('div', { class: 'table-wrap' }, h('table', {}, h('thead', {}, h('tr', {}, h('th', { scope: 'col' }, 'Mois'), MEASURES.map(([, l]) => h('th', { scope: 'col', class: 'num' }, l)))),
      h('tbody', {}, data.months.map((m, i) => h('tr', {}, h('th', { scope: 'row' }, monthName(m, 'long')), all.map((s) => h('td', { class: 'num' }, hoursText(s[i].seconds)))))))));
}

const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;

/** Durée diffusée : secondes seules si courte. */
export const airTime = (s) => (s < 60 ? `${Math.round(s)} s` : s < 3600 ? `${Math.floor(s / 60)} min ${String(Math.round(s % 60)).padStart(2, '0')}` : hoursText(s));

function airPart(api, signal) {
  const now = new Date();
  const from = h('input', { type: 'date', id: 'air-from', value: iso(new Date(now.getFullYear(), now.getMonth(), 1)), onchange: () => load() });
  const to = h('input', { type: 'date', id: 'air-to', value: iso(now), onchange: () => load() });
  const msg = h('div', { 'aria-live': 'polite' });
  const body = h('div', {}, loadingState());
  const csv = h('button', { type: 'button', class: 'btn', onclick: async () => {
    busy(csv, true, 'Téléchargement…');
    try {
      const blob = await (await api.airReportCsv(from.value, to.value)).blob();
      const url = URL.createObjectURL(blob);
      const a = h('a', { href: url, download: `diffusion_${from.value}_${to.value}.csv`, hidden: true });
      document.body.append(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 10000);
      announce('Rapport téléchargé.');
    } catch (err) { formMessage(msg, 'error', err.message); }
    busy(csv, false);
  } }, 'Télécharger (CSV)');
  async function load() {
    if (!from.value || !to.value) return;
    replace(msg);
    try {
      const d = await api.airReport(from.value, to.value, signal);
      if (signal.aborted) return;
      csv.disabled = !d.items.length;
      replace(body, !d.items.length ? stateBox({ title: 'Aucun passage sur cette période.', message: 'Les passages viennent du journal d’antenne du playout : Paramètres → Échanges → Journal de diffusion.' })
        : [h('p', {}, `${d.total} passage${d.total > 1 ? 's' : ''} à l’antenne`, d.failed ? `, ${d.failed} raté${d.failed > 1 ? 's' : ''}` : '', d.unknown ? `. ${d.unknown} sans média reconnu dans Theia.` : '.'),
          h('div', { class: 'table-wrap' }, h('table', {}, h('caption', { class: 'visually-hidden' }, 'Médias passés à l’antenne'),
            h('thead', {}, h('tr', {}, [['Média'], ['Chaîne'], ['Passages', 1], ['Durée diffusée', 1], ['Dernier passage']].map(([l, n]) => h('th', { scope: 'col', class: n ? 'num' : null }, l)))),
            h('tbody', {}, d.items.map((r) => h('tr', {}, h('td', {}, r.asset_id ? h('a', { href: `#/assets/${r.asset_id}` }, r.title) : [r.title, h('div', { class: 'muted' }, 'inconnu de Theia')]),
              h('td', {}, r.channel), h('td', { class: 'num' }, String(r.count)), h('td', { class: 'num' }, airTime(r.seconds)), h('td', { class: 'nowrap' }, formatDate(r.last)))))))]);
    } catch (err) { if (!signal.aborted) replace(body, errorState(err, { onRetry: load, what: 'les passages à l’antenne' })); }
  }
  load();
  return h('section', { class: 'stat-air', 'aria-labelledby': 'h-air' }, h('div', { class: 'stat-head' }, h('h2', { id: 'h-air' }, 'Passages à l’antenne'),
    h('div', { class: 'stat-filters' }, h('label', { for: 'air-from' }, 'Du'), from, h('label', { for: 'air-to' }, 'au'), to, csv)), msg, body);
}

export function renderStats(api, node, signal) {
  let data = null;
  let folder = '';
  const charts = h('div', {}, loadingState());
  const service = h('select', { id: 'stat-folder', onchange: () => { folder = service.value; draw(); } });
  const months = h('select', { id: 'stat-months', onchange: () => load() }, [['6', '6 mois'], ['12', '12 mois'], ['24', '2 ans']].map(([v, l]) => h('option', { value: v, selected: v === '12' }, l)));
  const draw = () => {
    replace(service, h('option', { value: '' }, 'Tous les services'), data.folders.map((f) => h('option', { value: f, selected: f === folder }, f)));
    if (!data.rows.length) { replace(charts, stateBox({ title: 'Pas encore de chiffres.', message: 'Ils apparaissent quelques minutes après le premier média déposé.' })); return; }
    replace(charts, h('div', { class: 'stat-charts' }, MEASURES.map(([k, l]) => chart(l, series(data, k, folder), k === 'stored' ? 'aujourd’hui' : 'ce mois-ci'))),
      data.stock_since ? h('p', { class: 'help' }, `Le stock est relevé chaque jour depuis le ${new Date(`${data.stock_since}T12:00:00`).toLocaleDateString(LOCALE)}.`) : null,
      monthTable(data, folder), folder ? null : [h('h3', {}, 'Par service'), serviceTable(data)]);
  };
  async function load() {
    try { data = await api.activityStats(Number(months.value), signal); if (!signal.aborted) draw(); } catch (err) {
      if (!signal.aborted) replace(charts, errorState(err, { onRetry: load, what: 'les statistiques' }));
    }
  }
  replace(node, h('div', { class: 'stat-head' }, h('h2', {}, 'Heures de média'), h('div', { class: 'stat-filters' },
    h('label', { for: 'stat-folder' }, 'Service'), service, h('label', { for: 'stat-months' }, 'Période'), months)), charts, airPart(api, signal));
  load();
}
