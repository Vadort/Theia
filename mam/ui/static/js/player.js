// Lecteur vidéo pour opérateurs : timecode SMPTE (HH:MM:SS:II) et raccourcis de montage usuels.
//   Espace / K : lecture-pause · J / L : −5 s / +5 s · ← / → : image précédente / suivante (pause)
//   Maj + ← / → : −1 s / +1 s · Début / Fin · M : son · I / O : point d'entrée / de sortie (événement
//   « player-mark » sur la vidéo, utilisé par les subclips de la fiche média)
// La cadence vient des métadonnées ffprobe (r_frame_rate) ; absente (média indexé avant cette version) :
// 25 i/s, signalé comme supposé. Fonctions pures exportées pour les tests.
import { h } from './dom.js';

const BROADCAST = [23.976, 24, 25, 29.97, 30, 48, 50, 59.94, 60];

/** Cadence (images/s) de la première piste vidéo, ou null. Accepte « 30000/1001 », « 25/1 », un nombre. */
export function parseFps(meta) {
  const video = (meta && Array.isArray(meta.streams) ? meta.streams : []).find((s) => s.codec_type === 'video');
  const raw = video && (video.r_frame_rate || video.avg_frame_rate);
  if (!raw) return null;
  let fps;
  if (typeof raw === 'number') fps = raw;
  else {
    const [n, d] = String(raw).split('/').map(Number);
    fps = d ? n / d : n;
  }
  if (!Number.isFinite(fps) || fps <= 0 || fps > 240) return null;
  const near = BROADCAST.find((b) => Math.abs(b - fps) < 0.01);
  return near || Math.round(fps * 1000) / 1000;
}

/** Timecode SMPTE sans saut d'images (HH:MM:SS:II), base entière de la cadence (29,97 → 30). */
export function formatTimecode(seconds, fps = 25) {
  const base = Math.max(1, Math.round(fps || 25));
  const total = Math.max(0, Math.floor((Number(seconds) || 0) * (fps || 25) + 1e-6));
  const frames = total % base;
  const s = Math.floor(total / base);
  const pad = (n) => String(n).padStart(2, '0');
  return `${pad(Math.floor(s / 3600))}:${pad(Math.floor((s % 3600) / 60))}:${pad(s % 60)}:${pad(frames)}`;
}

/** Action d'une touche : { type: 'toggle' | 'seek' | 'frame' | 'start' | 'end' | 'mute' | 'mark', value } ou null. */
export function playerKeyAction(key, shift = false) {
  switch (key) {
    case ' ': case 'k': case 'K': return { type: 'toggle' };
    case 'j': case 'J': return { type: 'seek', value: -5 };
    case 'l': case 'L': return { type: 'seek', value: 5 };
    case 'ArrowLeft': return shift ? { type: 'seek', value: -1 } : { type: 'frame', value: -1 };
    case 'ArrowRight': return shift ? { type: 'seek', value: 1 } : { type: 'frame', value: 1 };
    case 'Home': return { type: 'start' };
    case 'End': return { type: 'end' };
    case 'm': case 'M': return { type: 'mute' };
    case 'i': case 'I': return { type: 'mark', value: 'in' };
    case 'o': case 'O': return { type: 'mark', value: 'out' };
    default: return null;
  }
}

const TYPING = new Set(['INPUT', 'TEXTAREA', 'SELECT']);
const ACTIVATING = new Set(['BUTTON', 'A', 'SUMMARY']);

/**
 * Ajoute au lecteur un affichage du timecode et les raccourcis clavier. `scope` : 'page' (touches actives
 * partout hors saisie : fiche média) ou 'container' (seulement quand le focus est dans `container`).
 * Renvoie { bar, destroy }.
 */
export function attachPlayer(video, { fps = null, container = null, scope = 'container', duration = null } = {}) {
  const rate = fps || 25;
  const tc = h('span', { class: 'tc', title: fps ? `Timecode (${String(fps).replace('.', ',')} i/s)` : 'Timecode (25 i/s supposé)' }, formatTimecode(0, rate));
  const dur = h('span', { class: 'tc tc-dur', title: 'Durée' }, formatTimecode(duration || 0, rate));
  const bar = h('div', { class: 'player-bar' }, tc, dur,
    h('span', { class: 'player-help' }, h('kbd', {}, 'K'), ' lecture', h('kbd', {}, 'J'), h('kbd', {}, 'L'), ' ±5 s',
      h('kbd', {}, '←'), h('kbd', {}, '→'), ' image', h('kbd', {}, '?'), ' tous les raccourcis'),
    fps ? null : h('span', { class: 'help' }, 'cadence inconnue : 25 i/s supposé'));
  const update = () => { tc.textContent = formatTimecode(video.currentTime, rate); };
  video.addEventListener('timeupdate', update);
  video.addEventListener('seeked', update);
  const showDuration = () => { if (Number.isFinite(video.duration)) dur.textContent = formatTimecode(video.duration, rate); };
  video.addEventListener('loadedmetadata', () => { showDuration(); update(); });
  video.addEventListener('durationchange', showDuration);    // proxy en cours de création (MSE) : la durée grandit
  const onKey = (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey || !video.isConnected) return;
    const t = e.target;
    if (t && (TYPING.has(t.tagName) || t.isContentEditable)) return;
    if (scope === 'container' && !(container && container.contains(t))) return;
    if (document.querySelector('dialog[open]')) return;
    const action = playerKeyAction(e.key, e.shiftKey);
    if (!action) return;
    if (action.type === 'toggle' && t && ACTIVATING.has(t.tagName) && t !== video) return;   // Espace active le bouton
    e.preventDefault();
    const end = Number.isFinite(video.duration) ? video.duration : Infinity;
    switch (action.type) {
      case 'toggle': if (video.paused) video.play().catch(() => {}); else video.pause(); break;
      case 'seek': video.currentTime = Math.min(end, Math.max(0, video.currentTime + action.value)); break;
      case 'frame': video.pause(); video.currentTime = Math.min(end, Math.max(0, video.currentTime + action.value / rate)); break;
      case 'start': video.currentTime = 0; break;
      case 'end': if (Number.isFinite(end)) video.currentTime = end; break;
      case 'mute': video.muted = !video.muted; break;
      case 'mark': video.dispatchEvent(new CustomEvent('player-mark', { bubbles: true, detail: { which: action.value, time: video.currentTime } })); break;
      default: break;
    }
    update();
  };
  document.addEventListener('keydown', onKey);
  return { bar, destroy: () => document.removeEventListener('keydown', onKey) };
}
