// Forme d'onde (crêtes audio) du lecteur de la fiche média, au-dessus de la barre de lecture.
//   Données : dérivé « waveform » de l'API (GET /assets/{id}/waveform) — crêtes en dBFS par canal et par tranche de
//   `bucket` secondes, mesurées par FFmpeg sur le son du proxy (celui qu'on entend). Échelle en dB (comme un
//   crête-mètre) : de `FLOOR_DB` (ligne centrale) à 0 dBFS (bord). Stéréo : gauche au-dessus de l'axe, droite dessous.
//   Clic ou glisser sur la forme d'onde : déplacement de la lecture (le clavier passe par la barre de lecture).
import { h } from './dom.js';
import { snapToFrame } from './markers.js';

export const FLOOR_DB = -60;

/** Hauteur relative (0 à 1) d'une crête en dBFS, sur l'échelle FLOOR_DB → 0 dB. */
export const dbHeight = (db, floor = FLOOR_DB) => (Number.isFinite(db) ? Math.min(1, Math.max(0, (db - floor) / -floor)) : 0);

/** Colonnes à dessiner pour une largeur en pixels : crête maximale de chaque canal sur la durée couverte par la
 *  colonne (aucun pic perdu au dézoom). Renvoie un tableau par canal (au plus 2 : gauche, droite), valeurs 0 à 1. */
export function waveformColumns(data, width, duration) {
  const cols = Math.max(0, Math.floor(width));
  const peaks = (data?.peaks || []).slice(0, 2);
  const total = duration > 0 ? duration : (data?.duration || 0);
  const bucket = data?.bucket > 0 ? data.bucket : 0.1;
  if (!cols || !peaks.length || !(total > 0)) return [];
  return peaks.map((ch) => {
    const out = new Array(cols).fill(0);
    for (let c = 0; c < cols; c += 1) {
      const from = Math.floor(((c / cols) * total) / bucket);
      const to = Math.max(from + 1, Math.ceil((((c + 1) / cols) * total) / bucket));
      let max = -Infinity;
      for (let i = from; i < to && i < ch.length; i += 1) if (ch[i] > max) max = ch[i];
      out[c] = dbHeight(max);
    }
    return out;
  });
}

/** Libellé d'état de la forme d'onde selon le dérivé de l'asset (null : rien à dire). */
export function waveformNote(derivative, data) {
  if (data && !data.channels) return 'Pas de piste son';
  if (!derivative) return null;
  if (derivative.status === 'pending' || derivative.status === 'processing') return 'Forme d’onde en préparation…';
  if (derivative.status === 'failed') return 'Forme d’onde indisponible';
  return null;
}

/** Couloir de la forme d'onde, synchronisé avec `video` (partie lue en couleur). `load(url)` charge les données. */
export function waveformLane(video, { fps = 25, duration = null } = {}) {
  const canvas = h('canvas', { class: 'wf-canvas', 'aria-hidden': 'true' });
  const note = h('span', { class: 'wf-note', hidden: true });
  const node = h('div', { class: 'wf', hidden: true }, canvas, note);
  let data = null;
  let cols = [];
  let colsWidth = 0;
  let raf = null;
  const total = () => (Number.isFinite(video.duration) && video.duration > 0 ? video.duration : duration || data?.duration || 0);

  const paint = () => {
    raf = null;
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    if (!data || !width || !height) return;
    const dpr = window.devicePixelRatio || 1;
    if (canvas.width !== Math.round(width * dpr) || canvas.height !== Math.round(height * dpr)) {
      canvas.width = Math.round(width * dpr);
      canvas.height = Math.round(height * dpr);
    }
    if (colsWidth !== width) { cols = waveformColumns(data, width, total()); colsWidth = width; }
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);
    const css = getComputedStyle(node);
    const played = css.getPropertyValue('--wf-played').trim() || '#ff8a3d';
    const rest = css.getPropertyValue('--wf-rest').trim() || '#7d8691';
    const axis = css.getPropertyValue('--wf-axis').trim() || 'rgba(127,127,127,.35)';
    const d = total();
    const playedX = d > 0 ? Math.round(((video.currentTime || 0) / d) * width) : 0;
    const mid = height / 2;
    const [top, bottom = top] = cols;               // mono : symétrique
    for (let x = 0; x < width && x < top.length; x += 1) {
      const up = Math.max(top[x] * (mid - 1), 0.5);
      const down = Math.max(bottom[x] * (mid - 1), 0.5);
      ctx.fillStyle = x < playedX ? played : rest;
      ctx.fillRect(x, mid - up, 1, up + down);
    }
    ctx.fillStyle = axis;
    ctx.fillRect(0, Math.round(mid), width, 1);
  };
  const draw = () => { if (raf == null) raf = requestAnimationFrame(paint); };

  const seek = (clientX) => {
    const d = total();
    if (!(d > 0)) return;
    const r = canvas.getBoundingClientRect();
    video.currentTime = snapToFrame(Math.min(1, Math.max(0, (clientX - r.left) / Math.max(1, r.width))) * d, fps, d);
  };
  canvas.addEventListener('pointerdown', (e) => {
    if (e.button !== 0 || !data?.channels) return;
    e.preventDefault();
    canvas.setPointerCapture(e.pointerId);
    seek(e.clientX);
    const move = (ev) => seek(ev.clientX);
    const up = () => {
      canvas.removeEventListener('pointermove', move); canvas.removeEventListener('pointerup', up); canvas.removeEventListener('pointercancel', up);
    };
    canvas.addEventListener('pointermove', move);
    canvas.addEventListener('pointerup', up);
    canvas.addEventListener('pointercancel', up);
  });

  const events = ['timeupdate', 'seeked', 'durationchange', 'loadedmetadata'];
  for (const ev of events) video.addEventListener(ev, draw);
  const onPlay = () => { const loop = () => { paint(); if (!video.paused) raf = requestAnimationFrame(loop); }; cancelAnimationFrame(raf); raf = requestAnimationFrame(loop); };
  video.addEventListener('play', onPlay);
  const resize = typeof ResizeObserver === 'function' ? new ResizeObserver(() => { colsWidth = 0; draw(); }) : null;
  resize?.observe(canvas);

  const showNote = (text) => {
    note.textContent = text || '';
    note.hidden = !text;
    canvas.hidden = !data?.channels;
    node.hidden = !text && !data?.channels;
    node.classList.toggle('has-data', Boolean(data?.channels));
  };

  let loading = null;
  return {
    node,
    /** État du dérivé (fiche relue) : charge la forme d'onde quand elle devient prête, une seule fois. */
    update(derivative, url) {
      if (data) return;
      if (derivative?.status !== 'ready' || !url) { showNote(waveformNote(derivative, null)); return; }
      if (loading) return;
      loading = fetch(url, { credentials: 'same-origin' })
        .then((r) => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); })
        .then((json) => { data = json; colsWidth = 0; showNote(waveformNote(derivative, json)); draw(); })
        .catch(() => { loading = null; showNote('Forme d’onde indisponible'); });
    },
    destroy() {
      for (const ev of events) video.removeEventListener(ev, draw);
      video.removeEventListener('play', onPlay);
      resize?.disconnect();
      cancelAnimationFrame(raf);
    },
  };
}
