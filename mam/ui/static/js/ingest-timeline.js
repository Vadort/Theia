// Timeline de la page Ingest : une ligne par source SRT, les enregistrements sur un axe du temps qui défile
// (heure locale du navigateur), ligne « maintenant », zoom, navigation et « Suivre le direct ». Lecture seule :
// cliquer un bloc le sélectionne (détail affiché par la page). Les fonctions pures sont exportées et testées.
import { h, replace } from './dom.js';
import { formatClock, parseApiDate } from './format.js';

/** Instant (ms) d'une date de l'API (sans fuseau : UTC, comme partout dans l'interface). */
const ms = (iso) => parseApiDate(iso).getTime();

const MIN = 60_000;
export const SPANS = [{ minutes: 120, label: '2 h' }, { minutes: 240, label: '4 h' }, { minutes: 480, label: '8 h' }, { minutes: 1440, label: '24 h' }];
export const FOLLOW_AT = 0.7;
export const MIN_WIDTH = 0.6;                // largeur minimale d'un bloc, en % de la plage                 // en suivi du direct, « maintenant » à 70 % de la largeur

/** Plage affichée [start, end[ en ms ; en suivi du direct, elle avance avec l'heure. */
export function timelineWindow({ now, span, follow, start }) {
  const s = follow || start == null ? now - span * MIN * FOLLOW_AT : start;
  return { start: s, end: s + span * MIN };
}

/** Pas des graduations selon le zoom (minutes). */
export const tickStep = (span) => (span <= 120 ? 15 : span <= 240 ? 30 : span <= 480 ? 60 : 120);

/** Graduations alignées sur l'heure locale : [{ t, pct, label }]. */
export function timelineTicks(win, span) {
  const step = tickStep(span) * MIN;
  const day = new Date(win.start);
  day.setHours(0, 0, 0, 0);
  const base = day.getTime();
  const out = [];
  for (let t = base + Math.ceil((win.start - base) / step) * step; t < win.end; t += step) {
    const d = new Date(t);
    out.push({ t, pct: ((t - win.start) / (win.end - win.start)) * 100,
      label: `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}` });
  }
  return out;
}

/** Fin affichée d'un enregistrement (ms) : sa fin, sinon « maintenant » tant qu'il reçoit, sinon début + durée. */
export function recordingEnd(r, now) {
  if (r.ended_at) return ms(r.ended_at);
  const start = ms(r.started_at);
  if (r.status === 'receiving') return Math.max(start, now);
  return start + Math.max(60, r.duration_seconds || 0) * 1000;
}

/** Position d'un bloc en % de la plage (null s'il est hors plage) ; coupé à gauche ou à droite s'il déborde. */
export function blockLayout(r, win, now) {
  const start = ms(r.started_at);
  const end = recordingEnd(r, now);
  if (end <= win.start || start >= win.end) return null;
  const span = win.end - win.start;
  const left = Math.max(0, ((start - win.start) / span) * 100);
  const right = Math.min(100, ((end - win.start) / span) * 100);
  // Bloc très court : largeur minimale prise vers la gauche, pour qu'il finisse toujours à sa fin réelle
  // (un enregistrement qui commence finit sur la ligne « maintenant », jamais au-delà).
  const width = Math.max(right - left, MIN_WIDTH);
  return { left: Math.max(0, right - width), width, cutStart: start < win.start, cutEnd: end > win.end };
}

/** Lignes : une par source (ordre de la liste) ; les enregistrements d'une source supprimée sont regroupés par nom. */
export function timelineRows(sources, recordings) {
  const rows = sources.map((s) => ({ key: s.id, source: s, name: s.name, recordings: [] }));
  const byId = new Map(rows.map((r) => [r.key, r]));
  for (const rec of recordings) {
    let row = byId.get(rec.source_id);
    if (!row) {
      const key = `deleted:${rec.source_name}`;
      row = byId.get(key);
      if (!row) { row = { key, source: null, name: rec.source_name, recordings: [] }; byId.set(key, row); rows.push(row); }
    }
    row.recordings.push(rec);
  }
  return rows;
}

/** Positionne un élément (CSSOM : pas d'attribut style, compatible avec la CSP). */
const at = (el, props) => { Object.assign(el.style, props); return el; };

const hhmm = (t) => new Date(t).toLocaleTimeString('fr-FR', { hour: '2-digit', minute: '2-digit' });
export const fullDay = (t) => new Date(t).toLocaleDateString('fr-FR', { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });

