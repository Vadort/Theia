// Colonne « Média » des enregistrements (Ingest et MXL) : deux icônes, lire et ouvrir la fiche ; lecteur flottant du média.
import { errorState, h, loadingState, replace } from './dom.js';
import { icon } from './icons.js';
import { miniPlayer } from './miniplayer.js';
import { mediaToken } from './store.js';
import { previewNode, previewSettles, previewState } from './views/asset.js';

/** Icône « Lire ». `attrs` : data-key, aria-pressed, onclick. */
export const playIcon = (attrs) => h('button', { type: 'button', class: 'btn btn-square', title: 'Lire', 'aria-label': 'Lire', ...attrs },
  icon('play', { size: 16 }));

/** Icône « Ouvrir le média » (sa fiche). */
export const openIcon = (assetId, attrs = {}) => h('a', { class: 'btn btn-square', href: `#/assets/${assetId}`, title: 'Ouvrir le média',
  'aria-label': 'Ouvrir le média', ...attrs }, icon('go', { size: 16 }));

/** Ouvre le lecteur de la fiche dans `host` (proxy définitif dès qu'il est prêt, sinon proxy provisoire ou état expliqué).
 *  Renvoie { destroy } : à appeler avant d'ouvrir un autre lecteur ou de quitter la page. */
export function assetPlayer({ api, signal, host, assetId, title, onClose }) {
  const body = h('div', { 'aria-live': 'polite' }, loadingState('Chargement du média…'));
  let node = null;
  let key = null;
  let poll = null;
  let closed = false;
  const section = miniPlayer({ host, title, body, onClose,
    link: h('a', { class: 'mini-link', href: `#/assets/${assetId}` }, 'Ouvrir le média') });
  const draw = async () => {
    if (closed) return;
    let asset, token = null, tokenError = null;
    try {
      asset = await api.asset(assetId, signal);
      try { token = await mediaToken(api); } catch (err) { tokenError = err; }
    } catch (err) {
      if (closed || err.name === 'AbortError' || signal.aborted) return;
      node?.destroy?.(); node = null; key = null;
      replace(body, errorState(err, { onRetry: draw, what: 'le média' }));
      return;
    }
    if (closed) return;
    const st = previewState(asset);
    const k = JSON.stringify([st, Boolean(tokenError)]);
    if (k !== key) {                    // même état : lecteur conservé (la vidéo n'est pas relancée)
      node?.destroy?.();
      key = k;
      node = previewNode(asset, token, tokenError, false, () => { key = null; draw(); }, api, { scope: 'container', container: section });
      replace(body, node);
    }
    if (previewSettles(st)) poll = setTimeout(draw, 5000);   // proxy définitif en préparation : relu jusqu'à prêt
  };
  draw().then(() => { if (!closed) section.querySelector('video, button')?.focus(); });
  return { destroy: () => { closed = true; clearTimeout(poll); node?.destroy?.(); } };
}
