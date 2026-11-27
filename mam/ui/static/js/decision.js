// Décision du format pivot, enregistrée dans le job avant le traitement : « conforme — transcodage ignoré » ou
// « conversion nécessaire », avec les critères comparés (attendu / constaté) et la copie éventuelle.
import { h } from './dom.js';

/** Libellé court de la décision. */
export function decisionLabel(decision) {
  if (!decision) return null;
  return decision.outcome === 'conform' ? 'Conforme — transcodage ignoré' : 'Conversion nécessaire';
}

/** Résumé court : critères hors exigence (conversion) ou nombre de critères vérifiés (conforme). Le détail
 *  (attendu / constaté) est dans le tableau dépliable. */
export function decisionDetail(decision) {
  const criteria = decision?.criteria || [];
  const failed = criteria.filter((c) => !c.ok);
  if (decision?.outcome === 'conform') return `${criteria.length} critères vérifiés`;
  return failed.map((c) => c.label.toLowerCase()).join(', ');
}

/** Bloc dépliable : résumé, puis tableau des critères et note sur la copie. */
export function decisionNode(decision) {
  if (!decision) return null;
  const conform = decision.outcome === 'conform';
  return h('details', { class: `decision ${conform ? 'is-conform' : 'is-convert'}` },
    h('summary', {}, h('strong', {}, decisionLabel(decision)), conform ? '' : ` — ${decisionDetail(decision)}`),
    h('table', { class: 'decision-table' },
      h('caption', { class: 'visually-hidden' }, 'Critères du format pivot'),
      h('thead', {}, h('tr', {}, ['Critère', 'Attendu', 'Constaté', ''].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', {}, (decision.criteria || []).map((c) => h('tr', { class: c.ok ? 'ok' : 'ko' },
        h('td', {}, c.label), h('td', {}, c.expected), h('td', {}, c.actual),
        h('td', {}, h('span', { class: `badge badge-${c.ok ? 'ok' : 'warn'}` }, c.ok ? 'conforme' : 'à convertir')))))),
    decision.copy ? h('p', { class: 'help' }, `Copie : ${decision.copy}.`) : null);
}
