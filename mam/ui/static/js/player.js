// Lecteur vidéo pour opérateurs : timecode SMPTE (HH:MM:SS:II) et raccourcis de montage usuels.
//   Espace / K : lecture-pause · J / L : −5 s / +5 s · ← / → : image précédente / suivante (pause)
//   Maj + ← / → : −1 s / +1 s · Début / Fin · M : son · ↑ / ↓ : volume ±5 %
//   Avec une timeline à marqueurs (fiche média, mam/ui/static/js/markers.js) : I / O : point d'entrée / de sortie,
//   en lecture comme à l'arrêt ; Maj + I / Maj + O : aller au point ; F : plein écran. Le lecteur a alors sa propre
//   barre de contrôle (lecture, timeline à marqueurs, timecode, son, plein écran) à la place des contrôles natifs.
// La cadence vient des métadonnées ffprobe (r_frame_rate) ; absente (média indexé avant cette version) :
// 25 i/s, signalé comme supposé. Fonctions pures exportées pour les tests.
import { h } from './dom.js';
import { icon } from './icons.js';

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

/** Action d'une touche : { type: 'toggle' | 'seek' | 'frame' | 'start' | 'end' | 'mute' | 'volume' | 'mark' | 'goto' | 'fullscreen', value }
 *  ou null. */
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
    case 'ArrowUp': return { type: 'volume', value: 0.05 };
    case 'ArrowDown': return { type: 'volume', value: -0.05 };
    case 'f': case 'F': return { type: 'fullscreen' };
    case 'i': case 'I': return shift ? { type: 'goto', value: 'in' } : { type: 'mark', value: 'in' };
    case 'o': case 'O': return shift ? { type: 'goto', value: 'out' } : { type: 'mark', value: 'out' };
    default: return null;
  }
}

/** Volume après un pas (borné 0–1, arrondi au pas de 5 %). */
export function stepVolume(volume, delta) {
  return Math.min(1, Math.max(0, Math.round(((Number(volume) || 0) + delta) * 20) / 20));
}

/** Icône du son : coupé, faible (< 50 %) ou normal. */
export function volumeIcon(volume, muted) {
  if (muted || !(volume > 0)) return 'muted';
  return volume < 0.5 ? 'volume-low' : 'volume';
}

const VOLUME_KEY = 'mam.player.volume';
const savedVolume = () => {
  try { const v = Number(localStorage.getItem(VOLUME_KEY)); return localStorage.getItem(VOLUME_KEY) != null && v >= 0 && v <= 1 ? v : null; } catch { return null; }
};

const TYPING = new Set(['INPUT', 'TEXTAREA', 'SELECT']);
const ACTIVATING = new Set(['BUTTON', 'A', 'SUMMARY']);

/**
 * Ajoute au lecteur un affichage du timecode et les raccourcis clavier. `scope` : 'page' (touches actives
 * partout hors saisie : fiche média) ou 'container' (seulement quand le focus est dans `container`).
 * `markers` : timeline à marqueurs (markerTimeline) : le lecteur prend sa propre barre de contrôle (la vidéo doit être
 * sans `controls`), dont la barre de lecture est la timeline ; active I / O, Maj + I / O et F (plein écran).
 * Renvoie { bar, destroy }.
 */
