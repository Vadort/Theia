// Onglets : [{ id, label, node }]. Les panneaux masqués restent en place (saisies et défilement conservés).
import { h } from './dom.js';

/** Onglet atteint par une touche (flèches, Début, Fin), ou null. */
export function tabForKey(ids, current, key) {
  const i = ids.indexOf(current);
  const to = { Home: 0, End: ids.length - 1, ArrowRight: (i + 1) % ids.length, ArrowLeft: (i - 1 + ids.length) % ids.length }[key];
  return to === undefined ? null : ids[to];
}

export function tabbed(tabs, { label, selected = null, onSelect = null } = {}) {
  const uid = `tabs-${Math.random().toString(36).slice(2, 8)}`;
  const ids = tabs.map((t) => t.id);
  let current = null;
  const buttons = {};
  const panels = {};
  const select = (id, focus = false) => {
    current = id;
    for (const k of ids) {
      buttons[k].setAttribute('aria-selected', String(k === id));
      buttons[k].tabIndex = k === id ? 0 : -1;
      panels[k].hidden = k !== id;
    }
    if (focus) buttons[id].focus();
    onSelect?.(id);
  };
  for (const t of tabs) {
    buttons[t.id] = h('button', { type: 'button', role: 'tab', class: 'tab', id: `${uid}-${t.id}`, 'aria-controls': `${uid}-p-${t.id}`, 'data-tab': t.id,
      onclick: () => select(t.id) }, t.label);
    panels[t.id] = h('div', { role: 'tabpanel', class: 'tab-panel', id: `${uid}-p-${t.id}`, 'aria-labelledby': `${uid}-${t.id}` }, t.node);
  }
  const list = h('div', { class: 'tabs', role: 'tablist', 'aria-label': label }, ids.map((k) => buttons[k]));
  list.addEventListener('keydown', (e) => {
    const id = e.ctrlKey || e.altKey || e.metaKey ? null : tabForKey(ids, current, e.key);
    if (!id) return;
    e.preventDefault();
    select(id, true);
  });
  select(ids.includes(selected) ? selected : ids[0]);
  return h('div', {}, list, ids.map((k) => panels[k]));
}
