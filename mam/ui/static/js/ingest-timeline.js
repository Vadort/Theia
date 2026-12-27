// Timeline de la page Ingest : une ligne par source SRT, les enregistrements sur un axe du temps qui défile
// (heure locale du navigateur), ligne « maintenant », zoom, navigation et « Suivre le direct ». Lecture seule :
// cliquer un bloc le sélectionne (détail affiché par la page). Les fonctions pures sont exportées et testées.
import { h, replace } from './dom.js';
import { formatClock, parseApiDate } from './format.js';
import { SLOT_STATES, snapRange } from './ingest-schedule.js';
import { createLivePlayer } from './liveplayer.js';
import { liveStatusText } from './livepanel.js';
import { LOCALE } from './i18n.js';

/** Instant (ms) d'une date de l'API (sans fuseau : UTC, comme partout dans l'interface). */
const ms = (iso) => parseApiDate(iso).getTime();

const MIN = 60_000;
export const SPANS = [{ minutes: 30, label: '30 min' }, { minutes: 60, label: '1 h' }, { minutes: 120, label: '2 h' }, { minutes: 240, label: '4 h' },
  { minutes: 480, label: '8 h' }, { minutes: 1440, label: '24 h' }, { minutes: 4320, label: '3 j' }];
/** Zoom libre (molette avec Ctrl, boutons − / +, touches - / +) entre ZOOM_MIN et ZOOM_MAX minutes. */
export const ZOOM_MIN = 10;
export const ZOOM_MAX = 7 * 24 * 60;
export const ZOOM_STEP = 1.5;
export const FOLLOW_AT = 0.7;
export const MIN_WIDTH = 0.6;                // largeur minimale d'un bloc, en % de la plage                 // en suivi du direct, « maintenant » à 70 % de la largeur

/** Plage affichée [start, end[ en ms ; en suivi du direct, elle avance avec l'heure. */
export function timelineWindow({ now, span, follow, start }) {
  const s = follow || start == null ? now - span * MIN * FOLLOW_AT : start;
  return { start: s, end: s + span * MIN };
}

/** Pas des graduations selon le zoom (minutes). */
export const tickStep = (span) => (span <= 20 ? 2 : span <= 30 ? 5 : span <= 60 ? 10 : span <= 120 ? 15 : span <= 240 ? 30
  : span <= 480 ? 60 : span <= 1440 ? 120 : span <= 2880 ? 240 : span <= 5760 ? 360 : 720);

/** Zoom autour d'un instant (pointeur de la souris) : cet instant reste sous le pointeur. Retour : { span, start }. */
export function zoomAt(win, factor, anchor = (win.start + win.end) / 2) {
  const span = (win.end - win.start) / MIN;
  const next = Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, Math.round(span * factor)));
  const frac = (anchor - win.start) / (win.end - win.start);
  return { span: next, start: anchor - frac * next * MIN };
}

/** Graduations alignées sur l'heure locale : [{ t, pct, label }]. */
export function timelineTicks(win, span) {
  const step = tickStep(span) * MIN;
  const day = new Date(win.start);
  day.setHours(0, 0, 0, 0);
  const base = day.getTime();
  const out = [];
  for (let t = base + Math.ceil((win.start - base) / step) * step; t < win.end; t += step) {
    const d = new Date(t);
    const midnight = d.getHours() === 0 && d.getMinutes() === 0;
    out.push({ t, pct: ((t - win.start) / (win.end - win.start)) * 100, day: midnight,
      label: midnight && span > 240 ? d.toLocaleDateString(LOCALE, { weekday: 'short', day: 'numeric' })
        : `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}` });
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

/** Durée affichée par le zoom : « 45 min », « 2 h 30 », « 3 j ». */
export function spanText(span) {
  if (span < 60) return `${span} min`;
  if (span < 2 * 1440) { const hr = Math.floor(span / 60), m = span % 60; return m ? `${hr} h ${String(m).padStart(2, '0')}` : `${hr} h`; }
  const d = span / 1440;
  return `${Number.isInteger(d) ? d : d.toFixed(1).replace('.', ',')} j`;
}

const hhmm = (t) => new Date(t).toLocaleTimeString(LOCALE, { hour: '2-digit', minute: '2-digit' });
export const fullDay = (t) => new Date(t).toLocaleDateString(LOCALE, { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });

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
    stop: { disabled: !s.can_record || !(s.rec_armed || s.scheduled_title), hint: !s.can_record ? noRight
      : !(s.rec_armed || s.scheduled_title) ? 'Aucun enregistrement en cours.' : null },
    waiting: Boolean((s.rec_armed || s.scheduled_title) && s.state !== 'receiving'),
    scheduled: s.scheduled_title || null,
  };
}

/** Position d'un créneau planifié (marges comprises) en % de la plage, ou null. */
export function slotLayout(o, win) {
  return blockLayout({ started_at: o.record_from, ended_at: o.record_until }, win, 0);
}

