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

/** Une ligne par outil : niveau (aucun accès, voir, gérer) quand l'outil a ces deux droits, et droits à cocher un par un.
 *  Un niveau est désactivé s'il changerait un droit que la personne qui édite ne peut pas attribuer, ou retirerait un droit venant d'un
 *  groupe. `rows` : capabilityRows(). Fonction pure (testée). */
export function toolLevels(rows) {
  return rows.map((row) => {
    const of = (suffix) => row.items.find((it) => it.key.endsWith(suffix));
    const pair = [of('.view'), of('.manage')];
    if (row.kind !== 'tool' || !pair[0] || !pair[1]) return { ...row, levels: null, extras: row.items };
    const has = (it) => it.checked || Boolean(it.via);
    const current = has(pair[1]) ? 2 : has(pair[0]) ? 1 : 0;
    const levels = ['Aucun accès', 'Voir', 'Gérer'].map((label, i) => ({ label, current: i === current,
      disabled: i !== current && pair.some((it, k) => (it.via ? k >= i : it.disabled && it.checked !== (k < i))) }));
    return { ...row, levels, pair, current, extras: row.items.filter((it) => !pair.includes(it)) };
  });
}

/** Droits directs correspondant à un niveau choisi ; niveau inchangé : droits d'origine. Fonction pure (testée). */
export const levelKeys = (row, level) => row.pair
  .filter((it, k) => !it.via && (level === row.current ? it.checked : k < level)).map((it) => it.key);

/** Éditeur : les outils (un niveau par outil), puis les actions sur les médias, avec sous « Send to » le choix des stockages de
 *  playout autorisés (storages : GET /capabilities/send-storages).
 *  Renvoie { element, value(), storages() } : droits choisis et modifiables (hors droits venant d'un groupe), et stockages choisis. */
