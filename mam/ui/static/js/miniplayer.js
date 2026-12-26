// Lecteur flottant (pages Ingest et MXL) : petite fenêtre en bas à droite, visible quand la page défile ; agrandie ou réduite d'un
// clic, fermée par le bouton ou Échap. Un seul à la fois.
import { h, replace } from './dom.js';
import { icon } from './icons.js';

let large = false;                     // taille gardée d'une vidéo à l'autre

/** Ouvre le lecteur dans `host`. `onClose` : appelé par le bouton et par Échap. Renvoie la section, à passer au lecteur (raccourcis). */
export function miniPlayer({ host, title, body, link = null, onClose }) {
  const size = h('button', { type: 'button', class: 'mini-btn', onclick: () => { large = !large; apply(); } });
  const close = h('button', { type: 'button', class: 'mini-btn', 'aria-label': 'Fermer le lecteur', title: 'Fermer le lecteur', onclick: () => onClose() }, icon('close'));
  const node = h('section', { class: 'mini-player', 'aria-labelledby': 'h-viewer' },
    h('div', { class: 'mini-head' }, h('h2', { id: 'h-viewer', title }, title), link, size, close), body);
  function apply() {
    const text = large ? 'Réduire le lecteur' : 'Agrandir le lecteur';
    node.classList.toggle('mini-large', large);
    size.setAttribute('aria-label', text);
    size.title = text;
    replace(size, icon(large ? 'reduce' : 'expand'));
  }
  node.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || document.fullscreenElement) return;
    e.stopPropagation();
    onClose();
  });
  apply();
  replace(host, node);
  return node;
}