/**
 * Composant. options : stateLabels (états des sources), recordingLabels (états des enregistrements),
 * onSelect(rec), onWindow(win) (la page recharge les enregistrements si la plage sort de ce qu'elle a lu).
 * Retourne { node, setData(sources, recordings), select(id), window(), destroy() }.
 */
/** Boutons REC / STOP d'une source : état et raison s'ils sont indisponibles (fonction pure, testée). */
export function recControls(s) {
  if (!s?.rec_supported) return null;
  const noRight = 'Droit « Ingest : enregistrer » et droit de dépôt sur le dossier de destination requis.';
  return {
    rec: { disabled: !s.can_record || !s.enabled || s.rec_armed,
      hint: !s.can_record ? noRight : !s.enabled ? 'Écoute arrêtée : démarrez l’écoute de la source (configuration).'
        : s.rec_armed ? 'Enregistrement déjà demandé.' : null },
    stop: { disabled: !s.can_record || !s.rec_armed, hint: !s.can_record ? noRight : !s.rec_armed ? 'Aucun enregistrement en cours.' : null },
    waiting: Boolean(s.rec_armed && s.state !== 'receiving'),
  };
}

export function ingestTimeline({ stateLabels, recordingLabels, onSelect, onWindow, onRec, onStop, now = () => Date.now() }) {
  let span = Number(sessionStorage.getItem('mam.ingest.span')) || 240;
  if (!SPANS.some((s) => s.minutes === span)) span = 240;
  let follow = true;
  let start = null;
  let sources = [];
  let recordings = [];
  let selected = null;
  const clock = h('span', { class: 'itl-clock mono', 'aria-hidden': 'true' });
  const dayLabel = h('span', { class: 'itl-day' });
  const grid = h('div', { class: 'itl-grid' });
  const win = () => timelineWindow({ now: now(), span, follow, start });

  const setWindow = (changes) => {
    ({ span = span, follow = follow, start = start } = { span, follow, start, ...changes });
    sessionStorage.setItem('mam.ingest.span', String(span));
    draw();
    onWindow?.(win());
  };
  const shift = (dir) => { const w = win(); setWindow({ follow: false, start: w.start + dir * (span * MIN) / 2 }); };
  const toolBtn = (label, attrs) => h('button', { type: 'button', class: 'btn btn-small', ...attrs }, label);
  const zoomBtns = SPANS.map((s) => toolBtn(s.label, { 'data-key': `tl-zoom-${s.minutes}`, 'aria-label': `Afficher ${s.label}`,
    onclick: () => { const w = win(); const center = (w.start + w.end) / 2; setWindow({ span: s.minutes, start: center - (s.minutes * MIN) / 2 }); } }));
  const followBtn = toolBtn('Suivre le direct', { class: 'btn btn-small itl-follow', 'data-key': 'itl-follow',
    onclick: () => setWindow({ follow: !follow, start: win().start }) });
  const toolbar = h('div', { class: 'itl-toolbar', role: 'toolbar', 'aria-label': 'Affichage de la timeline' },
    toolBtn('‹', { 'aria-label': 'Plage précédente', 'data-key': 'tl-prev', onclick: () => shift(-1) }),
    dayLabel,
    toolBtn('›', { 'aria-label': 'Plage suivante', 'data-key': 'tl-next', onclick: () => shift(1) }),
    h('span', { class: 'itl-sep', 'aria-hidden': 'true' }),
    h('span', { class: 'help' }, 'Zoom'), ...zoomBtns,
    h('span', { class: 'itl-spacer' }), followBtn, clock);
  const legend = h('ul', { class: 'itl-legend', 'aria-label': 'Légende' },
    ['receiving', 'finalizing', 'completed', 'failed'].map((k) => h('li', {}, h('span', { class: `itl-swatch itl-${k}`, 'aria-hidden': 'true' }), recordingLabels[k])));
  const node = h('div', { class: 'ingest-timeline' }, toolbar, h('div', { class: 'itl-scroll' }, grid), legend);

  function draw() {
    const t = now();
    const w = win();
    const ticks = timelineTicks(w, span);
    const nowPct = ((t - w.start) / (w.end - w.start)) * 100;
    const nowVisible = nowPct >= 0 && nowPct <= 100;
    clock.textContent = new Date(t).toLocaleTimeString('fr-FR');
    dayLabel.textContent = fullDay((w.start + w.end) / 2);
    for (const b of zoomBtns) b.setAttribute('aria-pressed', String(b.dataset.key === `tl-zoom-${span}`));
    followBtn.setAttribute('aria-pressed', String(follow));
    const lines = ticks.map((k) => at(h('span', { class: 'itl-gridline' }), { left: `${k.pct}%` }));
    const nowLine = nowVisible ? at(h('span', { class: 'itl-now', 'aria-hidden': 'true' }), { left: `${nowPct}%` }) : null;
    const head = h('div', { class: 'itl-row itl-head' }, h('div', { class: 'itl-label' }, 'Sources SRT'),
      h('div', { class: 'itl-track itl-ruler', 'aria-hidden': 'true' }, ticks.map((k) => at(h('span', { class: 'itl-tick' }, k.label), { left: `${k.pct}%` })),
        nowVisible ? at(h('span', { class: 'itl-now-tag' }, hhmm(t)), { left: `${nowPct}%` }) : null));
    const rows = timelineRows(sources, recordings).map((row) => {
      const s = row.source;
      const current = row.recordings.find((r) => r.status === 'receiving');
      const blocks = row.recordings.map((r) => {
        const pos = blockLayout(r, w, t);
        if (!pos) return null;
        const end = recordingEnd(r, t);
        const time = r.status === 'receiving' ? `depuis ${hhmm(ms(r.started_at))} · ${formatClock((t - ms(r.started_at)) / 1000)}`
          : `${hhmm(ms(r.started_at))} → ${hhmm(end)}`;
        return at(h('button', { type: 'button', class: `itl-block itl-${r.status}${pos.width < 2.5 ? ' is-narrow' : ''}${pos.cutStart ? ' cut-start' : ''}${pos.cutEnd ? ' cut-end' : ''}`,
          'data-key': `tl-rec-${r.id}`, 'data-recording-block': r.id,
          'aria-pressed': String(selected === r.id), title: `${row.name} — ${recordingLabels[r.status]} — ${time}`,
          'aria-label': `${row.name}, ${recordingLabels[r.status]}, ${time}`, onclick: () => { selected = r.id; draw(); onSelect?.(r); } },
        h('span', { class: 'itl-block-title' }, recordingLabels[r.status]), h('span', { class: 'itl-block-time' }, time)), { right: `${100 - pos.left - pos.width}%`, width: `${pos.width}%` });   // ancré à droite : un bloc étroit (padding) déborde vers la gauche, jamais au-delà de sa fin
      });
      const ctl = recControls(s);
      const stateText = !s ? 'Source supprimée' : ctl?.waiting ? 'REC armé · en attente du flux' : stateLabels[s.state]?.[0] || s.state;
      const timer = current ? h('span', { class: 'itl-timer mono' }, `● ${formatClock((t - ms(current.started_at)) / 1000)}`) : null;
      const recBtn = (kind, label, c, action) => h('button', { type: 'button', class: `itl-btn itl-btn-${kind}`, 'data-key': `${kind}-${s.id}`,
        disabled: c.disabled, title: c.hint || null, 'aria-label': `${label} — ${s.name}${c.hint ? ` (${c.hint})` : ''}`, onclick: () => action?.(s) }, label);
      return h('div', { class: 'itl-row', 'data-tl-source': row.key },
        h('div', { class: 'itl-label' },
          h('div', { class: 'itl-name' }, h('span', { class: `itl-dot is-${s ? s.state : 'deleted'}${ctl?.waiting ? ' is-armed' : ''}`, 'aria-hidden': 'true' }),
            h('strong', {}, row.name), h('span', { class: 'itl-sub' }, stateText)),
          ctl ? h('div', { class: 'itl-rec' }, recBtn('rec', '● REC', ctl.rec, onRec), recBtn('stop', '■ STOP', ctl.stop, onStop), timer)
            : timer ? h('div', { class: 'itl-rec' }, timer) : null),
        h('div', { class: 'itl-track' }, lines, nowVisible ? at(h('span', { class: 'itl-past' }), { width: `${nowPct}%` }) : null, blocks, nowLine));
    });
    const focused = grid.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    replace(grid, head, rows.length ? rows : h('p', { class: 'itl-empty help' }, 'Aucune source SRT.'));
    if (focused) grid.querySelector(`[data-key="${focused}"]`)?.focus();
  }

  // Défilement : l'horloge chaque seconde, la grille toutes les 5 s (assez pour une ligne « maintenant » fluide).
  let n = 0;
  const timer = setInterval(() => {
    if (document.hidden) return;
    n += 1;
    if (n % 5 === 0) {
      draw();
      if (follow) onWindow?.(win());
    } else clock.textContent = new Date(now()).toLocaleTimeString('fr-FR');
  }, 1000);

  return {
    node,
    setData(nextSources, nextRecordings) { sources = nextSources; recordings = nextRecordings; draw(); },
    select(id) { selected = id; draw(); },
    window: win,
    destroy() { clearInterval(timer); },
  };
}
