// Métadonnées personnalisées d'un asset : paires clé/valeur affichées à tous les lecteurs,
// créées et modifiées par les personnes ayant le droit de modification (contrôle refait par l'API).
import { announce, busy, formMessage, h, markInvalid, metaGrid, replace } from './dom.js';
import { icon } from './icons.js';
import { LOCALE } from './i18n.js';

export const LIMITS = { items: 50, key: 64, value: 2000 };
const CONTROL_KEY = /[\u0000-\u001f\u007f]/;
const CONTROL_VALUE = /[\u0000-\u0008\u000b-\u001f\u007f]/;   // retours à la ligne et tabulations permis

/** Normalise et valide les lignes saisies (mêmes règles que l'API). Lignes entièrement vides ignorées.
 *  Retour : { items, errors } ; errors = [{ index, field: 'key'|'value'|null, message }]. */
export function validateMetadata(rows) {
  const items = [];
  const errors = [];
  const seen = new Map();
  rows.forEach((row, index) => {
    const rawKey = row.key ?? '';
    const rawValue = row.value ?? '';
    if (!rawKey.trim() && !rawValue.trim()) return;                  // ligne laissée vide
    let ok = true;
    const key = rawKey.split(/\s+/).filter(Boolean).join(' ');
    const value = rawValue.trim();
    const fail = (field, message) => { errors.push({ index, field, message }); ok = false; };
    if (CONTROL_KEY.test(rawKey)) fail('key', 'La clé ne peut pas contenir de retour à la ligne ni de caractère de contrôle.');
    else if (!key) fail('key', 'Saisissez une clé.');
    else if (key.length > LIMITS.key) fail('key', `La clé dépasse ${LIMITS.key} caractères.`);
    else if (seen.has(key.toLowerCase())) fail('key', `Clé déjà utilisée (ligne ${seen.get(key.toLowerCase()) + 1}) ; majuscules et minuscules ne sont pas distinguées.`);
    if (CONTROL_VALUE.test(rawValue)) fail('value', 'La valeur contient un caractère de contrôle.');
    else if (!value) fail('value', 'Saisissez une valeur.');
    else if (value.length > LIMITS.value) fail('value', `La valeur dépasse ${LIMITS.value.toLocaleString(LOCALE)} caractères.`);
    if (key && !seen.has(key.toLowerCase())) seen.set(key.toLowerCase(), index);
    if (ok) items.push({ key, value });
  });
  if (items.length + errors.filter((e) => e.field === 'key' || e.field === 'value').length > LIMITS.items) {
    errors.push({ index: null, field: null, message: `${LIMITS.items} paires au maximum.` });
  }
  return { items, errors };
}

/** Section « Métadonnées personnalisées ». `save(items)` renvoie l'asset à jour.
 *  Retour : { node, editing() } — la fiche garde le nœud tant qu'une modification est en cours. */
