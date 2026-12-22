// Priorité d'un job (page Jobs, envois, jobs de workflow) : liste de choix si elle est modifiable, sinon étiquette.
import { h } from './dom.js';

export const PRIORITIES = [['urgent', 'Urgente'], ['high', 'Élevée'], ['medium', 'Moyenne'], ['', 'Aucune']];
/** Libellé d'une priorité (null ou inconnue : « Aucune ») ; fonction pure, testée. */
export const priorityLabel = (value) => (PRIORITIES.find(([v]) => v === (value || '')) || PRIORITIES[3])[1];

/** Une liste de priorité a le focus : l'actualisation automatique attend, sinon elle se refermerait pendant le choix. */
export const choosingPriority = () => Boolean(document.activeElement?.matches?.('select.priority-select'));

/** `save(valeur ou null)` : promesse ; `what` : job concerné (lecteur d'écran). */
export function priorityControl({ value, editable, what, save }) {
  const cls = `priority-${value || 'none'}`;
  if (!editable) return value ? h('span', { class: `priority-tag ${cls}` }, priorityLabel(value)) : h('span', { class: 'muted' }, '—');
  return h('select', { class: `priority-select requires-online ${cls}`, 'aria-label': `Priorité : ${what}`,
    onchange: async (e) => {
      const el = e.currentTarget;
      const next = el.value || null;
      el.disabled = true;                              // perd le focus : l'actualisation reprend
      await save(next);
    } }, PRIORITIES.map(([v, l]) => h('option', { value: v, selected: v === (value || '') }, l)));
}