/** Instant correspondant à une abscisse (px) dans une piste de largeur `width`. */
export const timeAt = (x, width, win) => win.start + (Math.min(Math.max(x, 0), width) / width) * (win.end - win.start);

/** Barre de défilement dans le temps : plage parcourable de SCROLL_DAYS jours avant et après « maintenant ». */
export const SCROLL_DAYS = 7;
const DAY = 24 * 60 * MIN;
/** Curseur de la barre (en %) pour la plage affichée ; la plage parcourable s'élargit si l'on va au-delà. */
export function scrollMetrics(win, t, days = SCROLL_DAYS) {
  const min = Math.min(t - days * DAY, win.start);
  const max = Math.max(t + days * DAY, win.end);
  return { min, max, left: ((win.start - min) / (max - min)) * 100, width: ((win.end - win.start) / (max - min)) * 100 };
}

/** Redimensionner un créneau par un bord : nouvelles bornes (ms), décalage arrondi à 5 min, 5 min au moins. */
export function resizeSlot(o, edge, delta, step = 5) {
  const q = step * MIN;
  const d = Math.round(delta / q) * q;
  let start = ms(o.start), end = ms(o.end);
  if (edge === 'start') start = Math.min(start + d, end - q);
  else end = Math.max(end + d, start + q);
  return { start, end };
}

/** Déplacer un créneau : décalage arrondi à 5 min (début et fin), source éventuellement changée. */
export function moveSlot(o, delta, sourceId, step = 5) {
  const q = step * MIN;
  const d = Math.round(delta / q) * q;
  return { start: ms(o.start) + d, end: ms(o.end) + d, source_id: sourceId || o.source_id };
}