export function attachPlayer(video, { fps = null, container = null, scope = 'container', duration = null, markers = null } = {}) {
  const rate = fps || 25;
  const tc = h('span', { class: 'tc', title: fps ? `Timecode (${String(fps).replace('.', ',')} i/s)` : 'Timecode (25 i/s supposé)' }, formatTimecode(0, rate));
  const dur = h('span', { class: 'tc tc-dur', title: 'Durée' }, formatTimecode(duration || 0, rate));
  const help = h('span', { class: 'player-help' }, h('kbd', {}, 'K'), ' lecture', h('kbd', {}, 'J'), h('kbd', {}, 'L'), ' ±5 s',
    h('kbd', {}, '←'), h('kbd', {}, '→'), ' image', markers ? [h('kbd', {}, 'I'), h('kbd', {}, 'O'), ' points', h('kbd', {}, 'F'), ' plein écran'] : null,
    h('kbd', {}, '?'), ' tous les raccourcis');
  const assumed = fps ? null : h('span', { class: 'help' }, 'cadence inconnue : 25 i/s supposé');
  const ctl = markers ? playerControls(video, markers, tc, dur) : null;
  const bar = ctl ? h('div', { class: 'player-bar has-controls' }, ctl.node, h('div', { class: 'player-under' }, help, assumed))
    : h('div', { class: 'player-bar' }, tc, dur, help, assumed);
  const update = () => { tc.textContent = formatTimecode(video.currentTime, rate); };
  video.addEventListener('timeupdate', update);
  video.addEventListener('seeked', update);
  const showDuration = () => { if (Number.isFinite(video.duration)) dur.textContent = formatTimecode(video.duration, rate); };
  video.addEventListener('loadedmetadata', () => { showDuration(); update(); });
  video.addEventListener('durationchange', showDuration);    // proxy en cours de création (MSE) : la durée grandit
  const onKey = (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey || !video.isConnected) return;
    const t = e.target;
    const action = playerKeyAction(e.key, e.shiftKey);
    const marking = action && (action.type === 'mark' || action.type === 'goto');
    if (!action || ((marking || action.type === 'fullscreen') && !markers)) return;
    // Champs de saisie : ignorés, sauf I / O dans un champ timecode des points (data-mark-keys) — un timecode ne
    // contient pas de lettre, la touche pose donc le point au lieu d'être tapée.
    if (t && (TYPING.has(t.tagName) || t.isContentEditable) && !(marking && t.dataset?.markKeys !== undefined)) return;
    if (scope === 'container' && !(container && container.contains(t))) return;
    if (document.querySelector('dialog[open]')) return;
    if (action.type === 'toggle' && t && ACTIVATING.has(t.tagName) && t !== video) return;   // Espace active le bouton
    if (action.type === 'volume') {                  // ↑ / ↓ : la page défile, sauf pointeur ou focus sur le lecteur
      const box = video.closest('.player') || video.parentElement;
      if (!box || !(box.matches(':hover') || box.contains(t))) return;
    }
    e.preventDefault();
    const end = Number.isFinite(video.duration) ? video.duration : Infinity;
    switch (action.type) {
      case 'toggle': if (video.paused) video.play().catch(() => {}); else video.pause(); break;
      case 'seek': video.currentTime = Math.min(end, Math.max(0, video.currentTime + action.value)); break;
      case 'frame': video.pause(); video.currentTime = Math.min(end, Math.max(0, video.currentTime + action.value / rate)); break;
      case 'start': video.currentTime = 0; break;
      case 'end': if (Number.isFinite(end)) video.currentTime = end; break;
      case 'mute': video.muted = !video.muted; break;
      case 'volume': {
        const from = video.muted ? 0 : video.volume;
        video.volume = stepVolume(from, action.value);
        video.muted = video.volume === 0;
        ctl?.showVolume();
        break;
      }
      case 'mark': markers.mark(action.value); break;
      case 'goto': markers.goto(action.value); break;
      case 'fullscreen': ctl?.fullscreen(); break;
      default: break;
    }
    update();
  };
  document.addEventListener('keydown', onKey);
  return { bar, markers, destroy: () => { document.removeEventListener('keydown', onKey); markers?.destroy(); ctl?.destroy(); } };
}

/** Plein écran du lecteur entier (vidéo + barre : les drapeaux restent visibles), ou sortie. */
function toggleFullscreen(video) {
  const target = video.closest('.player') || video.parentElement;
  if (document.fullscreenElement) return document.exitFullscreen?.();
  return target?.requestFullscreen?.().catch(() => {});
}

/** Barre de contrôle intégrée : lecture/pause, timeline à marqueurs (barre de lecture), timecode / durée, son, plein
 *  écran. Clic sur l'image : lecture/pause ; double clic : plein écran. */
