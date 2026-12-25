// Paramètres → « Profils d'encodage » : profils personnels, avec les réglages de la brique « Transcoder ». Ils apparaissent
// dans sa liste « Profil » et dans le « Format de sortie » des briques qui réencodent l'image.
import { paramChoices, paramVisible, setParam } from './brick-params.js';
import { announce, busy, confirmDialog, errorState, formMessage, h, loadingState, replace } from './dom.js';
import { icon } from './icons.js';

/** Résumé d'un profil : « MP4 · H.264 · 8 000 kbit/s · 1080p · AAC ». Fonction pure (testée). */
export function profileSummary(params, values) {
  const brick = Object.fromEntries(params.map((p) => [p.key, p]));
  const label = (key) => brick[key]?.choices?.[values[key]] ?? values[key];
  const seen = (key) => brick[key] && paramVisible(brick[key], values);
  const own = { prores: 'prores_profile', dnxhr: 'dnxhr_profile' }[values.video_codec];
  const rate = seen('video_bitrate') && (['bitrate', 'cbr'].includes(values.rate_control) || values.video_codec === 'mpeg2') ? `${values.rate_control === 'cbr' ? 'CBR' : 'VBR'} ${values.video_bitrate} kbit/s`
    : seen('crf') ? `CRF ${values.crf}` : '';
  const size = !seen('resolution') || values.resolution === 'keep' ? '' : values.resolution === 'custom' ? `${values.width} × ${values.height}` : label('resolution');
  const gop = seen('gop') && Number(values.gop) > 0 ? `GOP ${values.gop}` : '';
  return [label('container'), label('video_codec'), own ? label(own) : '', rate, gop, size, seen('fps') && values.fps !== 'keep' ? `${label('fps')} i/s` : '',
    label('audio_codec'), seen('loudness') && values.loudness !== 'none' ? label('loudness') : ''].filter(Boolean).join(' · ');
}

