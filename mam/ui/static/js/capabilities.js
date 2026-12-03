// Droits sur les outils et les actions (mam.capabilities) : éditeur à cases et liste des droits effectifs.
// L'interface n'affiche que ce que l'API accepterait ; l'API refait tous les contrôles.
import { h } from './dom.js';
import { capabilityRows, hasCap } from './perm.js';

/** Origine lisible d'un droit effectif ({type: admin|direct|group, name}). */
export function capSourceText(src) {
  if (src.type === 'admin') return 'administrateur';
  if (src.type === 'group') return `groupe « ${src.name} »`;
  return 'attribué directement';
}

/** Droits que la personne connectée peut attribuer ou retirer (null : tous, administrateur). */
export const editableCaps = (me, catalog) => (me.is_admin ? null : catalog.map((c) => c.key).filter((k) => hasCap(me, k)));

/** Droits retirés par rapport à la sélection initiale (confirmation avant d'enregistrer). */
export const removedCaps = (before, after) => before.filter((k) => !after.includes(k));

/** Stockages de playout proposés sous « Send to » : choisis, hérités d'un groupe (grisés), désactivés signalés. */
export function sendStorageRows(storages, { selected = [], inherited = {} } = {}) {
  return storages.map((st) => ({ id: st.id, name: st.name, enabled: st.enabled !== false,
    checked: selected.includes(st.id), via: inherited[st.id] || null }));
}

/** Éditeur : une ligne par outil (cases Voir / Gérer…), puis les actions sur les médias, avec sous « Send to » le
 *  choix des stockages de playout autorisés (storages : GET /capabilities/send-storages).
 *  Renvoie { element, value(), storages() } : droits cochés et modifiables (hors droits venant d'un groupe), et
 *  stockages choisis. */
export function capabilityEditor(catalog, { selected = [], inherited = {}, editable = null, idPrefix = 'cap',
  storages = [], selectedStorages = [], inheritedStorages = {} } = {}) {
  const rows = capabilityRows(catalog, { selected, inherited, editable });
  const boxes = [];
  const storageBoxes = [];
  const storagePicker = () => {
    const list = sendStorageRows(storages, { selected: selectedStorages, inherited: inheritedStorages });
    const legend = h('legend', {}, 'Stockages de playout autorisés pour « Send to »');
    if (!list.length) return h('fieldset', { class: 'cap-storages' }, legend, h('p', { class: 'help' }, 'Aucun stockage de playout (étiquette ply) n’est configuré.'));
    return h('fieldset', { class: 'cap-storages' }, legend,
      h('p', { class: 'help' }, 'En plus de ceux dont le dossier permet le dépôt. Ne donne aucun accès au dossier du stockage.'),
      list.map((st) => {
        const id = `${idPrefix}-st-${st.id}`;
        const box = h('input', { type: 'checkbox', id, value: st.id, checked: st.checked || Boolean(st.via), disabled: Boolean(st.via) });
        if (!st.via) storageBoxes.push(box);
        return h('div', { class: `cap-item${st.via ? ' is-disabled' : ''}` }, box, h('label', { for: id }, st.name),
          h('span', { class: 'help' }, [st.enabled ? '' : 'désactivé', st.via ? `déjà donné par ${st.via}` : ''].filter(Boolean).join(' — ')));
      }));
  };
  const line = (row) => h('tr', {},
    h('th', { scope: 'row' }, row.kind === 'action' ? 'Médias' : row.category),   // légende : « Actions sur les médias »
    h('td', {}, h('div', { class: 'cap-items' }, row.items.map((it) => {
      const id = `${idPrefix}-${it.key.replace('.', '-')}`;
      const box = h('input', { type: 'checkbox', id, value: it.key, checked: it.checked || Boolean(it.via),
        disabled: it.disabled || Boolean(it.via), 'aria-describedby': `${id}-d` });
      if (!it.via) boxes.push(box);
      const note = it.via ? `déjà donné par ${it.via}` : it.reason;
      return h('div', { class: `cap-item${box.disabled ? ' is-disabled' : ''}` },
        box, h('label', { for: id }, it.label),
        h('span', { class: 'help', id: `${id}-d` }, it.description, note ? ` — ${note}` : ''),
        it.key === 'assets.send' ? storagePicker() : null);
    }))));
  const table = (kind, caption) => {
    const list = rows.filter((r) => r.kind === kind);
    return list.length ? h('div', { class: 'table-wrap' }, h('table', { class: 'cap-table' },
      h('caption', {}, caption), h('tbody', {}, list.map(line)))) : null;
  };
  const element = h('div', { class: 'cap-editor' },
    table('tool', 'Outils'),
    table('action', 'Actions sur les médias (le droit du dossier est aussi requis)'));
  // Gérer implique Voir : cocher « Gérer » coche « Voir » du même outil.
  element.addEventListener('change', (e) => {
    const key = e.target.value || '';
    if (e.target.checked && /\.(manage|scan)$/.test(key)) {
      const view = boxes.find((b) => b.value === key.replace(/\.(manage|scan)$/, '.view'));
      if (view && !view.disabled) view.checked = true;
    }
  });
  return { element, value: () => boxes.filter((b) => b.checked).map((b) => b.value),
    storages: () => storageBoxes.filter((b) => b.checked).map((b) => b.value) };
}

/** Liste des droits effectifs et de leur origine (Mon compte, droits effectifs d'un compte). */
export function capabilityList(catalog, effective) {
  const byKey = new Map(effective.map((e) => [e.key, e.sources]));
  const rows = catalog.filter((c) => byKey.has(c.key));
  if (!rows.length) return h('p', { class: 'help' }, 'Aucun droit sur les outils ni sur les actions.');
  return h('div', { class: 'table-wrap' }, h('table', {},
    h('caption', {}, 'Droits sur les outils et les actions'),
    h('thead', {}, h('tr', {}, ['Outil', 'Droit', 'Origine'].map((c) => h('th', { scope: 'col' }, c)))),
    h('tbody', {}, rows.map((c) => h('tr', {}, h('td', {}, c.category), h('th', { scope: 'row' }, c.label),
      h('td', {}, byKey.get(c.key).map(capSourceText).join(', ')))))));
}