function playerControls(video, markers, tc, dur) {
  const btn = (label, name, onclick) => h('button', { type: 'button', class: 'pc-btn', 'aria-label': label, title: label, onclick }, icon(name, { size: 18 }));
  const setIcon = (b, name, label) => { b.textContent = ''; b.append(icon(name, { size: 18 })); b.setAttribute('aria-label', label); b.title = label; };
  const play = btn('Lecture (K)', 'play', () => { if (video.paused) video.play().catch(() => {}); else video.pause(); });
  // Son : bouton couper/rétablir et curseur de volume qui se déplie au survol ou au focus (comme les lecteurs web
  // usuels) ; le remplissage du curseur suit le volume, la valeur est retenue d'une fiche à l'autre (localStorage).
  const mute = btn('Couper le son (M)', 'volume', () => {
    if (video.muted && video.volume === 0) video.volume = lastVolume || 1;
    video.muted = !video.muted;
  });
  const saved = savedVolume();
  if (saved != null) { video.volume = saved; video.muted = saved === 0; }
  let lastVolume = video.volume || 1;
  const volume = h('input', { type: 'range', class: 'pc-volume', min: '0', max: '1', step: '0.05', value: String(video.volume ?? 1),
    'aria-label': 'Volume' });
  volume.addEventListener('input', () => { video.volume = Number(volume.value); video.muted = video.volume === 0; });
  const level = h('span', { class: 'pc-level', 'aria-hidden': 'true' });
  const sound = h('span', { class: 'pc-sound' }, mute, h('span', { class: 'pc-volume-wrap' }, volume), level);
  let flash = null;
  const showVolume = () => {                          // ↑ / ↓ : déplie le curseur un instant
    sound.classList.add('is-open');
    clearTimeout(flash);
    flash = setTimeout(() => sound.classList.remove('is-open'), 1200);
  };
  const full = btn('Plein écran (F)', 'fullscreen', () => toggleFullscreen(video));
  const syncPlay = () => setIcon(play, video.paused ? 'play' : 'pause', video.paused ? 'Lecture (K)' : 'Pause (K)');
  const syncSound = () => {
    const v = video.muted ? 0 : video.volume;
    setIcon(mute, volumeIcon(video.volume, video.muted), v === 0 ? 'Rétablir le son (M)' : 'Couper le son (M)');
    volume.value = String(v);
    volume.style.setProperty('--fill', `${Math.round(v * 100)}%`);
    volume.setAttribute('aria-valuetext', `${Math.round(v * 100)} %`);
    level.textContent = `${Math.round(v * 100)} %`;
    if (video.volume > 0) lastVolume = video.volume;
    try { localStorage.setItem(VOLUME_KEY, String(v)); } catch { /* stockage indisponible */ }
  };
  const syncFull = () => {
    const on = Boolean(document.fullscreenElement && document.fullscreenElement.contains(video));
    setIcon(full, on ? 'fullscreen-exit' : 'fullscreen', on ? 'Quitter le plein écran (F)' : 'Plein écran (F)');
  };
  video.addEventListener('play', syncPlay);
  video.addEventListener('pause', syncPlay);
  video.addEventListener('volumechange', syncSound);
  document.addEventListener('fullscreenchange', syncFull);
  const onClick = () => { if (video.paused) video.play().catch(() => {}); else video.pause(); };
  const onDbl = (e) => { e.preventDefault(); toggleFullscreen(video); };
  video.addEventListener('click', onClick);
  video.addEventListener('dblclick', onDbl);
  syncPlay();
  syncSound();
  const node = h('div', { class: 'player-controls', role: 'group', 'aria-label': 'Contrôles du lecteur' },
    play, h('div', { class: 'pc-timeline' }, markers.node), h('span', { class: 'pc-time' }, tc, h('span', { class: 'pc-sep', 'aria-hidden': 'true' }, '/'), dur),
    sound, full);
  return {
    node,
    fullscreen: () => toggleFullscreen(video),
    showVolume,
    destroy() { clearTimeout(flash); document.removeEventListener('fullscreenchange', syncFull); },
  };
}