export function capabilityEditor(catalog, { selected = [], inherited = {}, editable = null, idPrefix = 'cap',
  storages = [], selectedStorages = [], inheritedStorages = {} } = {}) {
  const rows = toolLevels(capabilityRows(catalog, { selected, inherited, editable }));
  const boxes = [];
  const chosen = new Map();            // outil → niveau choisi
  const storageBoxes = [];
  const viaTag = (via) => (via ? h('span', { class: 'tag cap-via' }, `par ${via}`) : null);
  const storagePicker = (send) => {
    const list = sendStorageRows(storages, { selected: selectedStorages, inherited: inheritedStorages });
    if (!list.length) return h('p', { class: 'help cap-storages' }, 'Aucun stockage de playout (étiquette ply) n’est configuré.');
    const node = h('fieldset', { class: 'cap-storages' }, h('legend', {}, 'Vers quels stockages de playout ?'),
      list.map((st) => {
        const id = `${idPrefix}-st-${st.id}`;
        const box = h('input', { type: 'checkbox', id, value: st.id, checked: st.checked || Boolean(st.via), disabled: Boolean(st.via) });
        if (!st.via) storageBoxes.push(box);
        return h('div', { class: 'cap-storage' }, box, h('label', { for: id }, st.name), st.enabled ? null : h('span', { class: 'help' }, 'désactivé'), viaTag(st.via));
      }),
      h('p', { class: 'help' }, 'En plus de ceux dont le dossier permet le dépôt. Ne donne aucun accès au dossier du stockage.'));
    const sync = () => { node.hidden = !send.checked; };
    send.addEventListener('change', sync);
    sync();
    return node;
  };
  const check = (it) => {
    const id = `${idPrefix}-${it.key.replace('.', '-')}`;
    const box = h('input', { type: 'checkbox', id, value: it.key, checked: it.checked || Boolean(it.via),
      disabled: it.disabled || Boolean(it.via), 'aria-describedby': `${id}-d` });
    if (!it.via) boxes.push(box);
    return h('div', { class: `cap-item${box.disabled ? ' is-disabled' : ''}` },
      box, h('div', {}, h('label', { for: id }, it.label), viaTag(it.via),
        h('p', { class: 'help', id: `${id}-d` }, it.description, it.reason && !it.via ? ` — ${it.reason}` : ''),
        it.key === 'assets.send' ? storagePicker(box) : null));
  };
  const levelPicker = (row) => {
    const name = `${idPrefix}-level-${row.pair[0].key.split('.')[0]}`;
    const texts = ['Page absente du menu.', row.pair[0].description, row.pair[1].description];
    const help = h('p', { class: 'help', 'aria-live': 'polite' }, texts[row.current]);
    chosen.set(row, row.current);
    const inputs = row.levels.map((lv, i) => h('input', { type: 'radio', name, checked: lv.current, disabled: lv.disabled,
      onchange: () => { chosen.set(row, i); help.textContent = texts[i]; } }));
    const via = row.pair[1].via || row.pair[0].via;
    const reason = row.levels.some((lv) => lv.disabled) ? row.pair.find((it) => it.reason)?.reason : null;
    return h('div', {}, h('div', { class: 'cap-level' },
      h('div', { class: 'segmented', role: 'radiogroup', 'aria-label': row.category }, row.levels.map((lv, i) => h('label', { class: lv.disabled ? 'is-disabled' : null }, inputs[i], lv.label))),
      viaTag(via)), help, reason ? h('p', { class: 'help' }, reason) : null);
  };
  const line = (row) => h('div', { class: 'cap-row' }, h('div', { class: 'cap-name' }, row.category),
    h('div', { class: 'cap-controls' }, row.levels ? levelPicker(row) : null, row.extras.length ? h('div', { class: 'cap-items' }, row.extras.map(check)) : null));
  const actions = rows.filter((r) => r.kind === 'action');
  const element = h('div', { class: 'cap-editor' },
    actions.length ? h('section', {}, h('h4', {}, 'Actions sur les médias'),
      h('p', { class: 'help' }, 'Dans les dossiers où l’accès le permet déjà.'),
      h('div', { class: 'cap-items' }, actions.flatMap((r) => r.extras).map(check))) : null,
    h('section', {}, h('h4', {}, 'Pages et outils'), rows.filter((r) => r.kind === 'tool').map(line)));
  return { element, value: () => [...boxes.filter((b) => b.checked).map((b) => b.value), ...[...chosen].flatMap(([row, level]) => levelKeys(row, level))],
    storages: () => storageBoxes.filter((b) => b.checked).map((b) => b.value) };
}

/** Droits effectifs regroupés par outil : [{ category, parts: [{ labels, from }] }], même origine réunie. Fonction pure (testée). */
export function groupCapabilities(catalog, effective) {
  const byKey = new Map(effective.map((e) => [e.key, e.sources]));
  const out = [];
  for (const c of catalog) {
    if (!byKey.has(c.key)) continue;
    let row = out.find((r) => r.category === c.category);
    if (!row) { row = { category: c.category, parts: [] }; out.push(row); }
    const from = byKey.get(c.key).map(capSourceText).join(', ');
    const part = row.parts.find((p) => p.from === from);
    if (part) part.labels.push(c.label); else row.parts.push({ from, labels: [c.label] });
  }
  return out;
}

/** Liste des droits effectifs et de leur origine (Mon compte, droits d'un compte). */
export function capabilityList(catalog, effective) {
  const rows = groupCapabilities(catalog, effective);
  if (!rows.length) return h('p', { class: 'help' }, 'Aucun droit sur les outils ni sur les actions.');
  return h('div', { class: 'cap-editor' }, rows.map((r) => h('div', { class: 'cap-row' }, h('div', { class: 'cap-name' }, r.category),
    h('div', { class: 'cap-controls' }, r.parts.map((p) => h('div', { class: 'cap-given' }, p.labels.map((l) => h('span', { class: 'tag' }, l)), h('span', { class: 'help' }, p.from)))))));
}
