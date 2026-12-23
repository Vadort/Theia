// Sélection multiple dans une liste de jobs : une case par ligne supprimable (en échec ou annulée), une case d'en-tête
// pour toute la page, et un bouton « Supprimer la sélection ». Gardée quand la liste s'actualise toute seule.
import { announce, busy, confirmDialog, h, replace } from './dom.js';
import { icon } from './icons.js';

/** Ce qui reste coché quand la liste change : seulement les lignes encore affichées et supprimables. Fonction pure, testée. */
export const keepSelected = (selected, ids) => new Set(ids.filter((id) => selected.has(id)));

/** Supprime un par un ; un refus n'arrête pas les autres. { done, errors }. Testée. */
export async function removeAll(ids, remove) {
  const errors = [];
  let done = 0;
  for (const id of ids) {
    try { await remove(id); done += 1; } catch (err) { errors.push(err.message); }
  }
  return { done, errors };
}

/** `remove(id)` : suppression d'un job ; `after({ done, errors, text })` : message et nouvelle liste. */
export function selection({ remove, after, message }) {
  let selected = new Set();
  let ids = [];
  let boxes = [];
  let focused = null;                                  // case qui avait le focus avant l'actualisation
  const all = h('input', { type: 'checkbox', 'aria-label': 'Tout sélectionner (jobs en échec ou annulés de cette page)',
    onchange: () => { selected = new Set(all.checked ? ids : []); sync(); } });
  const button = h('button', { type: 'button', class: 'btn btn-small btn-danger requires-online', hidden: true, onclick: async () => {
    const chosen = [...selected];
    const ok = await confirmDialog({ title: `Supprimer ${chosen.length} job(s) sélectionné(s) ?`, message, confirmLabel: 'Supprimer', danger: true });
    if (!ok) return;
    busy(button, true, 'Suppression…');
    const res = await removeAll(chosen, remove);
    busy(button, false);
    selected = new Set();
    sync();
    const text = res.errors.length ? `${res.done} job(s) supprimé(s), ${res.errors.length} refusé(s) : ${[...new Set(res.errors)].join(' ; ')}`
      : `${res.done} job(s) supprimé(s).`;
    announce(text);
    await after({ ...res, text });
  } });
  function sync() {
    boxes.forEach(([id, box]) => { box.checked = selected.has(id); });
    all.checked = ids.length > 0 && selected.size === ids.length;
    all.indeterminate = selected.size > 0 && selected.size < ids.length;
    all.disabled = !ids.length;
    replace(button, icon('trash', { size: 15 }), `Supprimer la sélection (${selected.size})`);   // busy() a pu remplacer le contenu
    button.hidden = !selected.size;
    if (focused) boxes.find(([id]) => id === focused)?.[1].focus({ preventScroll: true });
    focused = null;
  }
  return {
    button,
    head: () => h('th', { scope: 'col', class: 'select-col' }, all),
    /** À appeler avant de dessiner les lignes : jobs supprimables de la page. */
    start: (next) => {
      focused = boxes.find(([, box]) => box === document.activeElement)?.[0];
      ids = next;
      selected = keepSelected(selected, ids);
      boxes = [];
    },
    cell: (id, what) => {
      if (!ids.includes(id)) return h('td', { class: 'select-col' });
      const box = h('input', { type: 'checkbox', 'aria-label': `Sélectionner : ${what}`, onchange: () => {
        if (box.checked) selected.add(id); else selected.delete(id);
        sync();
      } });
      boxes.push([id, box]);
      return h('td', { class: 'select-col' }, box);
    },
    sync,
  };
}
