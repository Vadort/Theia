// Mise en page des écrans hors session (connexion, configuration initiale, mot de passe imposé) : volet d'identité
// Theia et volet du formulaire. Le titre de la page (h1#page-title) reste le premier titre du volet formulaire.
import { h } from './dom.js';
import { icon, logo } from './icons.js';

export const PRODUCT_NAME = 'Theia';
export const TAGLINE = 'Gestion des médias pour la production audiovisuelle.';
// Ce que fait réellement l'application (pas de promesse au-delà des fonctions disponibles).
export const HIGHLIGHTS = [
  ['search', 'Rechercher, visionner et classer les médias, avec leurs informations de production.'],
  ['ingest', 'Recevoir des flux SRT et indexer sur place les stockages SMB ou NFS.'],
  ['lock', 'Accès par dossier et par groupe, vérifiés à chaque requête.'],
];

/** Écran en deux volets. `content` : éléments du volet formulaire (sous le titre et le chapeau). */
export function authLayout({ heading, lead = null, content = [] }) {
  return h('div', { class: 'auth' },
    h('section', { class: 'auth-hero', 'aria-label': `Présentation de ${PRODUCT_NAME}` },
      // Décor : Theia, la protoplanète dont l'impact avec la Terre a formé la Lune (purement visuel).
      h('div', { class: 'auth-sky', 'aria-hidden': 'true' }, h('span', { class: 'auth-planet' }), h('span', { class: 'auth-moon' })),
      h('div', { class: 'auth-brand' }, logo({ size: 56 }), h('span', { class: 'auth-name' }, PRODUCT_NAME)),
      h('p', { class: 'auth-tagline' }, TAGLINE),
      h('ul', { class: 'auth-points' }, HIGHLIGHTS.map(([name, text]) => h('li', {}, icon(name, { size: 20 }), h('span', {}, text)))),
      h('p', { class: 'auth-foot' }, `${PRODUCT_NAME} — Media Asset Management`)),
    h('section', { class: 'auth-panel', 'aria-labelledby': 'page-title' },
      h('div', { class: 'auth-card' },
        h('h1', { id: 'page-title', tabindex: '-1' }, heading),
        lead ? h('p', { class: 'auth-lead' }, lead) : null,
        ...content)));
}
