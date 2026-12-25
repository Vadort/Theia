// Fiche média : onglet « Antenne », passages lus dans les journaux du playout (mam/airlog.py).
import { h } from './dom.js';
import { formatDate } from './format.js';
import { airTime } from './stats.js';

const STATUS = { aired: ['badge-ready', 'diffusé'], partial: ['badge-pending', 'interrompu'], failed: ['badge-failed', 'raté'] };

/** Contenu de l'onglet, ou null si le média n'est jamais passé à l'antenne. */
export function airSection(data) {
  if (!data?.items.length) return null;
  return h('div', {},
    data.count ? h('p', {}, `${data.count} passage${data.count > 1 ? 's' : ''} à l’antenne, ${airTime(data.seconds)} au total. Premier : ${formatDate(data.first)}. Dernier : ${formatDate(data.last)}.`) : null,
    h('div', { class: 'table-wrap' }, h('table', {}, h('caption', { class: 'visually-hidden' }, 'Passages à l’antenne, le plus récent d’abord'),
      h('thead', {}, h('tr', {}, ['Date', 'Chaîne', 'Durée', 'État'].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', {}, data.items.map((e) => h('tr', {}, h('td', { class: 'nowrap' }, formatDate(e.started_at)), h('td', {}, e.channel), h('td', {}, e.duration === null ? '—' : airTime(e.duration)),
        h('td', {}, h('span', { class: `badge ${STATUS[e.status][0]}` }, STATUS[e.status][1]))))))),
    data.items.length >= 200 ? h('p', { class: 'help' }, 'Les 200 passages les plus récents.') : null);
}
