// Médias → recherche avancée : des critères « champ, opérateur, valeur », tous obligatoires. Ils tiennent dans un seul
// paramètre d'adresse, `where` (« type:not:subclip;resolution:gte:1080 »), lu tel quel par l'API (mam/search/criteria.py)
// et gardé par les recherches enregistrées.
import { h, markInvalid, replace } from './dom.js';
import { fieldValueOptions } from './fields.js';
import { formatBytes, formatClock } from './format.js';
import { translate } from './i18n.js';
import { icon } from './icons.js';

export const TYPES = [['', 'Tous les types'], ['video', 'Vidéo'], ['audio', 'Audio'], ['subclip', 'Subclip'], ['project', 'Projet']];
export const STATUSES = [['', 'Tous les statuts'], ['pending', 'En attente'], ['processing', 'En cours'], ['indexed', 'Indexé'], ['failed', 'En échec']];
const RESOLUTIONS = [['576', 'SD (576 lignes)'], ['720', 'HD (720 lignes)'], ['1080', 'Full HD (1080 lignes)'], ['2160', 'UHD 4K (2160 lignes)'], ['4320', '8K (4320 lignes)']];
const IS = [['is', 'est'], ['not', 'n’est pas']];
const TEXT = [['contains', 'contient'], ['lacks', 'ne contient pas']];
const COMPARE = [['eq', 'égale à'], ['ne', 'différente de'], ['gt', 'plus grande que'], ['gte', 'au moins'], ['lt', 'plus petite que'], ['lte', 'au plus']];
const DATES = [['gte', 'à partir du'], ['lt', 'avant le'], ['lte', 'jusqu’au']];
const FIELDS = [
  { key: 'type', label: 'Type', ops: IS, options: TYPES.slice(1) }, { key: 'status', label: 'Statut', ops: IS, options: STATUSES.slice(1) },
  { key: 'resolution', label: 'Résolution', ops: COMPARE, options: RESOLUTIONS },
  { key: 'duration', label: 'Durée', ops: COMPARE, input: 'duration' }, { key: 'size', label: 'Taille du fichier', ops: COMPARE, input: 'size' },
  { key: 'title', label: 'Titre', ops: TEXT }, { key: 'filename', label: 'Nom de fichier', ops: TEXT },
  { key: 'created', label: 'Date d’ajout', ops: DATES.slice(0, 2), input: 'moment' }, { key: 'shot_date', label: 'Date de tournage', ops: DATES, input: 'date' },
  { key: 'tag', label: 'Mot-clé', ops: IS }, { key: 'programme', label: 'Émission', ops: IS },
  { key: 'author', label: 'Journaliste / auteur', ops: IS }, { key: 'location', label: 'Lieu', ops: IS }];
const GO = 1024 ** 3;

/** Champs proposés : ceux de Theia, puis ceux du schéma ajoutés par l'administrateur (hors texte long). */
export function criterionFields(defs = []) {
  return [...FIELDS, ...defs.filter((f) => !f.builtin && f.active !== false && f.type !== 'textarea').map((f) => ({
    key: `f.${f.key}`, label: f.label, ops: f.type === 'bool' ? IS.slice(0, 1) : IS, input: f.type === 'date' ? 'date' : null,
    options: fieldValueOptions(f)?.filter(([v]) => v) || null }))];
}

/** « type:not:subclip;title:contains:JT » ⇄ [{ key, op, value }]. Fonctions pures (testées). */
export function parseWhere(text) {
  return String(text || '').split(';').map((part) => {
    const [key, op, ...rest] = part.trim().split(':');
    let value = rest.join(':');
    try { value = decodeURIComponent(value); } catch { /* « % » isolé : valeur gardée telle quelle */ }
    return { key, op, value };
  }).filter((c) => c.key && c.op && c.value);
}
export const formatWhere = (list) => list.map((c) => `${c.key}:${c.op}:${c.value.replace(/[%;]/g, encodeURIComponent)}`).join(';') || undefined;

/** Anciens filtres de l'adresse (liens et recherches enregistrées d'avant) écrits en critères. Fonction pure (testée). */
export const LEGACY_KEYS = ['tag', 'programme', 'author', 'location', 'shot_from', 'shot_to', 'field', 'bools'];
export function legacyCriteria(params) {
  const out = ['tag', 'programme', 'author', 'location'].filter((k) => params[k]).map((k) => ({ key: k, op: 'is', value: params[k] }));
  if (params.shot_from) out.push({ key: 'shot_date', op: 'gte', value: params.shot_from });
  if (params.shot_to) out.push({ key: 'shot_date', op: 'lte', value: params.shot_to });
  for (const pair of [params.field, ...String(params.bools || '').split(';')]) {
    const [k, ...rest] = String(pair || '').split('=');
    if (k.trim() && rest.join('=').trim()) out.push({ key: `f.${k.trim()}`, op: 'is', value: rest.join('=').trim() });
  }
  return out;
}

/** Durée saisie en secondes : « 1:30:00 », « 05:00 » (min:s) ou « 5 » (minutes). null si illisible. Fonction pure (testée). */
export function parseDuration(text) {
  const raw = String(text || '').trim();
  if (/^\d+([.,]\d+)?$/.test(raw)) return Math.round(Number(raw.replace(',', '.')) * 60);
  if (!/^\d+(:[0-5]?\d){1,2}$/.test(raw)) return null;
  return raw.split(':').reduce((total, part) => total * 60 + Number(part), 0);
}

