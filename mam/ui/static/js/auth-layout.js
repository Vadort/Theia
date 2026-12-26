// Mise en page des écrans hors session (connexion, configuration initiale, mot de passe imposé) : le décor de Theia à
// gauche, le formulaire à droite. Toujours noir, quel que soit le thème. Dessins : img/*.png, animés par app.css.
import { h } from './dom.js';

export const PRODUCT_NAME = 'Theia';

/** Écran complet. `content` : éléments du formulaire (sous le titre et le chapeau). */
export function authLayout({ heading, lead = null, content = [] }) {
  // Décor purement visuel : Theia tourne autour de la planète.
  const sky = h('div', { class: 'auth-sky', 'aria-hidden': 'true' }, h('span', { class: 'auth-orbit' }), h('span', { class: 'auth-planet' }),
    h('span', { class: 'auth-turn' }, h('span', { class: 'auth-moon' })));
  return h('div', { class: 'auth' }, sky,
    h('section', { class: 'auth-panel', 'aria-labelledby': 'page-title' },
      h('div', { class: 'auth-card' },
        h('span', { class: 'auth-name', translate: 'no' }, PRODUCT_NAME),
        h('h1', { id: 'page-title', tabindex: '-1' }, heading),
        lead ? h('p', { class: 'auth-lead' }, lead) : null,
        ...content)));
}
