// Timeline à marqueurs du lecteur (fiche média), dans l'esprit des moniteurs source des logiciels de montage :
// barre fine (épaissie au survol), pastille de position, partie chargée, bulle du timecode visé, drapeaux IN et OUT déplaçables, plage IN→OUT surlignée, subclips existants affichés sous la barre.
// Les points sont des débuts d'image (calés sur la cadence). Chaque changement émet « player-marks » sur la vidéo
// (bubbles) : { tcIn, tcOut } en secondes, ou null. Fonctions pures exportées pour les tests.
import { h } from './dom.js';
import { formatTimecode } from './player.js';

/** Début de l'image qui contient `t` (secondes), borné à [0, end]. */
export function snapToFrame(t, fps = 25, end = Infinity) {
  const rate = fps || 25;
  const v = Math.floor(Math.max(0, Number(t) || 0) * rate + 1e-6) / rate;
  return Number.isFinite(end) ? Math.min(v, end) : v;
}

/** Position en % d'un instant sur une durée (bornée 0–100). */
export const percent = (t, duration) => (duration > 0 ? Math.min(100, Math.max(0, (t / duration) * 100)) : 0);

/** Fin de la plage déjà chargée qui contient `t` (TimeRanges ou liste de [début, fin]), sinon `t`. */
export function bufferedEnd(ranges, t) {
  const n = ranges ? (typeof ranges.length === 'number' ? ranges.length : 0) : 0;
  for (let i = 0; i < n; i += 1) {
    const [a, b] = Array.isArray(ranges[i]) ? ranges[i] : [ranges.start(i), ranges.end(i)];
    if (t >= a - 0.25 && t <= b) return b;
  }
  return t;
}

/** Place un élément sur une barre (left/width en %) par le CSSOM : la CSP (style-src 'self') refuse l'attribut style. */
export function placeSpan(el, startPct, widthPct) {
  el.style.left = `${startPct}%`;
  el.style.width = `${widthPct}%`;
  return el;
}

const FLAG = (cls) => h('span', { class: `tl-flag-icon ${cls}`, 'aria-hidden': 'true' });