export function customMetadataSection({ asset, canEdit, save, onSaved }) {
  let items = asset.custom_metadata || [];
  let editing = false;
  const msg = h('div', { 'aria-live': 'polite' });
  const node = h('div', { class: 'custom-meta' });

  const view = () => {
    editing = false;
    const list = items.length
      ? metaGrid(items.map((it) => ({ label: it.key, value: it.value, wide: it.value.length > 90 || it.value.includes('\n') })))
      : h('p', { class: 'help' }, canEdit ? 'Aucune métadonnée personnalisée. Ajoutez des paires clé/valeur (ex. « Réalisateur » : « Agnès Varda »).'
        : 'Aucune métadonnée personnalisée.');
    const edit = canEdit ? h('button', { type: 'button', class: 'btn btn-small requires-online', id: 'meta-edit', onclick: () => form() }, icon('edit', { size: 15 }),
      items.length ? 'Modifier les métadonnées' : 'Ajouter des métadonnées') : null;
    replace(node, h('div', { class: 'meta-head' }, h('h3', { id: 'h-custom-meta' }, 'Métadonnées personnalisées'), edit), msg, list);
  };

  const form = () => {
    editing = true;
    let seq = 0;
    const tbody = h('tbody');
    const addRow = (key = '', value = '') => {
      const n = ++seq;
      const k = h('input', { type: 'text', id: `meta-key-${n}`, class: 'meta-key', value: key, maxlength: String(LIMITS.key),
        autocomplete: 'off', 'aria-label': `Clé ${tbody.children.length + 1}` });
      const v = h('textarea', { id: `meta-value-${n}`, class: 'meta-val', rows: '1', maxlength: String(LIMITS.value),
        'aria-label': `Valeur ${tbody.children.length + 1}` });
      v.value = value;
      const remove = h('button', { type: 'button', class: 'btn btn-small', onclick: () => {
        const next = row.nextElementSibling || row.previousElementSibling;
        row.remove();
        renumber();
        (next ? next.querySelector('.meta-key') : addBtn).focus();
        announce('Paire retirée ; elle sera supprimée à l’enregistrement.');
      } }, 'Retirer');
      const row = h('tr', {}, h('td', {}, k), h('td', {}, v), h('td', {}, remove));
      tbody.append(row);
      renumber();
      return k;
    };
    const renumber = () => [...tbody.children].forEach((tr, i) => {
      tr.querySelector('.meta-key').setAttribute('aria-label', `Clé ${i + 1}`);
      tr.querySelector('.meta-val').setAttribute('aria-label', `Valeur ${i + 1}`);
      tr.querySelector('button').setAttribute('aria-label', `Retirer la paire ${i + 1}`);
      addBtn.disabled = tbody.children.length >= LIMITS.items;
    });
    const addBtn = h('button', { type: 'button', class: 'btn', id: 'meta-add', onclick: () => addRow().focus() }, 'Ajouter une paire');
    const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online', id: 'meta-save' }, 'Enregistrer');
    const cancel = h('button', { type: 'button', class: 'btn', onclick: () => { view(); node.querySelector('#meta-edit')?.focus(); } }, 'Annuler');
    const f = h('form', { class: 'meta-form', 'aria-labelledby': 'h-custom-meta', novalidate: true },
      h('div', { class: 'table-wrap' }, h('table', {},
        h('caption', { class: 'visually-hidden' }, 'Paires clé/valeur à enregistrer'),
        h('thead', {}, h('tr', {}, h('th', { scope: 'col' }, 'Clé'), h('th', { scope: 'col' }, 'Valeur'), h('th', { scope: 'col' }, h('span', { class: 'visually-hidden' }, 'Action')))),
        tbody)),
      h('p', { class: 'help' }, `Clé : ${LIMITS.key} caractères au plus, unique (majuscules et minuscules non distinguées). `,
        `Valeur : ${LIMITS.value.toLocaleString(LOCALE)} caractères au plus. ${LIMITS.items} paires au maximum. Les lignes laissées vides sont ignorées.`),
      h('div', { class: 'actions' }, addBtn, submit, cancel));
    f.addEventListener('submit', async (e) => {
      e.preventDefault();
      f.querySelectorAll('.field-error').forEach((x) => x.remove());
      f.querySelectorAll('[aria-invalid]').forEach((x) => { x.removeAttribute('aria-invalid'); x.removeAttribute('aria-describedby'); });
      const rows = [...tbody.children].map((tr) => ({ key: tr.querySelector('.meta-key').value, value: tr.querySelector('.meta-val').value }));
      const { items: clean, errors } = validateMetadata(rows);
      if (errors.length) {
        for (const err of errors) {
          const tr = err.index !== null ? tbody.children[err.index] : null;
          if (tr && err.field) markInvalid(tr.querySelector(err.field === 'key' ? '.meta-key' : '.meta-val'), err.message);
        }
        formMessage(msg, 'error', `Métadonnées non enregistrées : ${errors.length} erreur${errors.length > 1 ? 's' : ''} à corriger. ${errors.find((x) => !x.field)?.message || ''}`.trim());
        f.querySelector('[aria-invalid="true"]')?.focus();
        return;
      }
      busy(submit, true, 'Enregistrement…');
      try {
        const fresh = await save(clean);
        items = fresh.custom_metadata || [];
        view();
        formMessage(msg, 'ok', items.length ? `Métadonnées enregistrées (${items.length} paire${items.length > 1 ? 's' : ''}).` : 'Métadonnées personnalisées retirées.');
        node.querySelector('#meta-edit')?.focus();
        onSaved?.(fresh);
      } catch (err) {
        busy(submit, false);
        const denied = err.kind === 'forbidden' ? ' Vous n’avez plus le droit de modification sur ce dossier.' : '';
        formMessage(msg, 'error', `Métadonnées non enregistrées : ${err.message}${denied}`);
      }
    });
    replace(node, h('div', { class: 'meta-head' }, h('h3', { id: 'h-custom-meta' }, 'Métadonnées personnalisées')), msg, f);
    items.forEach((it) => addRow(it.key, it.value));
    const first = items.length ? null : addRow();
    (first || tbody.querySelector('.meta-key')).focus();
  };

  view();
  return { node, editing: () => editing };
}
