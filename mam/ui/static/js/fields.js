// Métadonnées descriptives d'un asset (« Informations de production ») : champs TV standards et champs définis par
// les administrateurs dans Paramètres (schéma : GET /metadata-fields). Lecture pour tous les lecteurs ; saisie avec
// le droit de modification (contrôle refait par l'API, erreurs rattachées à chaque champ).
import { announce, busy, formMessage, h, markInvalid, metaGrid, replace } from './dom.js';
import { icon } from './icons.js';
import { LOCALE } from './i18n.js';

export const FIELD_TYPES = [['text', 'Texte court'], ['textarea', 'Texte long'], ['number', 'Nombre'], ['date', 'Date'],
  ['choice', 'Liste de choix'], ['tags', 'Mots-clés'], ['bool', 'Oui / non']];
export const LIMITS = { text: 500, textarea: 5000, tags: 30, tag: 50 };

const isEmpty = (v) => v === undefined || v === null || (typeof v === 'string' && !v.trim()) || (Array.isArray(v) && !v.length);

/** Valeur affichée : date en français, nombre avec séparateurs, mots-clés séparés par des virgules. */
export function formatFieldValue(field, value) {
  if (isEmpty(value)) return '—';
  if (field.type === 'date' && /^\d{4}-\d{2}-\d{2}$/.test(value)) {
    const [y, m, d] = value.split('-').map(Number);
    return new Date(Date.UTC(y, m - 1, d)).toLocaleDateString(LOCALE, { day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC' });
  }
  if (field.type === 'number') return Number(value).toLocaleString(LOCALE);
  if (field.type === 'bool') return value === true || value === 'true' ? 'Oui' : 'Non';
  if (field.type === 'tags') return (Array.isArray(value) ? value : [value]).join(', ');
  return String(value);
}

/** Mots-clés saisis « a, b ,a » → ['a', 'b'] (doublons sans distinction de casse retirés). */
export function parseTags(text) {
  const seen = new Set();
  return String(text || '').split(',').map((t) => t.split(/\s+/).filter(Boolean).join(' ')).filter((t) => {
    if (!t || seen.has(t.toLowerCase())) return false;
    seen.add(t.toLowerCase());
    return true;
  });
}

/** Contrôles de saisie (l'API refait tout). Retour : { values, errors: { clé: message } }. */
export function validateFields(defs, raw) {
  const values = {};
  const errors = {};
  for (const f of defs.filter((d) => d.active !== false)) {
    let v = raw[f.key];
    if (f.type === 'tags') v = parseTags(v);
    else if (f.type === 'bool') v = v === true || v === 'true' ? true : v === false || v === 'false' ? false : null;
    else if (typeof v === 'string') v = f.type === 'textarea' ? v.trim() : v.split(/\s+/).filter(Boolean).join(' ');
    if (isEmpty(v)) { if (f.required) errors[f.key] = 'Champ obligatoire.'; continue; }
    if ((f.type === 'text' || f.type === 'textarea') && v.length > LIMITS[f.type]) errors[f.key] = `${LIMITS[f.type].toLocaleString(LOCALE)} caractères au plus.`;
    else if (f.type === 'number' && !Number.isFinite(Number(String(v).replace(',', '.').replace(/[\s ]/g, '')))) errors[f.key] = 'Nombre attendu (ex. 12 ou 3,5).';
    else if (f.type === 'date' && !/^\d{4}-\d{2}-\d{2}$/.test(v)) errors[f.key] = 'Date attendue (jj/mm/aaaa).';
    else if (f.type === 'choice' && !(f.choices || []).includes(v)) errors[f.key] = 'Choisissez une valeur de la liste.';
    else if (f.type === 'tags' && v.length > LIMITS.tags) errors[f.key] = `${LIMITS.tags} mots-clés au plus.`;
    else if (f.type === 'tags' && v.some((t) => t.length > LIMITS.tag)) errors[f.key] = `Chaque mot-clé : ${LIMITS.tag} caractères au plus.`;
    else values[f.key] = f.type === 'number' ? String(v).replace(',', '.').replace(/[\s ]/g, '') : v;
  }
  return { values, errors };
}

/** Case à cocher en lecture seule (fiche) : cochée = oui ; texte lu par les lecteurs d'écran. */
function boolView(f, value) {
  return h('span', { class: 'bool-view' }, h('input', { type: 'checkbox', checked: value === true, disabled: true, 'aria-hidden': 'true', tabindex: '-1' }),
    h('span', {}, value === true ? 'Oui' : 'Non'));
}

function inputFor(f, value) {
  const id = `fld-${f.key}`;
  const common = { id, name: f.key, 'aria-describedby': f.help ? `${id}-help` : null, 'aria-required': f.required ? 'true' : null };
  if (f.type === 'textarea') {
    const t = h('textarea', { ...common, rows: '4', maxlength: String(LIMITS.textarea) });
    t.value = value ?? '';
    return t;
  }
  if (f.type === 'choice') {
    return h('select', common, h('option', { value: '' }, f.required ? '— Choisir —' : '— Aucun —'),
      (f.choices || []).map((c) => h('option', { value: c, selected: c === value }, c)));
  }
  if (f.type === 'date') return h('input', { ...common, type: 'date', value: value ?? '' });
  if (f.type === 'bool') return h('input', { ...common, type: 'checkbox', checked: value === true, 'aria-required': null });
  if (f.type === 'number') return h('input', { ...common, type: 'text', inputmode: 'decimal', value: value ?? '' });
  if (f.type === 'tags') return h('input', { ...common, type: 'text', value: Array.isArray(value) ? value.join(', ') : (value ?? ''), autocomplete: 'off' });
  return h('input', { ...common, type: 'text', maxlength: String(LIMITS.text), value: value ?? '' });
}

/** Section « Informations de production ». `save(values)` renvoie l'asset à jour. Retour : { node, editing() }. */
export function productionSection({ asset, defs, canEdit, save, onSaved }) {
  let values = asset.fields || {};
  let editing = false;
  const msg = h('div', { 'aria-live': 'polite' });
  const node = h('section', { class: 'production-meta', 'aria-labelledby': 'h-production' });
  const active = defs.filter((d) => d.active !== false);

  const view = () => {
    editing = false;
    const filled = active.filter((f) => f.type === 'bool' || !isEmpty(values[f.key]));
    const list = filled.length
      ? metaGrid(filled.map((f) => ({ label: f.label, wide: f.type === 'textarea' || String(values[f.key] ?? '').length > 90,
        value: f.type === 'tags' ? h('ul', { class: 'tag-list', 'aria-label': f.label }, values[f.key].map((t) => h('li', { class: 'tag' }, t)))
          : f.type === 'bool' ? boolView(f, values[f.key]) : formatFieldValue(f, values[f.key]) })))
      : h('p', { class: 'help' }, canEdit ? 'Aucune information de production. Renseignez la description, l’émission, les mots-clés…' : 'Aucune information de production.');
    const missing = active.filter((f) => f.required && isEmpty(values[f.key]));
    const empty = active.filter((f) => f.type !== 'bool' && !f.required && isEmpty(values[f.key]));
    const edit = canEdit ? h('button', { type: 'button', class: 'btn btn-small requires-online', id: 'fields-edit', onclick: () => form() }, icon('edit', { size: 15 }),
      filled.length ? 'Modifier les informations' : 'Renseigner les informations') : null;
    replace(node, h('div', { class: 'meta-head' }, h('h3', { id: 'h-production' }, 'Informations de production'), edit), msg,
      missing.length ? h('p', { class: 'notice notice-warn' }, `Champ${missing.length > 1 ? 's' : ''} obligatoire${missing.length > 1 ? 's' : ''} à renseigner : ${missing.map((f) => f.label).join(', ')}.`) : null,
      list, filled.length && empty.length ? h('p', { class: 'help meta-empty' }, `Non renseigné : ${empty.map((f) => f.label).join(', ')}.`) : null);
  };

  const form = () => {
    editing = true;
    const inputs = {};
    const rows = active.map((f) => {
      const input = inputFor(f, values[f.key]);
      inputs[f.key] = input;
      if (f.type === 'bool') {           // libellé au-dessus comme les autres champs ; case à la hauteur d'un champ
        return h('div', { class: 'field field-bool' }, h('label', { for: input.id }, f.label),
          h('div', { class: 'bool-input' }, input, h('label', { for: input.id, class: 'bool-text' }, 'Oui')),
          f.help ? h('p', { class: 'help', id: `${input.id}-help` }, f.help) : null);
      }
      return h('div', { class: `field${f.type === 'textarea' ? ' field-wide' : ''}` },
        h('label', { for: input.id }, f.label, f.required ? h('span', { class: 'req', 'aria-hidden': 'true' }, ' *') : null),
        input, f.help || f.type === 'tags' ? h('p', { class: 'help', id: `${input.id}-help` }, f.help || 'Séparés par des virgules.') : null);
    });
    const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online', id: 'fields-save' }, 'Enregistrer');
    const cancel = h('button', { type: 'button', class: 'btn', onclick: () => { view(); node.querySelector('#fields-edit')?.focus(); } }, 'Annuler');
    const f = h('form', { class: 'fields-form', 'aria-labelledby': 'h-production', novalidate: true },
      h('p', { class: 'help' }, 'Les champs marqués ', h('span', { class: 'req' }, '*'), ' sont obligatoires. Champs gérés par les administrateurs dans Paramètres.'),
      h('div', { class: 'form-grid' }, rows), h('div', { class: 'actions' }, submit, cancel));
    const showErrors = (errors, prefix) => {
      for (const [k, m] of Object.entries(errors)) if (inputs[k]) markInvalid(inputs[k], m);
      const n = Object.keys(errors).length;
      formMessage(msg, 'error', `${prefix} : ${n} erreur${n > 1 ? 's' : ''} à corriger (signalée${n > 1 ? 's' : ''} sous chaque champ).`);
      f.querySelector('[aria-invalid="true"]')?.focus();
    };
    f.addEventListener('submit', async (e) => {
      e.preventDefault();
      f.querySelectorAll('.field-error').forEach((x) => x.remove());
      f.querySelectorAll('[aria-invalid]').forEach((x) => x.removeAttribute('aria-invalid'));
      const raw = Object.fromEntries(Object.entries(inputs).map(([k, el]) => [k, el.type === 'checkbox' ? el.checked : el.value]));
      const { values: clean, errors } = validateFields(active, raw);
      if (Object.keys(errors).length) { showErrors(errors, 'Informations non enregistrées'); return; }
      busy(submit, true, 'Enregistrement…');
      try {
        const fresh = await save(clean);
        values = fresh.fields || {};
        view();
        formMessage(msg, 'ok', 'Informations de production enregistrées.');
        announce('Informations de production enregistrées.');
        node.querySelector('#fields-edit')?.focus();
        onSaved?.(fresh);
      } catch (err) {
        busy(submit, false);
        if (err.fields) showErrors(err.fields, 'Informations refusées par le serveur');
        else formMessage(msg, 'error', `Informations non enregistrées : ${err.message}`);
      }
    });
    replace(node, h('div', { class: 'meta-head' }, h('h3', { id: 'h-production' }, 'Informations de production')), msg, f);
    (f.querySelector('input, textarea, select'))?.focus();
  };

  view();
  return { node, editing: () => editing };
}

/** Valeurs proposées pour un champ du schéma dans la recherche avancée : Oui / Non (champ booléen), choix d'une liste ; null : saisie libre. */
export function fieldValueOptions(def) {
  if (def?.type === 'bool') return [['oui', 'Oui (coché)'], ['non', 'Non (décoché)']];
  if (def?.type === 'choice') return [['', '— Choisir —'], ...(def.choices || []).map((c) => [c, c])];
  return null;
}
