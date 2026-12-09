// Planification des enregistrements SRT (page Ingest) : formulaire (dialogue) et fonctions pures testées.
// L'API refait tous les contrôles (droits, conflits, dates) ; ici, saisie guidée et messages par champ.
import { announce, busy, confirmDialog, formMessage, h, markInvalid, openDialog } from './dom.js';
import { validateMetadata } from './metadata.js';
import { LOCALE } from './i18n.js';

const MIN = 60_000;
export const SNAP_MINUTES = 5;
export const REPEATS = { none: 'Une seule fois', daily: 'Chaque jour', weekdays: 'Du lundi au vendredi', weekly: 'Certains jours de la semaine' };
export const WEEKDAYS = ['Lundi', 'Mardi', 'Mercredi', 'Jeudi', 'Vendredi', 'Samedi', 'Dimanche'];
export const SLOT_STATES = {
  planned: 'Planifié', waiting: 'En attente du flux', recording: 'En enregistrement', done: 'Enregistré',
  failed: 'En échec', missed: 'Manqué (aucun flux)', skipped: 'Annulé',
};

const pad = (n) => String(n).padStart(2, '0');
/** Date et heure locales d'un instant, au format des champs date et time. */
export function localParts(t) {
  const d = new Date(t);
  return { date: `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`, time: `${pad(d.getHours())}:${pad(d.getMinutes())}` };
}

/** Plage glissée sur la timeline (instants) : arrondie à SNAP_MINUTES, dans l'ordre, au moins SNAP_MINUTES. */
export function snapRange(a, b, step = SNAP_MINUTES) {
  const q = step * MIN;
  let start = Math.round(Math.min(a, b) / q) * q;
  let end = Math.round(Math.max(a, b) / q) * q;
  if (end - start < q) end = start + q;
  return { start, end };
}

/** Texte court d'une répétition (« Chaque jour », « Mar., Ven. jusqu'au 31/12/2026 »…). */
export function repeatText(x) {
  if (!x || x.repeat === 'none') return REPEATS.none;
  const base = x.repeat === 'weekly' ? (x.repeat_days || []).map((d) => `${WEEKDAYS[d].slice(0, 3)}.`).join(', ') : REPEATS[x.repeat];
  return x.repeat_until ? `${base} jusqu’au ${x.repeat_until.split('-').reverse().join('/')}` : base;
}

/**
 * Valeurs du formulaire → corps de l'API, ou erreurs par champ. Heures locales (fuseau du navigateur) ; une fin
 * avant le début signifie le lendemain (créneau de nuit). Retour : { body } ou { errors: { champ: message } }.
 */
export function scheduleBody(v, timezone = Intl.DateTimeFormat().resolvedOptions().timeZone) {
  const errors = {};
  const title = (v.title || '').split(/\s+/).filter(Boolean).join(' ');
  if (!title) errors.title = 'Saisissez un titre (il sert de titre au média enregistré).';
  if (!v.source_id) errors.source_id = 'Choisissez la source à enregistrer.';
  if (!/^\d{4}-\d{2}-\d{2}$/.test(v.date || '')) errors.date = 'Choisissez la date du créneau.';
  if (!/^\d{2}:\d{2}$/.test(v.start || '')) errors.start = 'Heure de début attendue (hh:mm).';
  if (!/^\d{2}:\d{2}$/.test(v.end || '')) errors.end = 'Heure de fin attendue (hh:mm).';
  const days = (v.repeat_days || []).map(Number);
  if (v.repeat === 'weekly' && !days.length) errors.repeat_days = 'Cochez au moins un jour.';
  const margin = (k) => {
    const n = Number(v[k] || 0);
    if (!Number.isInteger(n) || n < 0 || n > 10) errors[k] = 'Entre 0 et 10 minutes.';
    return n * 60;
  };
  const pre = margin('pre_roll'), post = margin('post_roll');
  const meta = validateMetadata(v.metadata || []);
  if (meta.errors.length) errors.metadata = meta.errors[0].message;
  if (Object.keys(errors).length) return { errors };
  const start = new Date(`${v.date}T${v.start}`);
  let end = new Date(`${v.date}T${v.end}`);
  if (end <= start) end = new Date(end.getTime() + 24 * 60 * MIN);       // fin le lendemain
  if (v.repeat !== 'none' && v.repeat_until && v.repeat_until < v.date) {
    return { errors: { repeat_until: 'La fin de la répétition précède le premier créneau.' } };
  }
  return { body: {
    source_id: v.source_id, title, starts_at: start.toISOString(), ends_at: end.toISOString(), timezone,
    repeat: v.repeat || 'none', repeat_days: v.repeat === 'weekly' ? days : [],
    repeat_until: v.repeat !== 'none' && v.repeat_until ? v.repeat_until : null,
    pre_roll_seconds: pre, post_roll_seconds: post, folder_id: v.folder_id || null, custom_metadata: meta.items,
  } };
}

