// Mise en page des écrans hors session (connexion, configuration initiale, mot de passe imposé) : le décor de Theia à
// gauche, le formulaire à droite. Toujours sombre, quel que soit le thème. Décor : auth-sky.js.
import { animateSky } from './auth-sky.js';
import { h } from './dom.js';
import { logo } from './icons.js';

export const PRODUCT_NAME = 'Theia';

/** Écran complet. `content` : éléments du formulaire (sous le titre et le chapeau). */
export function authLayout({ heading, lead = null, content = [] }) {
  // Décor purement visuel : Theia tourne autour de la planète. Les deux disques servent quand l'animation est impossible.
  const sky = h('div', { class: 'auth-sky', 'aria-hidden': 'true' }, h('span', { class: 'auth-planet' }), h('span', { class: 'auth-moon' }));
  animateSky(sky);
  return h('div', { class: 'auth' }, sky,
    h('section', { class: 'auth-panel', 'aria-labelledby': 'page-title' },
      h('div', { class: 'auth-card' },
        h('div', { class: 'auth-brand' }, logo({ size: 44 }), h('span', { class: 'auth-name' }, PRODUCT_NAME)),
        h('h1', { id: 'page-title', tabindex: '-1' }, heading),
        lead ? h('p', { class: 'auth-lead' }, lead) : null,
        ...content)));
}
