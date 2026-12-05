// Mise en page des écrans hors session (connexion, configuration initiale, mot de passe imposé) : un panneau centré,
// sobre — logo, nom du produit, formulaire. Le titre de la page (h1#page-title) est le premier titre du panneau.
import { h } from './dom.js';
import { logo } from './icons.js';

export const PRODUCT_NAME = 'Theia';
export const TAGLINE = 'Media Asset Management';

/** Écran hors session. `content` : éléments du formulaire (sous le titre et le chapeau). */
export function authLayout({ heading, lead = null, content = [] }) {
  return h('div', { class: 'auth' },
    h('section', { class: 'auth-panel', 'aria-labelledby': 'page-title' },
      h('div', { class: 'auth-brand' }, logo({ size: 28 }),
        h('span', { class: 'auth-name' }, PRODUCT_NAME), h('span', { class: 'auth-tagline' }, TAGLINE)),
      h('div', { class: 'auth-card' },
        h('h1', { id: 'page-title', tabindex: '-1' }, heading),
        lead ? h('p', { class: 'auth-lead' }, lead) : null,
        ...content)));
}