export function markerTimeline(video, { fps = 25, duration = null } = {}) {
  const rate = fps || 25;
  let tcIn = null;
  let tcOut = null;
  let clips = [];
  let marks = [];
  let raf = null;
  let stopAt = null;
  const total = () => (Number.isFinite(video.duration) && video.duration > 0 ? video.duration : duration || 0);

  const buffered = h('div', { class: 'tl-buffered' });
  const hoverFill = h('div', { class: 'tl-hoverfill', hidden: true });
  const played = h('div', { class: 'tl-played' });
  const tip = h('div', { class: 'tl-tip', hidden: true, 'aria-hidden': 'true' });
  const range = h('div', { class: 'tl-range', hidden: true });
  const head = h('div', { class: 'tl-head', 'aria-hidden': 'true' });
  const flag = (which) => h('button', { type: 'button', class: `tl-flag tl-flag-${which}`, hidden: true, tabindex: '-1',
    title: which === 'in' ? 'Point d’entrée (IN) : glisser pour ajuster' : 'Point de sortie (OUT) : glisser pour ajuster',
    'aria-label': which === 'in' ? 'Point d’entrée' : 'Point de sortie' }, FLAG(which), h('span', { class: 'tl-flag-label' }, which.toUpperCase()));
  const flagIn = flag('in');
  const flagOut = flag('out');
  const track = h('div', { class: 'tl-track', role: 'slider', tabindex: '-1', 'aria-label': 'Position de lecture',
    'aria-valuemin': '0', 'aria-valuenow': '0', 'aria-valuetext': formatTimecode(0, rate) }, buffered, hoverFill, range, played, head, tip);
  const lane = h('div', { class: 'tl-clips', 'aria-hidden': 'true' });
  const markLane = h('div', { class: 'tl-marks', hidden: true, role: 'group', 'aria-label': 'Marqueurs des workflows' });
  const node = h('div', { class: 'timeline' }, h('div', { class: 'tl-flags' }, flagIn, flagOut), track, lane, markLane);

  const emit = () => video.dispatchEvent(new CustomEvent('player-marks', { bubbles: true, detail: { tcIn, tcOut } }));

  const draw = () => {
    const d = total();
    const now = video.currentTime || 0;
    played.style.width = `${percent(now, d)}%`;
    buffered.style.width = `${percent(bufferedEnd(video.buffered, now), d)}%`;
    head.style.left = `${percent(now, d)}%`;
    track.setAttribute('aria-valuemax', String(Math.round(d)));
    track.setAttribute('aria-valuenow', String(Math.round(now)));
    track.setAttribute('aria-valuetext', formatTimecode(now, rate));
    flagIn.hidden = tcIn == null;
    flagOut.hidden = tcOut == null;
    if (tcIn != null) flagIn.style.left = `${percent(tcIn, d)}%`;
    if (tcOut != null) flagOut.style.left = `${percent(tcOut, d)}%`;
    const a = tcIn ?? 0;
    const b = tcOut ?? d;
    range.hidden = (tcIn == null && tcOut == null) || b <= a;
    range.classList.toggle('is-invalid', tcIn != null && tcOut != null && tcOut <= tcIn);
    range.style.left = `${percent(a, d)}%`;
    range.style.width = `${Math.max(0, percent(b, d) - percent(a, d))}%`;
  };

  const drawClips = () => {
    const d = total();
    while (lane.firstChild) lane.firstChild.remove();
    for (const c of clips) {
      lane.append(placeSpan(h('span', { class: 'tl-clip', title: `${c.title} : ${formatTimecode(c.tc_in, rate)} → ${formatTimecode(c.tc_out, rate)}` }),
        percent(c.tc_in, d), Math.max(0.4, percent(c.tc_out, d) - percent(c.tc_in, d))));
    }
  };

  // Marqueurs des workflows : repère cliquable (aller à l'instant), largeur = durée du défaut s'il en a une.
  const drawMarks = () => {
    const d = total();
    while (markLane.firstChild) markLane.firstChild.remove();
    markLane.hidden = !marks.length;
    for (const m of marks) {
      const label = `${m.label} — ${formatTimecode(m.tc, rate)}`;
      const el = h('button', { type: 'button', class: `tl-mark kind-${m.kind}`, title: label, 'aria-label': label,
        onclick: () => { video.pause(); video.currentTime = Math.min(m.tc, d || m.tc); } });
      markLane.append(placeSpan(el, percent(m.tc, d), m.duration ? Math.max(0.3, percent(m.tc + m.duration, d) - percent(m.tc, d)) : 0.3));
    }
  };

  const timeAt = (clientX) => {
    const r = track.getBoundingClientRect();
    return snapToFrame(((clientX - r.left) / Math.max(1, r.width)) * total(), rate, total());
  };

  // Survol : bulle du timecode visé et remplissage clair jusqu'au pointeur (comme les lecteurs web usuels).
  const hover = (clientX) => {
    const d = total();
    if (!(d > 0)) return;
    const t = timeAt(clientX);
    const r = track.getBoundingClientRect();
    tip.textContent = formatTimecode(t, rate);
    tip.hidden = false;
    hoverFill.hidden = false;
    hoverFill.style.width = `${percent(t, d)}%`;
    // Bulle gardée dans la barre : centrée sur le pointeur, bornée aux deux extrémités.
    const half = (tip.offsetWidth || 80) / 2;
    tip.style.left = `${Math.min(Math.max(clientX - r.left, half), Math.max(half, r.width - half))}px`;
  };
  const unhover = () => { if (!node.classList.contains('is-scrubbing')) { tip.hidden = true; hoverFill.hidden = true; } };
  track.addEventListener('pointermove', (e) => hover(e.clientX));
  track.addEventListener('pointerleave', unhover);

  // Clic ou glissé sur la barre : déplacement de la tête de lecture (image par image).
  track.addEventListener('pointerdown', (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    track.setPointerCapture(e.pointerId);
    node.classList.add('is-scrubbing');
    video.currentTime = timeAt(e.clientX);
    const move = (ev) => { video.currentTime = timeAt(ev.clientX); };
    const up = () => {
      node.classList.remove('is-scrubbing');
      track.removeEventListener('pointermove', move); track.removeEventListener('pointerup', up); track.removeEventListener('pointercancel', up);
      if (!track.matches(':hover')) unhover();
    };
    track.addEventListener('pointermove', move);
    track.addEventListener('pointerup', up);
    track.addEventListener('pointercancel', up);
  });

  // Glissé d'un drapeau : ajuste le point, l'image suit (comme le « trim » d'un moniteur source).
  for (const [el, which] of [[flagIn, 'in'], [flagOut, 'out']]) {
    el.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      el.setPointerCapture(e.pointerId);
      el.classList.add('is-dragging');
      video.pause();
      const move = (ev) => {
        const t = timeAt(ev.clientX);
        if (which === 'in') tcIn = t; else tcOut = t;
        video.currentTime = t;
        draw();
      };
      const up = () => {
        el.classList.remove('is-dragging');
        el.removeEventListener('pointermove', move);
        el.removeEventListener('pointerup', up);
        el.removeEventListener('pointercancel', up);
        emit();
      };
      el.addEventListener('pointermove', move);
      el.addEventListener('pointerup', up);
      el.addEventListener('pointercancel', up);
    });
  }

  // Lecture IN→OUT : arrêt précis sur la dernière image du segment (OUT exclu), suivi image par image.
  const tick = () => {
    draw();
    if (stopAt != null && video.currentTime >= stopAt - 0.5 / rate) {
      video.pause();
      video.currentTime = Math.max(0, stopAt - 1 / rate);
      stopAt = null;
    }
    raf = video.paused ? null : requestAnimationFrame(tick);
  };
  const onPlay = () => { if (!raf) raf = requestAnimationFrame(tick); };
  const onPause = () => { stopAt = null; draw(); };
  video.addEventListener('play', onPlay);
  video.addEventListener('pause', onPause);
  for (const ev of ['timeupdate', 'seeked', 'loadedmetadata', 'durationchange', 'progress']) video.addEventListener(ev, draw);
  video.addEventListener('loadedmetadata', drawClips);
  video.addEventListener('durationchange', drawClips);
  video.addEventListener('loadedmetadata', drawMarks);
  video.addEventListener('durationchange', drawMarks);

  const api = {
    node,
    /** Pose un point à l'image affichée (lecture ou pause). */
    mark(which) {
      const t = snapToFrame(video.currentTime, rate, total() || Infinity);
      if (which === 'in') tcIn = t; else tcOut = t;
      const el = which === 'in' ? flagIn : flagOut;
      el.classList.remove('is-new');
      void el.offsetWidth;                         // relance l'animation de confirmation
      el.classList.add('is-new');
      draw();
      emit();
      return t;
    },
    goto(which) {
      const t = which === 'in' ? tcIn : tcOut;
      if (t == null) return false;
      video.pause();
      video.currentTime = t;
      return true;
    },
    /** Points fixés depuis l'extérieur (saisie, subclip à modifier) : pas d'événement émis. */
    set(a, b) { tcIn = a; tcOut = b; draw(); },
    clear() { tcIn = null; tcOut = null; draw(); emit(); },
    get: () => ({ tcIn, tcOut }),
    /** Lit [a, b[ puis s'arrête sur la dernière image du segment. */
    playRange(a, b) {
      video.currentTime = a;
      stopAt = b;
      video.play().catch(() => {});
    },
    setClips(list) { clips = list || []; drawClips(); },
    /** Marqueurs posés par les workflows : [{ tc, duration, kind, label }]. */
    setMarks(list) { marks = list || []; drawMarks(); },
    /** Aller à un instant (liste des marqueurs de la fiche). */
    seek(t) { video.pause(); video.currentTime = Math.max(0, Math.min(t, total() || t)); },
    destroy() { if (raf) cancelAnimationFrame(raf); video.removeEventListener('play', onPlay); video.removeEventListener('pause', onPause); },
  };
  draw();
  return api;
}
