// Paramètres → « Champs de métadonnées » (administrateurs) : champs TV standards et champs ajoutés (texte, texte long,
// nombre, date, liste de choix, mots-clés), obligatoires ou non, ordre d'affichage, archivage (valeurs conservées),
// suppression d'un champ jamais renseigné. L'API refait tous les contrôles.
import { announce, busy, confirmDialog, errorState, formMessage, h, loadingState, markInvalid, replace } from './dom.js';
import { FIELD_TYPES } from './fields.js';

const typeLabel = (t) => (FIELD_TYPES.find(([k]) => k === t) || [t, t])[1];

/** Clé proposée à partir du libellé : « N° de sujet » → « n_de_sujet ». Fonction pure (testée). */
export function slugify(label) {
  const base = String(label || '').normalize('NFKD').replace(/[̀-ͯ]/g, '').replace(/œ/gi, 'oe').replace(/æ/gi, 'ae')
    .toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '');
  const key = /^[a-z]/.test(base) ? base : `champ_${base}`;
  return key.slice(0, 40).replace(/_+$/, '');
}

/** Choix saisis un par ligne → liste sans lignes vides. */
export const parseChoices = (text) => String(text || '').split('\n').map((c) => c.trim()).filter(Boolean);

export function fieldsAdmin({ api, signal }) {
  const msg = h('div', { 'aria-live': 'polite' });
  const host = h('div');
  const formHost = h('div');
  const node = h('section', { class: 'card', 'aria-labelledby': 'h-fields' },
    h('h2', { id: 'h-fields' }, 'Champs de métadonnées'),
    h('p', { class: 'help' }, 'Informations de production saisies sur la fiche de chaque média et utilisées par la recherche. '
      + 'Les champs standards ne peuvent pas être supprimés (archivez-les s’ils ne servent pas). Un champ archivé est masqué : '
      + 'ses valeurs sont conservées et réapparaissent si vous le réactivez.'),
    msg, h('div', { class: 'actions' }, h('button', { type: 'button', class: 'btn btn-primary requires-online', id: 'field-new', onclick: () => openForm() }, 'Ajouter un champ')),
    formHost, host);
  let fields = [];

  const save = async (button, fn, text) => {
    busy(button, true, 'Patientez…');
    try { await fn(); formMessage(msg, 'ok', text); announce(text); } catch (err) { formMessage(msg, 'error', err.message); }
    await load();
  };

  const openForm = (f = null) => {
    const creating = !f;
    const id = (n) => `fa-${n}`;
    const label = h('input', { type: 'text', id: id('label'), maxlength: '80', value: f?.label ?? '' });
    const key = h('input', { type: 'text', id: id('key'), maxlength: '40', value: f?.key ?? '', class: 'mono', disabled: !creating,
      'aria-describedby': id('key-help') });
    let keyTouched = !creating;
    key.addEventListener('input', () => { keyTouched = true; });
    label.addEventListener('input', () => { if (!keyTouched) key.value = slugify(label.value); });
    const typeLocked = f && (f.builtin || f.used_by > 0);
    const type = h('select', { id: id('type'), disabled: typeLocked, 'aria-describedby': typeLocked ? id('type-help') : null },
      FIELD_TYPES.map(([v, l]) => h('option', { value: v, selected: v === (f?.type ?? 'text') }, l)));
    const choices = h('textarea', { id: id('choices'), rows: '4', 'aria-describedby': id('choices-help') });
    choices.value = (f?.choices || []).join('\n');
    const choicesField = h('div', { class: 'field' }, h('label', { for: choices.id }, 'Choix proposés', h('span', { class: 'req' }, ' *')), choices,
      h('p', { class: 'help', id: id('choices-help') }, 'Un choix par ligne. Un choix encore utilisé par des médias ne peut pas être retiré.'));
    const syncType = () => { choicesField.hidden = type.value !== 'choice'; };
    type.addEventListener('change', syncType);
    const required = h('input', { type: 'checkbox', id: id('required'), checked: Boolean(f?.required) });
    const help = h('input', { type: 'text', id: id('help'), maxlength: '200', value: f?.help ?? '' });
    const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, creating ? 'Ajouter le champ' : 'Enregistrer');
    const formMsg = h('div', { 'aria-live': 'polite' });
    const inputs = { label, key, type, choices, help };
    const form = h('form', { class: 'card fields-admin-form', novalidate: true, 'aria-labelledby': 'h-field-form' },
      h('h3', { id: 'h-field-form' }, creating ? 'Nouveau champ' : `Modifier « ${f.label} »`), formMsg,
      h('div', { class: 'form-grid' },
        h('div', { class: 'field' }, h('label', { for: label.id }, 'Libellé', h('span', { class: 'req' }, ' *')), label),
        h('div', { class: 'field' }, h('label', { for: key.id }, 'Clé'), key,
          h('p', { class: 'help', id: id('key-help') }, creating ? 'Identifiant stable (API, recherche « clé=valeur ») : minuscules, chiffres et _. Non modifiable ensuite.'
            : 'Non modifiable.')),
        h('div', { class: 'field' }, h('label', { for: type.id }, 'Type'), type,
          typeLocked ? h('p', { class: 'help', id: id('type-help') }, f.builtin ? 'Type d’un champ standard : non modifiable.'
            : `Déjà renseigné sur ${f.used_by} média(s) : type non modifiable.`) : null),
        h('div', { class: 'field' }, h('label', { for: help.id }, 'Aide affichée sous le champ'), help)),
      choicesField,
      h('div', { class: 'field field-check' }, required, h('label', { for: required.id }, 'Obligatoire (vérifié à l’enregistrement de la fiche ; le dépôt reste possible)')),
      h('div', { class: 'actions' }, submit, h('button', { type: 'button', class: 'btn', onclick: () => { replace(formHost); node.querySelector(creating ? '#field-new' : `[data-edit="${f.id}"]`)?.focus(); } }, 'Annuler')));
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      form.querySelectorAll('.field-error').forEach((x) => x.remove());
      form.querySelectorAll('[aria-invalid]').forEach((x) => x.removeAttribute('aria-invalid'));
      const errs = {};
      if (!label.value.trim()) errs.label = 'Saisissez un libellé.';
      if (creating && !/^[a-z][a-z0-9_]{1,39}$/.test(key.value.trim())) errs.key = '2 à 40 caractères : minuscules sans accent, chiffres et _, en commençant par une lettre.';
      if (type.value === 'choice' && !parseChoices(choices.value).length) errs.choices = 'Saisissez au moins un choix.';
      const show = (errors, prefix) => {
        for (const [k, m] of Object.entries(errors)) if (inputs[k]) markInvalid(inputs[k], m);
        formMessage(formMsg, 'error', `${prefix} : ${Object.keys(errors).length} erreur(s) à corriger.`);
        form.querySelector('[aria-invalid="true"]')?.focus();
      };
      if (Object.keys(errs).length) { show(errs, 'Champ non enregistré'); return; }
      const body = { label: label.value, required: required.checked, help: help.value };
      if (type.value === 'choice') body.choices = parseChoices(choices.value);
      if (creating) Object.assign(body, { key: key.value.trim(), type: type.value });
      else if (!typeLocked && type.value !== f.type) body.type = type.value;
      busy(submit, true, 'Enregistrement…');
      try {
        const saved = creating ? await api.createMetadataField(body) : await api.updateMetadataField(f.id, body);
        replace(formHost);
        const text = creating ? `Champ « ${saved.label} » ajouté : il apparaît sur la fiche de chaque média.` : `Champ « ${saved.label} » enregistré.`;
        formMessage(msg, 'ok', text);
        announce(text);
        await load();
      } catch (err) {
        busy(submit, false);
        if (err.fields) show(err.fields, 'Champ refusé par le serveur');
        else formMessage(formMsg, 'error', `Champ non enregistré : ${err.message}`);
      }
    });
    replace(formHost, form);
    syncType();
    label.focus();
  };

  const row = (f, i, list) => {
    const move = (delta, text) => h('button', { type: 'button', class: 'btn btn-small btn-quiet requires-online', 'data-key': `move-${delta}-${f.id}`,
      disabled: i + delta < 0 || i + delta >= list.length, 'aria-label': `${text} « ${f.label} »`,
      // rang du voisin dans l'ordre global (champs archivés compris) : le serveur insère à ce rang
      onclick: (e) => save(e.currentTarget, () => api.updateMetadataField(f.id, { position: list[i + delta].position }), `« ${f.label} » déplacé.`) }, delta < 0 ? '↑' : '↓');
    const archive = h('button', { type: 'button', class: 'btn btn-small requires-online', onclick: async (e) => {
      const btn = e.currentTarget;
      if (f.active) {
        const ok = await confirmDialog({ title: `Archiver le champ « ${f.label} » ?`, message: 'Le champ n’apparaîtra plus sur les fiches ni dans la recherche.',
          consequences: [f.used_by ? `Les valeurs saisies sur ${f.used_by} média(s) sont conservées et réapparaîtront si vous le réactivez.` : 'Aucun média n’a de valeur pour ce champ.'],
          confirmLabel: 'Archiver' });
        if (!ok) return;
      }
      await save(btn, () => api.updateMetadataField(f.id, { active: !f.active }), f.active ? `Champ « ${f.label} » archivé.` : `Champ « ${f.label} » réactivé.`);
    } }, f.active ? 'Archiver' : 'Réactiver');
    const del = !f.builtin && !f.used_by ? h('button', { type: 'button', class: 'btn btn-small btn-danger requires-online', onclick: async (e) => {
      const btn = e.currentTarget;
      const ok = await confirmDialog({ title: `Supprimer le champ « ${f.label} » ?`, message: 'Le champ est supprimé définitivement.',
        consequences: ['Aucun média n’a de valeur pour ce champ : aucune donnée n’est perdue.'], confirmLabel: 'Supprimer' });
      if (ok) await save(btn, () => api.deleteMetadataField(f.id), `Champ « ${f.label} » supprimé.`);
    } }, 'Supprimer') : null;
    return h('tr', { class: f.active ? null : 'is-archived' },
      h('td', {}, h('span', { class: 'order-buttons' }, move(-1, 'Monter'), move(1, 'Descendre'))),
      h('th', { scope: 'row' }, f.label, f.builtin ? h('span', { class: 'badge badge-pending' }, 'Standard') : null,
        f.required ? h('span', { class: 'badge badge-warn' }, 'Obligatoire') : null),
      h('td', { class: 'mono' }, f.key),
      h('td', {}, typeLabel(f.type), f.type === 'choice' ? h('span', { class: 'help' }, ` (${(f.choices || []).length} choix)`) : ''),
      h('td', { class: 'num' }, String(f.used_by ?? '—')),
      h('td', {}, f.active ? h('span', { class: 'badge badge-ok' }, 'Actif') : h('span', { class: 'badge badge-pending' }, 'Archivé')),
      h('td', {}, h('span', { class: 'actions' }, h('button', { type: 'button', class: 'btn btn-small', 'data-edit': f.id, onclick: () => openForm(f) }, 'Modifier'), archive, del)));
  };

  async function load() {
    try { fields = await api.metadataFields(signal, true); } catch (err) {
      if (signal?.aborted) return;
      replace(host, errorState(err, { onRetry: load, what: 'les champs de métadonnées' }));
      return;
    }
    const active = fields.filter((f) => f.active);
    const archived = fields.filter((f) => !f.active);
    replace(host, h('div', { class: 'table-wrap' }, h('table', { class: 'fields-table' },
      h('caption', {}, `${active.length} champ${active.length > 1 ? 's' : ''} actif${active.length > 1 ? 's' : ''}${archived.length ? `, ${archived.length} archivé${archived.length > 1 ? 's' : ''}` : ''}`),
      h('thead', {}, h('tr', {}, ['Ordre', 'Libellé', 'Clé', 'Type', 'Médias renseignés', 'État', 'Actions'].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', {}, active.map((f, i) => row(f, i, active)), archived.map((f, i) => row(f, i, archived))))));
  }
  replace(host, loadingState('Chargement des champs…'));
  load();
  return node;
}
