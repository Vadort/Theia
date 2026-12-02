// Panneau de lecture du proxy en cours de création : vidéo, état (direct, retard, terminé, attente),
// « Revenir au direct ». Partagé par la page Ingest et la fiche média. Les droits sont vérifiés par l'API
// (liste et segments servis seulement à qui peut lire le dossier).
import { h } from './dom.js';
import { createLivePlayer } from './liveplayer.js';
import { mediaToken } from './store.js';

/** Texte d'état affiché sous le lecteur (exporté pour les tests). */
export function liveStatusText(st) {
  switch (st.state) {
    case 'loading': return 'Chargement du proxy en direct…';
    case 'live': return `En direct${st.latency != null ? ` · retard d’environ ${Math.max(1, Math.round(st.latency))} s` : ''} · proxy provisoire H.264, en cours de création`;
    case 'ended': return 'Réception terminée : proxy provisoire complet. Le proxy définitif remplacera cet aperçu dès qu’il sera prêt.';
    case 'replaced': return 'Proxy définitif prêt : l’aperçu en direct est terminé (ce qui est déjà chargé reste lisible). Ouvrez le média pour le lire en entier.';
    case 'waiting': return `En attente des premiers segments… (${st.message || 'rien de publié pour l’instant'})`;
    case 'unsupported': return st.message || 'Ce navigateur ne sait pas lire le proxy en direct.';
    default: return `Lecture interrompue : ${st.message || 'erreur inconnue'}.`;
  }
}

/**
 * `playlistPath(token)` : URL de la liste (défaut : proxy en direct de l'enregistrement `recordingId`) ; `type` :
 * type MSE (vidéo seule pour l'aperçu MXL) ; `statusText(st)` : textes d'état propres à l'usage.
 */
export function livePanel({ api, recordingId, title, atLiveEdge = true, onClose = null, playlistPath = null, type = undefined,
  statusText = liveStatusText, label = 'Proxy en direct' }) {
  const video = h('video', { controls: true, playsinline: true, muted: true, 'aria-label': `${label} de « ${title} »` });
  video.muted = true;                    // lecture automatique autorisée par les navigateurs si muette
  const status = h('p', { class: 'help live-status', role: 'status', 'aria-live': 'polite' }, 'Préparation du lecteur…');
  const goLive = h('button', { type: 'button', class: 'btn btn-small', hidden: true }, 'Revenir au direct');
  const close = onClose ? h('button', { type: 'button', class: 'btn btn-small', onclick: () => onClose() }, 'Fermer le lecteur') : null;
  const node = h('div', { class: 'live-panel', 'data-live': recordingId },
    h('div', { class: 'preview has-media' }, video), status, h('div', { class: 'actions' }, goLive, close));
  let player = null;
  let destroyed = false;
  let lastState = null;
  mediaToken(api).then((token) => {
    if (destroyed) return;
    const url = playlistPath ? playlistPath(token)
      : `/ingest/recordings/${encodeURIComponent(recordingId)}/live/index.m3u8?access=${encodeURIComponent(token)}`;
    player = createLivePlayer({ video, playlistUrl: url, atLiveEdge, type, onStatus: (st) => {
      status.textContent = statusText(st);
      status.dataset.state = st.state;
      goLive.hidden = !(st.state === 'live' && st.latency != null && st.latency > 12);
      if (st.state !== lastState) { node.dataset.state = st.state; lastState = st.state; }
    } });
    goLive.onclick = () => player.goLive();
  }, (err) => { status.textContent = `Lecture impossible : ${err.message}`; node.dataset.state = 'error'; });
  return { node, destroy() { destroyed = true; player?.destroy(); } };
}