export function ingestTimeline({ stateLabels, recordingLabels, onSelect, onWindow, onRec, onStop, onMenu, hasMenu = () => false, onSlot, onPlan, onResize,
  canResize = () => false, onMove, canMove = () => false, onSlotMenu, thumbUrl = () => null, previewUrl = () => null, liveUrl = () => null, now = () => Date.now() }) {
  let span = Number(sessionStorage.getItem('mam.ingest.span')) || 240;
  if (!(span >= ZOOM_MIN && span <= ZOOM_MAX)) span = 240;
  let follow = true;
  let start = null;
  let sources = [];
  let recordings = [];
  let slots = [];
  let selected = null;
  let dragging = null;          // glisser en cours sur une piste vide : la grille n'est pas redessinée
  const clock = h('span', { class: 'itl-clock mono', 'aria-hidden': 'true' });
  const dayLabel = h('span', { class: 'itl-day' });
  const grid = h('div', { class: 'itl-grid' });
  const win = () => timelineWindow({ now: now(), span, follow, start });

  const setWindow = (changes, { quiet = false } = {}) => {
    ({ span = span, follow = follow, start = start } = { span, follow, start, ...changes });
    sessionStorage.setItem('mam.ingest.span', String(span));
    closePreview();                               // action de l'utilisateur sur la plage : la grille change, l'aperçu se ferme
    draw();
    if (!quiet) onWindow?.(win());
  };
  const shift = (dir) => { const w = win(); setWindow({ follow: false, start: w.start + dir * (span * MIN) / 2 }); };
  const toolBtn = (label, attrs) => h('button', { type: 'button', class: 'btn btn-small', ...attrs }, label);
  // Zoom : autour de « maintenant » en suivi du direct, sinon autour du centre (ou du pointeur pour la molette).
  const zoomTo = (factorOrSpan, anchor, { quiet = false } = {}) => {
    const w = win();
    const factor = typeof factorOrSpan === 'object' ? factorOrSpan.span / span : factorOrSpan;
    const z = zoomAt(w, factor, follow ? now() : anchor ?? (w.start + w.end) / 2);
    setWindow({ span: z.span, start: z.start }, { quiet });
  };
  const zoomBtns = SPANS.map((s) => toolBtn(s.label, { 'data-key': `tl-zoom-${s.minutes}`, 'aria-label': `Afficher ${s.label}`,
    onclick: () => zoomTo({ span: s.minutes }) }));
  const zoomOut = toolBtn('−', { 'data-key': 'tl-zoom-out', 'aria-label': 'Dézoomer (plage plus large)', title: 'Dézoomer (−, ou Ctrl + molette)', onclick: () => zoomTo(ZOOM_STEP) });
  const zoomIn = toolBtn('+', { 'data-key': 'tl-zoom-in', 'aria-label': 'Zoomer (plage plus courte)', title: 'Zoomer (+, ou Ctrl + molette)', onclick: () => zoomTo(1 / ZOOM_STEP) });
  const zoomLabel = h('span', { class: 'itl-zoom-label mono', 'aria-live': 'polite' });
  const followBtn = toolBtn('Suivre le direct', { class: 'btn btn-small itl-follow', 'data-key': 'itl-follow',
    onclick: () => setWindow({ follow: !follow, start: win().start }) });
  const toolbar = h('div', { class: 'itl-toolbar', role: 'toolbar', 'aria-label': 'Affichage de la timeline' },
    toolBtn('‹', { 'aria-label': 'Plage précédente', 'data-key': 'tl-prev', onclick: () => shift(-1) }),
    dayLabel,
    toolBtn('›', { 'aria-label': 'Plage suivante', 'data-key': 'tl-next', onclick: () => shift(1) }),
    h('span', { class: 'itl-sep', 'aria-hidden': 'true' }),
    h('span', { class: 'help' }, 'Zoom'), zoomOut, zoomLabel, zoomIn, ...zoomBtns,
    h('span', { class: 'itl-spacer' }), followBtn, clock);
  const legend = h('ul', { class: 'itl-legend', 'aria-label': 'Légende' },
    ['receiving', 'finalizing', 'completed', 'failed'].map((k) => h('li', {}, h('span', { class: `itl-swatch itl-${k}`, 'aria-hidden': 'true' }), recordingLabels[k])),
    h('li', {}, h('span', { class: 'itl-swatch itl-slot-legend', 'aria-hidden': 'true' }), 'Créneau planifié'));
  // Barre de défilement dans le temps (souris : glisser le curseur ou cliquer la barre ; clavier : flèches, Page
  // précédente / suivante, Début = retour au direct) ; molette horizontale ou Maj + molette sur la grille.
  const thumb = h('div', { class: 'itl-hthumb', role: 'slider', tabindex: '0', 'aria-label': 'Défiler dans le temps', 'data-key': 'itl-hthumb' });
  const hdays = h('div', { class: 'itl-hdays', 'aria-hidden': 'true' });
  const hbar = h('div', { class: 'itl-hscroll', title: 'Glissez pour défiler dans le temps' }, hdays, thumb);
  const scrollTo = (startMs, quiet) => setWindow({ follow: false, start: startMs }, { quiet });
  hbar.addEventListener('pointerdown', (e) => {
    if (e.button !== 0) return;
    const rect = hbar.getBoundingClientRect();
    const m = scrollMetrics(win(), now());
    const range = m.max - m.min;
    const onThumb = e.target === thumb;
    const grab = onThumb ? e.clientX - thumb.getBoundingClientRect().left : thumb.getBoundingClientRect().width / 2;
    const toStart = (x) => m.min + ((x - rect.left - grab) / rect.width) * range;
    hbar.setPointerCapture?.(e.pointerId);
    hbar.classList.add('is-dragging');
    scrollTo(toStart(e.clientX), true);
    const move = (ev) => scrollTo(toStart(ev.clientX), true);
    const up = () => {
      hbar.removeEventListener('pointermove', move);
      hbar.removeEventListener('pointerup', up);
      hbar.removeEventListener('pointercancel', up);
      hbar.classList.remove('is-dragging');
      onWindow?.(win());
      thumb.focus();
    };
    hbar.addEventListener('pointermove', move);
    hbar.addEventListener('pointerup', up);
    hbar.addEventListener('pointercancel', up);
    e.preventDefault();
  });
  thumb.addEventListener('keydown', (e) => {
    const w = win();
    const steps = { ArrowLeft: -span * MIN / 4, ArrowRight: span * MIN / 4, PageUp: -span * MIN, PageDown: span * MIN };
    if (e.key === 'Home') { e.preventDefault(); setWindow({ follow: true, start: w.start }); return; }
    if (!(e.key in steps)) return;
    e.preventDefault();
    scrollTo(w.start + steps[e.key], false);
  });
  let wheelTimer = null;
  grid.addEventListener('wheel', (e) => {
    if (e.ctrlKey || e.metaKey) {                 // Ctrl + molette : zoom autour de l'instant sous le pointeur
      e.preventDefault();
      const track = grid.querySelector('.itl-track:not(.itl-ruler)') || grid.querySelector('.itl-track');
      const r = track?.getBoundingClientRect();
      const anchor = r ? timeAt(e.clientX - r.left, r.width, win()) : undefined;
      zoomTo(e.deltaY > 0 ? 1.15 : 1 / 1.15, anchor, { quiet: true });
      clearTimeout(wheelTimer);
      wheelTimer = setTimeout(() => onWindow?.(win()), 250);
      return;
    }
    const dx = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.shiftKey ? e.deltaY : 0;
    if (!dx) return;
    e.preventDefault();
    const width = grid.querySelector('.itl-track')?.getBoundingClientRect().width || 600;
    scrollTo(win().start + (dx / width) * span * MIN, true);
    clearTimeout(wheelTimer);
    wheelTimer = setTimeout(() => onWindow?.(win()), 250);
  });
  const drawScroll = (w, t) => {
    const m = scrollMetrics(w, t);
    at(thumb, { left: `${m.left}%`, width: `${Math.max(m.width, 1.5)}%` });
    thumb.setAttribute('aria-valuemin', String(Math.round(m.min / MIN)));
    thumb.setAttribute('aria-valuemax', String(Math.round(m.max / MIN)));
    thumb.setAttribute('aria-valuenow', String(Math.round(w.start / MIN)));
    thumb.setAttribute('aria-valuetext', `${fullDay(w.start)}, ${hhmm(w.start)} → ${hhmm(w.end)}`);
    const days = [];
    for (let d = new Date(m.min).setHours(24, 0, 0, 0); d < m.max; d = new Date(d).setDate(new Date(d).getDate() + 1)) {
      days.push(at(h('span', { class: `itl-hday${new Date(d).toDateString() === new Date(t).toDateString() ? ' is-today' : ''}` },
        new Date(d).toLocaleDateString(LOCALE, { weekday: 'short', day: 'numeric' })), { left: `${((d - m.min) / (m.max - m.min)) * 100}%` }));
    }
    const nowMark = at(h('span', { class: 'itl-hnow' }), { left: `${((t - m.min) / (m.max - m.min)) * 100}%` });
    replace(hdays, days, nowMark);
  };
  const node = h('div', { class: 'ingest-timeline' }, toolbar, h('div', { class: 'itl-scroll' }, grid), hbar, legend);
  node.addEventListener('keydown', (e) => {
    if (e.target.closest('input, select, textarea') || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.key === '+' || e.key === '=') { e.preventDefault(); zoomTo(1 / ZOOM_STEP); }
    else if (e.key === '-' || e.key === '_') { e.preventDefault(); zoomTo(ZOOM_STEP); }
  });

  // Glisser sur une ligne vide : choisit un créneau (arrondi à 5 min) puis ouvre le formulaire de planification.
  const startDrag = (e, s, track) => {
    if (e.button !== 0 || e.target.closest('button') || !s?.can_record || !onPlan) return;
    const rect = track.getBoundingClientRect();
    const w = win();
    const t0 = timeAt(e.clientX - rect.left, rect.width, w);
    const ghost = h('span', { class: 'itl-ghost', 'aria-hidden': 'true' }, h('span', { class: 'itl-block-time' }));
    track.append(ghost);
    dragging = { moved: false };
    track.setPointerCapture?.(e.pointerId);
    const move = (ev) => {
      const t1 = timeAt(ev.clientX - rect.left, rect.width, w);
      if (Math.abs(ev.clientX - e.clientX) > 4) dragging.moved = true;
      const r = snapRange(t0, t1);
      at(ghost, { left: `${((r.start - w.start) / (w.end - w.start)) * 100}%`, width: `${((r.end - r.start) / (w.end - w.start)) * 100}%` });
      ghost.firstChild.textContent = `${hhmm(r.start)} → ${hhmm(r.end)}`;
    };
    const up = (ev) => {
      track.removeEventListener('pointermove', move);
      track.removeEventListener('pointerup', up);
      track.removeEventListener('pointercancel', up);
      const moved = dragging?.moved && ev.type === 'pointerup';
      dragging = null;
      ghost.remove();
      if (moved) onPlan({ source_id: s.id, ...snapRange(t0, timeAt(ev.clientX - rect.left, rect.width, w)) });
      draw();
    };
    track.addEventListener('pointermove', move);
    track.addEventListener('pointerup', up);
    track.addEventListener('pointercancel', up);
    move(e);
    e.preventDefault();
  };

  // Bords d'un créneau modifiable : glisser à droite rallonge, à gauche raccourcit (bord droit ; inversement pour le
  // bord gauche). Début modifiable seulement avant le créneau ; fin modifiable tant qu'il n'est pas terminé.
  let swallowClick = false;
  const resizeHandles = (o) => {
    if (!onResize || !canResize(o)) return [];
    const edges = [o.state === 'planned' ? 'start' : null, ['planned', 'waiting', 'recording'].includes(o.state) ? 'end' : null].filter(Boolean);
    return edges.map((edge) => {
      const handle = h('span', { class: `itl-handle is-${edge}`, 'aria-hidden': 'true', title: edge === 'end' ? 'Glisser : modifier la fin' : 'Glisser : modifier le début' });
      handle.addEventListener('pointerdown', (e) => {
        if (e.button !== 0) return;
        e.stopPropagation();
        e.preventDefault();
        const slot = handle.parentElement;
        const track = slot.parentElement;
        const rect = track.getBoundingClientRect();
        const w = win();
        const perPx = (w.end - w.start) / rect.width;
        const pre = ms(o.start) - ms(o.record_from), post = ms(o.record_until) - ms(o.end);
        let next = { start: ms(o.start), end: ms(o.end) };
        dragging = { moved: false };
        handle.setPointerCapture?.(e.pointerId);
        slot.classList.add('is-resizing');
        const move = (ev) => {
          if (Math.abs(ev.clientX - e.clientX) > 3) dragging.moved = true;
          next = resizeSlot(o, edge, (ev.clientX - e.clientX) * perPx);
          const from = next.start - pre, until = next.end + post;
          at(slot, { left: `${((from - w.start) / (w.end - w.start)) * 100}%`, width: `${((until - from) / (w.end - w.start)) * 100}%`, right: '' });
          slot.querySelector('.itl-block-time').textContent = `${hhmm(next.start)} → ${hhmm(next.end)}`;
        };
        const up = () => {
          handle.removeEventListener('pointermove', move);
          handle.removeEventListener('pointerup', up);
          handle.removeEventListener('pointercancel', up);
          const changed = dragging?.moved && (next.start !== ms(o.start) || next.end !== ms(o.end));
          dragging = null;
          swallowClick = true;                 // le clic qui suit le relâchement n'ouvre pas le formulaire
          setTimeout(() => { swallowClick = false; }, 0);
          if (changed) onResize(o, next);
          else draw();
        };
        handle.addEventListener('pointermove', move);
        handle.addEventListener('pointerup', up);
        handle.addEventListener('pointercancel', up);
      });
      return handle;
    });
  };

  // Attraper un créneau (clic gauche maintenu) : le déplacer dans le temps ou vers une autre source. Un fantôme
  // montre la destination (heure, ligne) ; relâcher enregistre (l'API refuse un conflit), Échap annule.
  const startMove = (e, o) => {
    if (e.button !== 0 || e.target.closest('.itl-handle') || !onMove || !canMove(o)) return;
    const slot = e.currentTarget;
    const track = slot.parentElement;
    const rect = track.getBoundingClientRect();
    const w = win();
    const perPx = (w.end - w.start) / rect.width;
    const pre = ms(o.start) - ms(o.record_from), post = ms(o.record_until) - ms(o.end);
    let next = moveSlot(o, 0);
    let ghost = null;
    let target = null;
    let cancelled = false;
    dragging = { moved: false };
    slot.setPointerCapture?.(e.pointerId);
    const rowAt = (y) => [...grid.querySelectorAll('.itl-row[data-tl-source]')].find((r) => { const b = r.getBoundingClientRect(); return y >= b.top && y < b.bottom; });
    const place = (ev) => {
      if (!dragging.moved && Math.abs(ev.clientX - e.clientX) < 5 && Math.abs(ev.clientY - e.clientY) < 5) return;
      dragging.moved = true;
      slot.classList.add('is-moving');
      const row = rowAt(ev.clientY);
      const src = row && sources.find((x) => x.id === row.dataset.tlSource);
      const ok = Boolean(src?.can_record);
      next = moveSlot(o, (ev.clientX - e.clientX) * perPx, ok ? src.id : o.source_id);
      const dest = grid.querySelector(`.itl-row[data-tl-source="${next.source_id}"] .itl-track`);
      if (target !== dest) { target?.classList.remove('is-drop-target'); target = dest; target?.classList.add('is-drop-target'); }
      if (!ghost) ghost = h('span', { class: 'itl-ghost', 'aria-hidden': 'true' }, h('span', { class: 'itl-block-time' }));
      if (ghost.parentElement !== dest) dest.append(ghost);
      const from = next.start - pre, until = next.end + post;
      at(ghost, { left: `${((from - w.start) / (w.end - w.start)) * 100}%`, width: `${((until - from) / (w.end - w.start)) * 100}%` });
      const name = sources.find((x) => x.id === next.source_id)?.name || '';
      ghost.firstChild.textContent = `${hhmm(next.start)} → ${hhmm(next.end)}${next.source_id !== o.source_id ? ` · ${name}` : ''}${ok || !row ? '' : ' (source non permise)'}`;
    };
    const esc = (ev) => { if (ev.key === 'Escape') { cancelled = true; finish(); } };
    const finish = () => {
      slot.removeEventListener('pointermove', place);
      slot.removeEventListener('pointerup', finish);
      slot.removeEventListener('pointercancel', finish);
      document.removeEventListener('keydown', esc, true);
      const moved = dragging?.moved;
      dragging = null;
      ghost?.remove();
      target?.classList.remove('is-drop-target');
      slot.classList.remove('is-moving');
      if (!moved) return;                         // simple clic : le formulaire s'ouvre (click)
      swallowClick = true;
      setTimeout(() => { swallowClick = false; }, 0);
      if (!cancelled && (next.start !== ms(o.start) || next.source_id !== o.source_id)) onMove(o, next);
      else draw();
    };
    slot.addEventListener('pointermove', place);
    slot.addEventListener('pointerup', finish);
    slot.addEventListener('pointercancel', finish);
    document.addEventListener('keydown', esc, true);
  };

  // Aperçu d'un enregistrement (survol ou focus d'un bloc) : proxy lu en boucle sans son, sinon vignette.
  // Pendant un aperçu (survol ou focus d'un bloc), la grille n'est pas redessinée : le bloc sous la souris reste en
  // place et la vidéo n'est pas relancée. Le défilement et les données reçues entre-temps s'affichent à la fermeture.
  let preview = null;
  let pendingDraw = false;
  const closePreview = () => {
    if (!preview) return;
    preview.player?.destroy();
    preview.node.querySelector('video')?.removeAttribute('src');
    preview.node.remove();
    preview = null;
    for (const stray of document.querySelectorAll('.itl-preview')) stray.remove();   // jamais deux aperçus
    if (pendingDraw) { pendingDraw = false; draw(); }   // rattrape le défilement suspendu pendant l'aperçu
  };
  // Bloc actuel d'un enregistrement (la grille a pu être redessinée depuis le survol : l'ancien élément n'est plus
  // dans la page et sa position vaudrait 0, d'où un aperçu en haut à gauche).
  const blockFor = (id, el) => (el?.isConnected ? el : grid.querySelector(`[data-recording-block="${id}"]`));
  const placePreview = (node, el) => {
    const b = el.getBoundingClientRect();
    const pw = node.getBoundingClientRect().width, ph = node.getBoundingClientRect().height;
    at(node, { left: `${Math.max(8, Math.min(b.left + b.width / 2 - pw / 2, window.innerWidth - pw - 8)) + window.scrollX}px`,
      top: `${(b.top - ph - 8 > 8 ? b.top - ph - 8 : b.bottom + 8) + window.scrollY}px` });
  };
  // Enregistrement en cours : le proxy en direct (HLS fMP4, lecteur MSE commun) près du direct, sans son.
  const openLivePreview = (r, el) => {
    const url = liveUrl(r);
    const status = h('p', { class: 'itl-preview-status' }, url ? 'Proxy en direct : chargement…'
      : r.live_status === 'failed' ? 'Aperçu indisponible : le proxy en direct a échoué.' : 'Aperçu indisponible : proxy en direct désactivé ou pas encore prêt.');
    const video = url ? h('video', { muted: true, autoplay: true, playsinline: true }) : null;
    const node = h('div', { class: 'itl-preview is-live', role: 'tooltip' },
      video || h('div', { class: 'itl-preview-empty' }, '●'),
      h('p', {}, h('strong', { class: 'itl-live-tag' }, '● EN DIRECT'), ` ${r.title || r.source_name} — depuis ${hhmm(ms(r.started_at))}`), status);
    document.body.append(node);
    placePreview(node, el);
    let player = null;
    if (video) {
      video.muted = true;
      player = createLivePlayer({ video, playlistUrl: url, atLiveEdge: true, onStatus: (st) => { status.textContent = liveStatusText(st); } });
      video.play?.().catch(() => {});
    }
    preview = { id: r.id, node, player };
  };
  let opening = false;
  const openPreview = (r, el0) => {
    if (preview?.id === r.id || opening) return;
    opening = true;                    // la fermeture peut redessiner la grille (et rendre le focus) : pas de réentrée
    try { closePreview(); } finally { opening = false; }
    const el = blockFor(r.id, el0);
    const box = el?.getBoundingClientRect();
    if (!box || (box.width === 0 && box.height === 0)) return;     // bloc hors de la plage affichée : pas d'aperçu
    if (r.status === 'receiving') { openLivePreview(r, el); return; }
    const thumb = thumbUrl(r);
    const video = previewUrl(r);
    if (!thumb && !video) return;
    const media = video
      ? h('video', { src: video, poster: thumb || null, muted: true, autoplay: true, loop: true, playsinline: true, preload: 'metadata' })
      : h('img', { src: thumb, alt: '' });
    if (video) {
      media.muted = true;
      media.addEventListener('error', () => { if (thumb) media.replaceWith(h('img', { src: thumb, alt: '' })); else closePreview(); });
    } else media.addEventListener('error', closePreview);
    const node = h('div', { class: 'itl-preview', role: 'tooltip' }, media,
      h('p', {}, `${r.title || r.source_name} — ${hhmm(ms(r.started_at))}${r.duration_seconds ? ` · ${formatClock(r.duration_seconds)}` : ''}`));
    document.body.append(node);
    placePreview(node, el);
    preview = { id: r.id, node };
  };
  // Le bloc survolé est suivi par son identifiant : la grille redessinée toutes les 5 s remplace l'élément sous la
  // souris sans nouvel événement de survol.
  let hoverTimer = null;
  let hoveredId = null;
  grid.addEventListener('pointerover', (e) => {
    const id = e.target.closest?.('[data-recording-block]')?.dataset.recordingBlock || null;
    if (id === hoveredId) return;
    hoveredId = id;
    clearTimeout(hoverTimer);
    if (!id) { closePreview(); return; }
    hoverTimer = setTimeout(() => {
      const el = grid.querySelector(`[data-recording-block="${id}"]`);
      const r = recordings.find((x) => x.id === id);
      if (el && r && hoveredId === id) openPreview(r, el);
    }, 350);
  });
  grid.addEventListener('pointerleave', () => { hoveredId = null; clearTimeout(hoverTimer); closePreview(); });
  grid.addEventListener('focusin', (e) => {
    if (opening) return;
    // Aperçu au focus seulement pour la navigation au clavier (un clic donne aussi le focus au bloc).
    if (!e.target.matches?.(':focus-visible')) return;
    const el = e.target.closest?.('[data-recording-block]');
    const r = el && recordings.find((x) => x.id === el.dataset.recordingBlock);
    if (r) openPreview(r, el); else closePreview();
  });
  grid.addEventListener('focusout', (e) => { if (!grid.contains(e.relatedTarget)) closePreview(); });

  // Vignette dans le bloc (média créé) ; une vignette absente n'est redemandée qu'après une minute.
  const missingThumbs = new Map();
  const thumbImg = (r, pos) => {
    if (px(pos.width) < 90) return null;          // place pour la vignette et un peu de texte
    const url = thumbUrl(r);
    if (!url || Date.now() - (missingThumbs.get(r.asset_id) || 0) < 60_000) return null;
    const img = h('img', { class: 'itl-thumb', src: url, alt: '', loading: 'lazy', decoding: 'async', draggable: 'false' });
    img.addEventListener('error', () => { missingThumbs.set(r.asset_id, Date.now()); img.remove(); });
    return img;
  };

  // Largeur en pixels d'un bloc (pour choisir texte, vignette ou bloc étroit) : piste mesurée au dessin précédent.
  let trackPx = 0;
  const px = (pct) => (pct / 100) * (trackPx || 600);

  function draw() {
    if (dragging) return;
    if (preview) { pendingDraw = true; clock.textContent = new Date(now()).toLocaleTimeString(LOCALE); return; }
    trackPx = grid.querySelector('.itl-track')?.getBoundingClientRect().width || trackPx;
    const t = now();
    const w = win();
    const ticks = timelineTicks(w, span);
    const nowPct = ((t - w.start) / (w.end - w.start)) * 100;
    const nowVisible = nowPct >= 0 && nowPct <= 100;
    clock.textContent = new Date(t).toLocaleTimeString(LOCALE);
    dayLabel.textContent = fullDay((w.start + w.end) / 2);
    for (const b of zoomBtns) b.setAttribute('aria-pressed', String(b.dataset.key === `tl-zoom-${span}`));
    zoomLabel.textContent = spanText(span);
    zoomIn.disabled = span <= ZOOM_MIN;
    zoomOut.disabled = span >= ZOOM_MAX;
    followBtn.setAttribute('aria-pressed', String(follow));
    const lines = ticks.map((k) => at(h('span', { class: 'itl-gridline' }), { left: `${k.pct}%` }));
    // Ligne « maintenant » unique, sur toute la hauteur de la grille (toutes les sources), au-dessus des pistes.
    const nowLine = nowVisible ? at(h('span', { class: 'itl-now', 'aria-hidden': 'true' }),
      { left: `calc(var(--itl-label) + (100% - var(--itl-label)) * ${nowPct / 100})` }) : null;
    const head = h('div', { class: 'itl-row itl-head' }, h('div', { class: 'itl-label' }, 'Sources'),
      h('div', { class: 'itl-track itl-ruler', 'aria-hidden': 'true' }, ticks.map((k) => at(h('span', { class: `itl-tick${k.day ? ' is-day' : ''}` }, k.label), { left: `${k.pct}%` })),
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
        return at(h('button', { type: 'button', class: `itl-block itl-${r.status}${px(pos.width) < 24 ? ' is-narrow' : ''}${pos.cutStart ? ' cut-start' : ''}${pos.cutEnd ? ' cut-end' : ''}`,
          'data-key': `tl-rec-${r.id}`, 'data-recording-block': r.id,
          'aria-pressed': String(selected === r.id), title: `${row.name} — ${recordingLabels[r.status]} — ${time}`,
          'aria-label': `${row.name}, ${recordingLabels[r.status]}, ${time}`, onclick: () => { closePreview(); selected = r.id; draw(); onSelect?.(r); } },
        thumbImg(r, pos), h('span', { class: 'itl-block-text' },
          h('span', { class: 'itl-block-title' }, r.title || recordingLabels[r.status]), h('span', { class: 'itl-block-time' }, r.title ? `${recordingLabels[r.status]} · ${time}` : time))),
        { right: `${100 - pos.left - pos.width}%`, width: `${pos.width}%` });   // ancré à droite : un bloc étroit (padding) déborde vers la gauche, jamais au-delà de sa fin
      });
      const slotEls = slots.filter((o) => o.source_id === row.key).map((o) => {
        const pos = slotLayout(o, w);
        if (!pos) return null;
        const time = `${hhmm(ms(o.start))} → ${hhmm(ms(o.end))}`;
        const label = `${o.title}, ${SLOT_STATES[o.state] || o.state}, ${time}${o.repeat !== 'none' ? ', répété' : ''}`;
        return at(h('button', { type: 'button', class: `itl-slot itl-slot-${o.state}${px(pos.width) < 24 ? ' is-narrow' : ''}`,
          'data-key': `tl-slot-${o.schedule_id}-${o.start}`, 'data-slot': o.schedule_id, title: label, 'aria-label': `Planifié : ${label}`,
          onclick: () => { if (!swallowClick) onSlot?.(o); },
          oncontextmenu: (e) => { e.preventDefault(); onSlotMenu?.(o, { x: e.clientX, y: e.clientY }, e.currentTarget); },
          onkeydown: (e) => {
            if (e.key === 'ContextMenu' || (e.key === 'F10' && e.shiftKey)) {
              e.preventDefault();
              const r = e.currentTarget.getBoundingClientRect();
              onSlotMenu?.(o, { x: r.left + 12, y: r.bottom }, e.currentTarget);
            }
          },
          onpointerdown: (e) => startMove(e, o) },
        h('span', { class: 'itl-block-title' }, o.repeat !== 'none' ? `↻ ${o.title}` : o.title),
        h('span', { class: 'itl-block-time' }, `${time} · ${SLOT_STATES[o.state] || o.state}`),
        ...resizeHandles(o)), { left: `${pos.left}%`, width: `${pos.width}%` });
      });
      const ctl = recControls(s);
      const stateText = !s ? 'Source supprimée' : ctl?.waiting ? (ctl.scheduled ? `Planifié « ${ctl.scheduled} » · en attente du flux` : 'REC armé · en attente du flux')
        : ctl?.scheduled && s.state === 'receiving' ? `Planifié « ${ctl.scheduled} »` : stateLabels[s.state]?.[0] || s.state;
      const timer = current ? h('span', { class: 'itl-timer mono' }, `● ${formatClock((t - ms(current.started_at)) / 1000)}`) : null;
      const recBtn = (kind, label, c, action) => h('button', { type: 'button', class: `itl-btn itl-btn-${kind}`, 'data-key': `${kind}-${s.id}`,
        disabled: c.disabled, title: c.hint || null, 'aria-label': `${label} — ${s.name}${c.hint ? ` (${c.hint})` : ''}`, onclick: () => action?.(s) }, label);
      return h('div', { class: 'itl-row', 'data-tl-source': row.key },
        h('div', { class: 'itl-label' },
          h('div', { class: 'itl-name' }, h('span', { class: `itl-dot is-${s ? s.state : 'deleted'}${ctl?.waiting ? ' is-armed' : ''}`, 'aria-hidden': 'true' }),
            h('strong', {}, row.name), h('span', { class: 'itl-sub' }, stateText),
            s && hasMenu(s) ? h('button', { type: 'button', class: 'itl-more', 'data-key': `menu-${s.id}`, 'aria-haspopup': 'menu', title: 'Actions', 'aria-label': `Actions pour la source « ${s.name} »`, onclick: (e) => onMenu?.(s, e.currentTarget) }, '⋯') : null),
          ctl ? h('div', { class: 'itl-rec' }, recBtn('rec', '● REC', ctl.rec, onRec), recBtn('stop', '■ STOP', ctl.stop, onStop), timer)
            : timer ? h('div', { class: 'itl-rec' }, timer) : null),
        (() => {
          const planning = Boolean(s?.can_record && onPlan);
          const track = h('div', { class: `itl-track${planning ? ' can-plan' : ''}`, title: planning ? 'Glissez sur la ligne pour planifier un enregistrement' : null },
            lines, nowVisible ? at(h('span', { class: 'itl-past' }), { width: `${nowPct}%` }) : null, slotEls, blocks);
          track.addEventListener('pointerdown', (e) => startDrag(e, s, track));
          return track;
        })());
    });
    const focused = grid.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    replace(grid, head, rows.length ? rows : h('p', { class: 'itl-empty help' }, 'Aucune source.'), nowLine);
    drawScroll(w, t);
    if (focused) grid.querySelector(`[data-key="${focused}"]`)?.focus({ preventScroll: true });
  }

  // Défilement : l'horloge chaque seconde, la grille toutes les 5 s (assez pour une ligne « maintenant » fluide).
  let n = 0;
  const timer = setInterval(() => {
    if (document.hidden) return;
    n += 1;
    if (n % 5 === 0) {
      draw();
      if (follow) onWindow?.(win());
    } else clock.textContent = new Date(now()).toLocaleTimeString(LOCALE);
  }, 1000);

  return {
    node,
    setData(nextSources, nextRecordings, nextSlots = slots) { sources = nextSources; recordings = nextRecordings; slots = nextSlots; draw(); },
    select(id) { selected = id; draw(); },
    window: win,
    destroy() { clearInterval(timer); clearTimeout(wheelTimer); clearTimeout(hoverTimer); closePreview(); },
  };
}