const pad = (n) => String(n).padStart(2, '0');
const localDay = (iso) => { const d = new Date(iso); return Number.isNaN(d.getTime()) ? '' : `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; };
const frDay = (day) => day.split('-').reverse().join('/');

/** Texte d'un critère pour les pastilles : « Résolution au moins Full HD (1080 lignes) ». Fonction pure (testée). */
export function criterionLabel(c, fields = FIELDS) {
  const f = fields.find((x) => x.key === c.key);
  const op = [...(f?.ops || []), ...IS, ...TEXT, ...COMPARE, ...DATES].find(([k]) => k === c.op)?.[1] || c.op;
  if (!f) return `${c.key.replace(/^f\./, '')} ${translate(op)} ${c.value}`;
  const choice = f.options?.find(([v]) => v === c.value)?.[1];
  const value = choice ? translate(choice) : { duration: () => formatClock(Number(c.value)), size: () => formatBytes(Number(c.value)),
    date: () => frDay(c.value), moment: () => frDay(localDay(c.value)) }[f.input]?.() ?? c.value;
  return `${translate(f.label)} ${translate(op)} ${value}`;
}

/** Lignes de critères. Renvoie { node, read() } ; read() : `where`, ou null si une valeur est à corriger (signalée). */
export function criteriaBuilder({ criteria = [], defs = [] }) {
  const fields = criterionFields(defs);
  const list = h('ul', { class: 'criteria' });
  const rows = new Set();
  let serial = 0;
  const addRow = (c = null, focus = false) => {
    const n = ++serial;
    const field = h('select', { 'aria-label': 'Champ', 'data-enter-submits': '' }, h('option', { value: '' }, '— Choisir un champ —'),
      fields.map((f) => h('option', { value: f.key, selected: f.key === c?.key }, f.label)),
      c && !fields.some((f) => f.key === c.key) ? h('option', { value: c.key, selected: true }, c.key.replace(/^f\./, '')) : null);
    const host = h('span', { class: 'criterion-rest' });
    const row = { read: () => null };
    const draw = (cur) => {
      const f = fields.find((x) => x.key === field.value) || (field.value ? { key: field.value, ops: IS } : null);
      if (!f) { replace(host); row.read = () => null; return; }
      const op = h('select', { 'aria-label': 'Condition', 'data-enter-submits': '' }, f.ops.map(([v, l]) => h('option', { value: v, selected: v === cur?.op }, l)));
      const start = !cur ? '' : f.input === 'duration' ? formatClock(Number(cur.value)) : f.input === 'size' ? String(+(Number(cur.value) / GO).toFixed(3)).replace('.', ',')
        : f.input === 'moment' ? localDay(cur.value) : cur.value;
      const options = f.options && cur && !f.options.some(([v]) => v === cur.value) ? [...f.options, [cur.value, cur.value]] : f.options;
      const value = options ? h('select', { 'aria-label': 'Valeur', id: `crit-${n}`, 'data-enter-submits': '' }, options.map(([v, l]) => h('option', { value: v, selected: v === cur?.value }, l)))
        : h('input', { 'aria-label': 'Valeur', id: `crit-${n}`, type: f.input === 'date' || f.input === 'moment' ? 'date' : 'text', value: start, autocomplete: 'off', maxlength: '500',
          placeholder: { duration: 'h:min:s ou minutes', size: 'en Go' }[f.input] || null });
      replace(host, op, h('span', { class: 'criterion-value' }, value));
      row.read = () => {
        let v = value.value.trim();
        if (!v) return null;
        if (f.input === 'duration') { v = parseDuration(v); if (v === null) { markInvalid(value, 'Durée attendue : 1:30:00, 05:00 ou un nombre de minutes.'); return false; } }
        if (f.input === 'size') { v = Number(v.replace(',', '.')); if (!Number.isFinite(v) || v < 0) { markInvalid(value, 'Taille attendue en Go, par exemple 1,5.'); return false; } v = Math.round(v * GO); }
        if (f.input === 'moment') v = new Date(`${v}T00:00:00`).toISOString();   // minuit à l'heure du poste
        return { key: f.key, op: op.value, value: String(v) };
      };
    };
    const item = h('li', { class: 'criterion' }, field, host,
      h('button', { type: 'button', class: 'btn btn-quiet btn-icon', 'aria-label': 'Retirer ce critère', title: 'Retirer ce critère',
        onclick: () => { rows.delete(row); item.remove(); if (!rows.size) addRow(); } }, icon('close', { size: 15 })));
    field.addEventListener('change', () => draw(null));
    draw(c);
    rows.add(row);
    list.append(item);
    if (focus) field.focus();
  };
  if (criteria.length) criteria.forEach((c) => addRow(c)); else addRow();
  const node = h('div', { class: 'criteria-box' }, list,
    h('button', { type: 'button', class: 'btn btn-small', onclick: () => addRow(null, true) }, icon('plus', { size: 14 }), 'Ajouter un critère'),
    h('p', { class: 'help' }, 'Un média doit remplir tous les critères. Majuscules et accents indifférents. « N’est pas » garde aussi les médias où le champ est vide.'));
  return { node, read: () => {
    const found = [...rows].map((r) => r.read());
    return found.includes(false) ? null : formatWhere(found.filter(Boolean)) || '';
  } };
}
