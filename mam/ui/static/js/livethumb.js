// Image d'un flux en cours de réception : première image du dernier segment publié du proxy en direct, dessinée par le
// navigateur (init.mp4 + un segment = un petit MP4 complet). Rien n'est encodé ni enregistré par le serveur. Un seul flux lu
// à la fois, au plus une fois toutes les REFRESH_MS par flux, et rien quand la page est cachée.
import { h } from './dom.js';
import { mediaToken } from './store.js';

export const REFRESH_MS = 20000;
const DECODE_MS = 8000;

/** Dernier segment à lire, ou -1 : rien de publié, image encore récente ou segment déjà affiché. Fonction pure, testée. */
export function thumbSegment(rec, last, now) {
  const n = rec.live_segments || 0;
  if (rec.live_status !== 'live' || !n) return -1;
  if (last && (now - last.at < REFRESH_MS || last.index === n - 1)) return -1;
  return n - 1;
}

/** Dessine dans `canvas` la première image d'un MP4 (Blob). */
function draw(blob, canvas) {
  return new Promise((resolve, reject) => {
    const video = document.createElement('video');
    const url = URL.createObjectURL(blob);
    const done = (err) => {
      clearTimeout(timer);
      video.onloadeddata = video.onerror = null;
      video.removeAttribute('src');
      video.load();
      URL.revokeObjectURL(url);
      if (err) reject(err); else resolve();
    };
    const timer = setTimeout(() => done(new Error('image trop longue à décoder')), DECODE_MS);
    video.muted = true;
    video.playsInline = true;
    video.preload = 'auto';
    video.onerror = () => done(new Error('segment illisible'));
    video.onloadeddata = () => {
      canvas.width = 256;
      canvas.height = Math.max(1, Math.round((256 * video.videoHeight) / (video.videoWidth || 1)));
      canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
      done();
    };
    video.src = url;
  });
}

/** Images des flux : `node(rec)` rend toujours le même élément (gardé d'une actualisation à l'autre) ; `update(recs)`
 *  rafraîchit celles qui en ont besoin et oublie les flux terminés. */
export function liveThumbs({ api, signal }) {
  const items = new Map();             // id → { canvas, last, init }
  let running = false;
  const item = (id) => {
    if (!items.has(id)) items.set(id, { canvas: h('canvas', { width: '256', height: '144', 'aria-hidden': 'true' }), last: null, init: null });
    return items.get(id);
  };
  async function part(id, name, token) {
    const r = await fetch(`/ingest/recordings/${encodeURIComponent(id)}/live/${name}?access=${encodeURIComponent(token)}`, { signal });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    return r.blob();
  }
  return {
    node: (rec) => item(rec.id).canvas,
    async update(recs) {
      const ids = new Set(recs.map((r) => r.id));
      for (const id of items.keys()) if (!ids.has(id)) items.delete(id);
      if (running || document.hidden) return;
      running = true;
      try {
        for (const rec of recs) {
          const it = item(rec.id);
          const index = thumbSegment(rec, it.last, Date.now());
          if (index < 0 || signal.aborted) continue;
          it.last = { at: Date.now(), index };          // noté avant la lecture : un échec attend aussi le tour suivant
          try {
            const token = await mediaToken(api);
            it.init ||= await part(rec.id, 'init.mp4', token);
            const seg = await part(rec.id, `seg_${String(index).padStart(5, '0')}.m4s`, token);
            await draw(new Blob([it.init, seg], { type: 'video/mp4' }), it.canvas);
          } catch { /* pas d'image cette fois : la précédente reste affichée */ }
        }
      } finally { running = false; }
    },
  };
}