/** Corps de l'API pour une planification existante dont le créneau est décalé (dStart, dEnd en ms). */
export function scheduleFromRule(x, dStart = 0, dEnd = 0) {
  return {
    source_id: x.source_id, title: x.title, timezone: x.timezone,
    starts_at: new Date(Date.parse(x.starts_at) + dStart).toISOString(), ends_at: new Date(Date.parse(x.ends_at) + dEnd).toISOString(),
    repeat: x.repeat, repeat_days: x.repeat_days || [], repeat_until: x.repeat_until || null,
    pre_roll_seconds: x.pre_roll_seconds, post_roll_seconds: x.post_roll_seconds, folder_id: x.folder_id || null,
    custom_metadata: x.custom_metadata || [],
  };
}

/** « Annuler ce créneau » possible : série, occurrence pas encore terminée. */
export const canSkip = (x, occ) => Boolean(occ && x.repeat !== 'none' && ['planned', 'waiting', 'recording'].includes(occ.state));

/** Annule une occurrence (confirmation). Utilisé par le formulaire et le menu contextuel de la timeline. */
export async function skipOccurrence({ api, x, occ, onDone }) {
  const ok = await confirmDialog({ title: `Annuler le créneau du ${new Date(occ.start).toLocaleString(LOCALE, { dateStyle: 'short', timeStyle: 'short' })} ?`,
    confirmLabel: 'Annuler ce créneau', message: `« ${x.title} » : seul ce créneau est annulé, les suivants restent prévus.`,
    consequences: occ.state === 'recording' ? ['L’enregistrement en cours se termine et part dans la médiathèque.'] : [] });
  if (!ok) return;
  try { await api.skipIngestOccurrence(x.id, occ.start); onDone?.(`Créneau annulé : « ${x.title} ».`); } catch (err) { onDone?.(`Annulation impossible : ${err.message}`, true); }
}

/** Supprime une planification (confirmation). */
export async function deleteSchedule({ api, x, onDone }) {
  const ok = await confirmDialog({ title: `Supprimer la planification « ${x.title} » ?`, confirmLabel: 'Supprimer la planification',
    consequences: [x.repeat === 'none' ? 'Le créneau ne sera pas enregistré.' : 'Tous les créneaux à venir sont supprimés.',
      'Un enregistrement en cours se termine et part dans la médiathèque ; les médias déjà enregistrés sont conservés.'] });
  if (!ok) return;
  try { await api.deleteIngestSchedule(x.id); onDone?.(`Planification supprimée : « ${x.title} ».`); } catch (err) { onDone?.(`Suppression impossible : ${err.message}`, true); }
}

/**
 * Dialogue de création / modification. initial : { source_id, start, end } (glisser sur la timeline) ou
 * { schedule, occurrence } (créneau cliqué). sources : sources SRT (seules celles où can_record est vrai sont
 * proposées) ; folders : [{ id, label }]. onDone(message) après enregistrement, suppression ou annulation.
 */