export function encodeProfilesCard({ api, signal }) {
  const title = () => h('h2', { id: 'h-eprof' }, 'Profils d’encodage');
  const card = h('section', { class: 'card', 'aria-labelledby': 'h-eprof' }, title(), loadingState());
  const msg = h('div', { 'aria-live': 'polite' });
  let data = { items: [], params: [], builtin: [] };
  let draft = null;                     // profil en cours : { id (null : nouveau), name, values, errors }
  const done = (text) => { formMessage(msg, 'ok', text); announce(text); };
  const load = async () => { data = await api.encodeProfiles(signal); if (!signal.aborted) draw(); };
  const defaults = () => Object.fromEntries(data.params.filter((p) => p.default !== undefined).map((p) => [p.key, p.default]));
  const open = (next) => { draft = { errors: {}, ...next, values: { ...defaults(), ...next.values } }; replace(msg); draw(); document.getElementById('eprof-name')?.focus(); };

  const control = (p, id) => {
    const value = draft.values[p.key];
    const set = (v, redraw = false) => { draft.values = setParam({ params: data.params }, draft.values, p.key, v); if (redraw) { draw(); document.getElementById(id)?.focus(); } };
    if (p.type === 'bool') { const box = h('input', { type: 'checkbox', id, checked: Boolean(value), onchange: () => set(box.checked) }); return box; }
    if (p.type === 'number') {
      const inp = h('input', { type: 'number', id, min: p.min, max: p.max, value: value ?? '', oninput: () => set(inp.value === '' ? null : Number(inp.value)) });
      return inp;
    }
    const sel = h('select', { id, onchange: () => set(sel.value, true) },
      paramChoices(p, draft.values).map(([k, label]) => h('option', { value: k, selected: k === String(value) }, label)));
    return sel;
  };
  const field = (p) => {
    const id = `eprof-${p.key}`;
    const input = control(p, id);
    const error = draft.errors[p.key] ? h('p', { class: 'field-error' }, draft.errors[p.key]) : null;
    if (error) input.setAttribute('aria-invalid', 'true');
    return p.type === 'bool' ? h('div', { class: 'field field-check' }, h('label', { for: id }, input, ` ${p.label}`), error)
      : h('div', { class: 'field' }, h('label', { for: id }, p.label), input, error);
  };

  const form = () => {
    const name = h('input', { type: 'text', id: 'eprof-name', maxlength: '100', required: true, value: draft.name, placeholder: 'ex. Livraison web 8 Mb/s', oninput: () => { draft.name = name.value; } });
    const base = h('select', { id: 'eprof-base', onchange: () => {
      const from = data.builtin.find((x) => x.id === base.value);
      if (!from) return;
      draft.values = { ...defaults(), ...from.values };
      draft.errors = {};
      draw();
    } }, h('option', { value: '' }, '— Reprendre les réglages d’un profil fourni —'), data.builtin.map((x) => h('option', { value: x.id }, x.label)));
    const save = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Enregistrer le profil');
    return h('form', { class: 'eprof-form', novalidate: true, onsubmit: async (e) => {
      e.preventDefault();
      if (!name.value.trim()) { formMessage(msg, 'error', 'Donnez un nom au profil.'); name.focus(); return; }
      busy(save, true, 'Enregistrement…');
      try {
        await api.saveEncodeProfile(draft.id, { name: name.value.trim(), values: draft.values });
        draft = null;
        await load();
        done('Profil enregistré.');
      } catch (err) {
        busy(save, false);
        if (draft && err.fields) { draft.errors = err.fields; draw(); }
        formMessage(msg, 'error', err.fields ? Object.values(err.fields).join(' ; ') : err.message);
      }
    } },
      h('h3', {}, draft.id ? 'Modifier le profil' : 'Nouveau profil'),
      h('div', { class: 'eprof-fields' },
        h('div', { class: 'field' }, h('label', { for: name.id }, 'Nom du profil'), name),
        h('div', { class: 'field' }, h('label', { for: base.id }, 'Point de départ'), base)),
      h('div', { class: 'eprof-fields' }, data.params.filter((p) => paramVisible(p, draft.values)).map(field)),
      draft.used?.length ? h('p', { class: 'help' }, `S’appliquera aux prochains jobs de : ${draft.used.join(', ')}`) : null,
      h('div', { class: 'actions' }, save, h('button', { type: 'button', class: 'btn', onclick: () => { draft = null; replace(msg); draw(); } }, 'Annuler')));
  };

  const row = (x) => {
    const used = x.used_by.length > 0;
    const del = h('button', { type: 'button', class: 'btn btn-small btn-quiet requires-online', disabled: used || null, 'aria-label': `Supprimer le profil ${x.name}`,
      title: used ? 'Employé par un workflow' : 'Supprimer', onclick: async () => {
        if (!(await confirmDialog({ title: `Supprimer « ${x.name} » ?`, confirmLabel: 'Supprimer' }))) return;
        try { await api.deleteEncodeProfile(x.id); await load(); done('Profil supprimé.'); } catch (err) { formMessage(msg, 'error', err.message); }
      } }, icon('trash', { size: 14 }));
    return h('li', { class: 'eprof' },
      h('div', { class: 'eprof-text' }, h('strong', {}, x.name), h('p', { class: 'help' }, profileSummary(data.params, x.values)),
        used ? h('p', { class: 'help' }, `Employé par : ${x.used_by.join(', ')}`) : null,
        x.output ? null : h('p', { class: 'help' }, 'Seulement dans la brique « Transcoder »')),
      h('div', { class: 'eprof-actions' },
        h('button', { type: 'button', class: 'btn btn-small', 'aria-label': `Modifier le profil ${x.name}`, onclick: () => open({ id: x.id, name: x.name, values: x.values, used: x.used_by }) }, icon('edit', { size: 14 }), 'Modifier'),
        h('button', { type: 'button', class: 'btn btn-small btn-ghost', 'aria-label': `Dupliquer le profil ${x.name}`, onclick: () => open({ id: null, name: `${x.name} (copie)`, values: x.values }) }, icon('copy', { size: 14 }), 'Dupliquer'),
        del));
  };

  const draw = () => replace(card, title(),
    h('p', { class: 'help' }, 'Vos propres réglages d’encodage, à choisir dans la brique « Transcoder » et comme format de sortie des autres briques (incrustation, conversion, slate, sous-titres). Modifier un profil s’applique aux prochains jobs de tous les workflows qui l’emploient.'),
    data.items.length ? h('ul', { class: 'eprof-list' }, data.items.filter((x) => x.id !== draft?.id).map(row)) : draft ? null : h('p', { class: 'muted' }, 'Aucun profil personnel.'),
    draft ? form() : h('div', { class: 'actions' }, h('button', { type: 'button', class: 'btn btn-primary', onclick: () => open({ id: null, name: '', values: {} }) }, icon('plus'), 'Nouveau profil')),
    msg);

  load().catch((err) => { if (!signal.aborted) replace(card, title(), errorState(err, { what: 'les profils d’encodage' })); });
  return card;
}
