// Droits effectifs d'un compte et leur origine (accès direct, groupe, hérité d'un dossier parent), d'après
// GET /users/{id}/access ou GET /auth/me/access. Les règles sont appliquées par l'API ; cet écran les explique.
import { h, stateBox } from './dom.js';
import { ROLE_LABELS } from './format.js';

export const LEVEL_LABELS = { forbidden: 'Interdit', read_only: 'Lecture seule', modify: 'Modification' };
export const RULE_TEXT = {
  admin: 'administrateur : tous les droits partout',
  single: 'une seule source',
  union: 'sources cumulées : la plus permissive s’applique',
  direct_forbidden: 'Interdit attribué à la personne : prime sur ses groupes',
};
// Rappel des règles d'héritage (identique à la documentation de l'API).
export const RULES_HELP = [
  'Une personne cumule ses accès directs et ceux de ses groupes ; le plus permissif s’applique, jamais davantage.',
  'Pour chaque source, l’accès attribué le plus proche du dossier s’applique (sur le dossier, sinon sur un dossier parent).',
  '« Interdit » attribué directement à une personne prime sur ses groupes ; « Interdit » attribué à un groupe annule seulement ce que ce groupe donnait.',
  'Un groupe ne rend jamais administrateur global.',
];

/** Origine lisible d'un accès : « Groupe Rédaction : Modification, hérité de Actualités ». Fonction pure (testée). */
export function sourceText(src) {
  const who = src.kind === 'group' ? `Groupe ${src.group_name || '?'}` : 'Accès direct';
  const where = src.inherited ? `, hérité de « ${src.granted_on_name || '?'} »` : '';
  return `${who} : ${ROLE_LABELS[src.role] || src.role}${where}`;
}

/** Tableau des droits effectifs (un dossier par ligne). */
export function accessTable(data, { caption = 'Dossiers accessibles' } = {}) {
  if (data.is_admin) {
    return h('p', { class: 'notice' }, 'Administrateur : tous les droits sur tous les dossiers (les groupes et accès attribués ne changent rien).');
  }
  if (!data.folders.length) {
    return stateBox({ kind: 'empty', title: 'Aucun accès', message: 'Aucun dossier n’est accessible : ni accès direct, ni accès par un groupe.' });
  }
  return h('div', { class: 'table-wrap' }, h('table', { class: 'access-table' },
    h('caption', {}, caption),
    h('thead', {}, h('tr', {}, ['Dossier', 'Accès', 'D’où il vient'].map((c) => h('th', { scope: 'col' }, c)))),
    h('tbody', {}, data.folders.map((f) => h('tr', {},
      h('th', { scope: 'row' }, f.folder_path.join(' › ')),
      h('td', {}, h('span', { class: `badge badge-access badge-${f.level}` }, f.role && !['none', 'reader', 'editor'].includes(f.role) ? ROLE_LABELS[f.role] : LEVEL_LABELS[f.level])),
      h('td', {}, h('ul', { class: 'plain-list' }, f.sources.map((s) => h('li', {}, sourceText(s)))),
        f.rule === 'single' ? null : h('p', { class: 'help' }, RULE_TEXT[f.rule] || f.rule)))))));
}

/** Groupes du compte, en pastilles. */
export function groupChips(groups) {
  if (!groups?.length) return h('span', { class: 'help' }, 'Aucun groupe');
  return h('ul', { class: 'tag-list', 'aria-label': 'Groupes' }, groups.map((g) => h('li', { class: 'tag' }, g.name)));
}