export function scheduleDialog({ api, sources, folders, initial = {}, onDone }) {
  const x = initial.schedule || null;
  const occ = initial.occurrence || null;
  const editable = !x || x.can_edit;
  const usable = sources.filter((s) => s.rec_supported && (s.can_record || s.id === x?.source_id));
  const now = Date.now();
  const from = x ? Date.parse(x.starts_at) : initial.start ?? Math.ceil(now / (15 * MIN)) * 15 * MIN;
  const to = x ? Date.parse(x.ends_at) : initial.end ?? from + 30 * MIN;
  const id = (n) => `sch-${n}`;
  const fld = (label, control, help) => h('div', { class: 'field' }, h('label', { for: control.id }, label), control,
    help ? h('p', { class: 'help', id: `${control.id}-help` }, help) : null);
  const ro = editable ? {} : { disabled: true };
  const title = h('input', { id: id('title'), type: 'text', maxlength: '200', value: x?.title ?? '', placeholder: 'JT de 13 h', autocomplete: 'off', ...ro });
  const source = h('select', { id: id('source_id'), ...ro }, usable.length > 1 || !usable.length ? h('option', { value: '' }, '— Choisir une source —') : null,
    usable.map((s) => h('option', { value: s.id, selected: (x?.source_id ?? initial.source_id) === s.id }, s.name)));
  const date = h('input', { id: id('date'), type: 'date', value: localParts(from).date, ...ro });
  const start = h('input', { id: id('start'), type: 'time', value: localParts(from).time, ...ro });
  const end = h('input', { id: id('end'), type: 'time', value: localParts(to).time, ...ro });
  const repeat = h('select', { id: id('repeat'), ...ro }, Object.entries(REPEATS).map(([k, label]) => h('option', { value: k, selected: (x?.repeat ?? 'none') === k }, label)));
  const dayBoxes = WEEKDAYS.map((label, i) => h('label', { class: 'check' },
    h('input', { type: 'checkbox', value: String(i), checked: (x?.repeat_days ?? [new Date(from).getDay() === 0 ? 6 : new Date(from).getDay() - 1]).includes(i), ...ro }), label.slice(0, 3)));
  const days = h('fieldset', { class: 'sch-days', id: id('repeat_days') }, h('legend', {}, 'Jours'), dayBoxes);
  const until = h('input', { id: id('repeat_until'), type: 'date', value: x?.repeat_until ?? '', ...ro });
  const untilField = fld('Jusqu’au (inclus, vide : sans fin)', until);
  const pre = h('input', { id: id('pre_roll'), type: 'number', min: '0', max: '10', step: '1', inputmode: 'numeric', value: String((x?.pre_roll_seconds ?? 0) / 60), ...ro });
  const post = h('input', { id: id('post_roll'), type: 'number', min: '0', max: '10', step: '1', inputmode: 'numeric', value: String((x?.post_roll_seconds ?? 0) / 60), ...ro });
  const folder = h('select', { id: id('folder_id'), ...ro }, h('option', { value: '' }, 'Dossier de destination de la source'),
    folders.map((f) => h('option', { value: f.id, selected: x?.folder_id === f.id }, f.label)));
  const metaRows = h('div', { class: 'sch-meta', id: id('metadata') });
  const addMeta = (k = '', v = '') => {
    const n = metaRows.children.length;
    const row = h('div', { class: 'sch-meta-row' },
      h('input', { type: 'text', 'aria-label': `Clé ${n + 1}`, placeholder: 'Clé', value: k, maxlength: '64', ...ro }),
      h('input', { type: 'text', 'aria-label': `Valeur ${n + 1}`, placeholder: 'Valeur', value: v, maxlength: '2000', ...ro }),
      editable ? h('button', { type: 'button', class: 'btn btn-small', 'aria-label': `Retirer la ligne ${n + 1}`, onclick: () => row.remove() }, 'Retirer') : null);
    metaRows.append(row);
    return row;
  };
  (x?.custom_metadata ?? []).forEach((m) => addMeta(m.key, m.value));
  const msg = h('div', { 'aria-live': 'polite' });
  const sync = () => {
    days.hidden = repeat.value !== 'weekly';
    untilField.hidden = repeat.value === 'none';
  };
  repeat.addEventListener('change', sync);
  sync();
  const inputs = { title, source_id: source, date, start, end, repeat, repeat_days: days, repeat_until: until, pre_roll: pre, post_roll: post,
    pre_roll_seconds: pre, post_roll_seconds: post, folder_id: folder, metadata: metaRows, custom_metadata: metaRows, starts_at: start, ends_at: end, timezone: start };
  const showErrors = (errors) => {
    for (const el of dialog.querySelectorAll('[aria-invalid]')) el.removeAttribute('aria-invalid');
    for (const el of dialog.querySelectorAll('.field-error')) el.remove();
    let first = null;
    for (const [k, message] of Object.entries(errors)) {
      if (k === 'metadata' || k === 'custom_metadata') metaSet.open = true;
      const el = inputs[k] || title;
      markInvalid(el, message);
      first ||= el;
    }
    (first?.matches('fieldset, div') ? first.querySelector('input') : first)?.focus();
  };
  const values = () => ({ title: title.value, source_id: source.value, date: date.value, start: start.value, end: end.value,
    repeat: repeat.value, repeat_days: dayBoxes.map((l) => l.firstChild).filter((c) => c.checked).map((c) => Number(c.value)),
    repeat_until: until.value, pre_roll: pre.value, post_roll: post.value, folder_id: folder.value,
    metadata: [...metaRows.children].map((r) => ({ key: r.children[0].value, value: r.children[1].value })) });
  const save = h('button', { type: 'button', class: 'btn btn-primary', 'data-key': 'sch-save', onclick: async () => {
    const got = scheduleBody(values());
    if (got.errors) { showErrors(got.errors); formMessage(msg, 'error', 'Corrigez les champs signalés.'); return; }
    busy(save, true, 'Enregistrement…');
    try {
      await (x ? api.updateIngestSchedule(x.id, got.body) : api.createIngestSchedule(got.body));
      dialog.close('done');
      const text = `${x ? 'Planification modifiée' : 'Enregistrement planifié'} : « ${got.body.title} ».`;
      announce(text);
      onDone?.(text);
    } catch (err) {
      busy(save, false);
      if (err.fields) showErrors(err.fields);
      formMessage(msg, 'error', err.fields ? Object.values(err.fields)[0] : `Enregistrement impossible : ${err.message}`);
    }
  } }, x ? 'Enregistrer les modifications' : 'Planifier');
  const extra = [];
  if (x && editable) {
    if (canSkip(x, occ)) {
      extra.push(h('button', { type: 'button', class: 'btn', 'data-key': 'sch-skip', onclick: () => { dialog.close('skip'); skipOccurrence({ api, x, occ, onDone }); } }, 'Annuler ce créneau'));
    }
    extra.push(h('button', { type: 'button', class: 'btn btn-danger', 'data-key': 'sch-delete', onclick: () => { dialog.close('delete'); deleteSchedule({ api, x, onDone }); } }, 'Supprimer…'));
  }
  const cancel = h('button', { type: 'button', class: 'btn', onclick: () => dialog.close('cancel') }, editable ? 'Annuler' : 'Fermer');
  // Tout le formulaire tient dans le dialogue, sans barre de défilement : champs groupés par ligne, aides réunies
  // en une ligne, métadonnées repliées (ouvertes si la planification en a).
  const metaCount = () => metaRows.children.length;
  const metaSet = h('details', { class: 'sch-meta-set', open: metaCount() > 0 },
    h('summary', {}, 'Métadonnées du média (facultatif)'), metaRows,
    editable ? h('button', { type: 'button', class: 'btn btn-small', onclick: () => addMeta().querySelector('input').focus() }, '+ Ajouter une métadonnée') : null);
  const body = h('div', { class: 'sch-form' },
    !editable ? h('p', { class: 'help' }, 'Lecture seule : droit « Ingest : enregistrer » et droit de dépôt sur le dossier requis pour modifier.') : null,
    !usable.length && !x ? h('p', { class: 'field-error' }, 'Aucune source SRT où vous pouvez enregistrer.') : null,
    h('div', { class: 'sch-line sch-main' }, fld('Titre du média', title), fld('Source', source), fld('Dossier du média', folder)),
    h('div', { class: 'sch-line' }, fld('Date', date), fld('Début', start), fld('Fin', end), fld('Marge avant (min)', pre), fld('Marge après (min)', post)),
    h('div', { class: 'sch-line sch-repeat' }, fld('Répéter', repeat), days, untilField),
    metaSet,
    h('p', { class: 'help' }, `Heures locales (${Intl.DateTimeFormat().resolvedOptions().timeZone}) : une répétition garde la même heure, changement d’heure compris. Fin avant le début : le lendemain. La date est ajoutée au titre du média. Sur la timeline, glissez un bord du créneau pour le rallonger ou le raccourcir.`),
    msg);
  const dialog = openDialog({ title: x ? (editable ? 'Modifier la planification' : 'Planification') : 'Planifier un enregistrement',
    body, actions: [...extra, cancel, editable && (usable.length || x) ? save : null].filter(Boolean) });
  dialog.classList.add('dialog-wide');
  (editable ? title : cancel).focus();
  return dialog;
}
