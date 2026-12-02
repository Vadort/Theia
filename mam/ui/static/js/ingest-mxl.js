// Ingest MXL (Media eXchange Layer, mémoire partagée sur le serveur) : flux découverts dans les domaines configurés,
// formulaire de source (flux vidéo et audio choisis parmi les flux découverts), résumé d'une source. Les droits,
// la validation et la disponibilité du SDK sont vérifiés par l'API ; rien n'est simulé côté interface.
import { announce, busy, formMessage, h, loadingState, markInvalid, replace, stateBox } from './dom.js';
import { icon } from './icons.js';

// --- Logique sans DOM (testée dans tests/ui) ---------------------------------------------------------------

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Flux utilisables : vidéo (obligatoire) et audio (facultatif), par domaine ; actifs d'abord (ordre de l'API). */
export function flowChoices(data) {
  const out = { domains: [], video: [], audio: [] };
  for (const d of data?.domains || []) {
    out.domains.push(d.path);
    for (const f of d.flows || []) {
      if (f.kind === 'video') out.video.push({ ...f, domain: d.path });
      if (f.kind === 'audio') out.audio.push({ ...f, domain: d.path });
    }
  }
  return out;
}

/** Résumé lisible d'un flux : « Caméra 1 — 1920×1080, 50 i/s, actif ». */
export function flowSummary(f) {
  const parts = [];
  if (f.width && f.height) parts.push(`${f.width}×${f.height}`);
  if (f.rate) parts.push(f.kind === 'audio' ? f.rate : `${f.rate} i/s`);
  if (f.channels) parts.push(`${f.channels} canaux`);
  if (f.media_type) parts.push(f.media_type);
  parts.push(f.active ? 'actif' : 'inactif');
  return `${f.label}${f.label === f.id ? '' : ` (${f.id.slice(0, 8)}…)`} — ${parts.join(', ')}`;
}

/** Erreurs de saisie (mêmes règles que l'API) ; {} si tout est correct. */
export function validateMxl(v, { maxMinutes } = {}) {
  const errors = {};
  if (!v.name?.trim()) errors.name = 'Donnez un nom à la source.';
  if (!v.folder_id) errors.folder_id = 'Choisissez le dossier de destination.';
  if (!UUID_RE.test(v.video_flow_id || '')) errors.video_flow_id = 'Choisissez le flux vidéo (identifiant UUID).';
  if (v.audio_flow_id && !UUID_RE.test(v.audio_flow_id)) errors.audio_flow_id = 'Identifiant de flux audio invalide (UUID).';
  if (v.audio_flow_id && v.audio_flow_id.toLowerCase() === (v.video_flow_id || '').toLowerCase()) errors.audio_flow_id = 'Le flux audio doit être différent du flux vidéo.';
  const minutes = Number(v.max_minutes);
  if (!Number.isInteger(minutes) || minutes < 1 || (maxMinutes && minutes > maxMinutes)) errors.max_minutes = `Durée maximale entre 1 et ${maxMinutes || '…'} min.`;
  return errors;
}

// --- Panneau des flux découverts -----------------------------------------------------------------------------

/** Flux MXL des domaines configurés (administrateurs) ; `onUse(flow)` : créer une source à partir d'un flux vidéo. */
export async function renderMxlPanel(host, { api, protocol, onUse, presetFlowId = null }) {
  const head = (extra) => h('div', { class: 'section-head' }, h('h2', { id: 'h-mxl' }, 'Flux MXL du serveur ',
    h('span', { class: 'badge badge-warn' }, 'Bêta')), extra);
  const refresh = h('button', { type: 'button', class: 'btn btn-small', onclick: () => renderMxlPanel(host, { api, protocol, onUse }) }, icon('retry', { size: 14 }), 'Actualiser');
  replace(host, h('section', { 'aria-labelledby': 'h-mxl' }, head(), loadingState('Lecture des domaines MXL…')));
  let data;
  try { data = await api.mxlFlows(); } catch (err) {
    replace(host, h('section', { 'aria-labelledby': 'h-mxl' }, head(refresh),
      stateBox({ kind: 'error', title: 'Flux MXL illisibles', message: err.message })));
    return;
  }
  if (!data.configured) {
    replace(host, h('section', { 'aria-labelledby': 'h-mxl' }, head(),
      stateBox({ kind: 'info', title: 'MXL non configuré sur ce serveur',
        message: 'MXL échange des flux non compressés en mémoire partagée entre applications du MÊME serveur (pas de réseau). '
          + 'Pour l’activer : un domaine MXL sur ce serveur, l’image d’ingest avec le SDK MXL, puis MXL_DOMAINS — voir la documentation d’installation, section « MXL ».' })));
    return;
  }
  const capture = data.capture;
  const notice = capture && !capture.available
    ? h('p', { class: 'notice notice-warn', role: 'status' }, h('strong', {}, 'Enregistrement MXL indisponible : '), capture.reason,
      ' La découverte fonctionne ; les sources resteront en erreur tant que le SDK n’est pas installé dans le service d’ingest.')
    : capture === null ? h('p', { class: 'help' }, 'Service d’ingest injoignable : disponibilité de l’enregistrement inconnue.') : null;
  replace(host, h('section', { 'aria-labelledby': 'h-mxl' }, head(refresh), notice,
    data.domains.map((d) => h('div', { class: 'card' },
      h('p', {}, h('strong', {}, 'Domaine actif '), h('code', {}, d.path), ' — ', h('a', { href: '#/mxl' }, 'changer de domaine, détails et mesures en direct (page MXL)')),
      !d.readable ? h('p', { class: 'field-error', role: 'alert' }, d.error)
        : !d.flows.length ? h('p', { class: 'help' }, 'Aucun flux dans ce domaine : aucune application n’y écrit pour l’instant.')
          : h('div', { class: 'table-wrap' }, h('table', {},
            h('caption', { class: 'visually-hidden' }, `Flux du domaine ${d.path}`),
            h('thead', {}, h('tr', {}, ['Flux', 'Type', 'Format', 'Cadence', 'État', ''].map((c) => h('th', { scope: 'col' }, c)))),
            h('tbody', {}, d.flows.map((f) => h('tr', {},
              h('th', { scope: 'row' }, f.label, h('div', { class: 'muted mono' }, f.id)),
              h('td', {}, { video: 'Vidéo', audio: 'Audio', data: 'Données' }[f.kind] || 'Autre'),
              h('td', {}, [f.media_type, f.width ? `${f.width}×${f.height}` : null, f.channels ? `${f.channels} canaux` : null].filter(Boolean).join(' · ') || '—',
                f.error ? h('div', { class: 'field-error' }, f.error) : null),
              h('td', {}, f.rate || '—'),
              h('td', {}, h('span', { class: `badge badge-${f.active ? 'ok' : 'warn'}` }, f.active ? 'Actif' : 'Inactif')),
              h('td', {}, f.kind === 'video' && protocol ? h('button', { type: 'button', class: 'btn btn-small', onclick: () => onUse({ ...f, domain: d.path }) },
                'Créer une source') : null)))))))),
    h('p', { class: 'help' }, 'Flux « actif » : une application l’écrit en ce moment. Vidéo v210 et audio float32 non compressés : ils sont encodés en H.264 / AAC à la réception (plusieurs cœurs CPU en Full HD).')));
  // Arrivée depuis la page MXL (« Enregistrer… ») : formulaire de source prérempli avec ce flux.
  const preset = presetFlowId && data.domains.flatMap((d) => d.flows).find((f) => f.id === presetFlowId);
  if (preset && onUse) onUse(preset);
}

// --- Formulaire d'une source MXL -----------------------------------------------------------------------------

export async function openMxlForm({ api, host, protocol, source = null, preset = null, folders, folderLabel, onSaved, onCancel }) {
  const creating = !source;
  replace(host, h('div', { class: 'card' }, loadingState('Lecture des flux MXL…')));
  let data = { domains: [] };
  try { data = await api.mxlFlows(); } catch { /* saisie de l'identifiant possible sans découverte */ }
  const choices = flowChoices(data);
  const cfg = source?.config || {};
  const id = (n) => `mxl-${n}`;
  const fld = (label, control, help) => {
    if (help) control.setAttribute('aria-describedby', `${control.id}-help`);
    return h('div', { class: 'field' }, h('label', { for: control.id }, label), control, help ? h('p', { class: 'help', id: `${control.id}-help` }, help) : null);
  };
  const name = h('input', { id: id('name'), type: 'text', maxlength: '100', value: source?.name ?? (preset ? preset.label.slice(0, 100) : ''), autocomplete: 'off' });
  const flowSelect = (n, list, current, optional) => {
    const known = new Set(list.map((f) => f.id));
    return h('select', { id: id(n) },
      optional ? h('option', { value: '' }, 'Aucun (vidéo seule)') : h('option', { value: '' }, '— Choisir un flux —'),
      list.map((f) => h('option', { value: f.id, selected: current === f.id }, flowSummary(f))),
      current && !known.has(current) ? h('option', { value: current, selected: true }, `${current} (absent du domaine pour l’instant)`) : null,
      h('option', { value: '__manual__' }, 'Autre identifiant (saisir l’UUID)…'));
  };
  const video = flowSelect('video', choices.video, cfg.video_flow_id ?? preset?.id ?? null, false);
  const audio = flowSelect('audio', choices.audio, cfg.audio_flow_id ?? null, true);
  const manual = (n) => h('input', { id: id(`${n}-manual`), type: 'text', class: 'mono', placeholder: '00000000-0000-0000-0000-000000000000', hidden: true, autocomplete: 'off' });
  const videoManual = manual('video');
  const audioManual = manual('audio');
  for (const [sel, inp] of [[video, videoManual], [audio, audioManual]]) {
    sel.addEventListener('change', () => { inp.hidden = sel.value !== '__manual__'; if (!inp.hidden) inp.focus(); });
  }
  const domain = h('select', { id: id('domain') }, (choices.domains.length ? choices.domains : [cfg.domain].filter(Boolean)).map((d) =>
    h('option', { value: d, selected: (cfg.domain ?? preset?.domain) === d }, d)));
  const folder = h('select', { id: id('folder') }, h('option', { value: '' }, '— Choisir un dossier —'),
    folders.map((f) => ({ f, label: folderLabel(f.id) })).sort((a, b) => a.label.localeCompare(b.label, 'fr'))
      .map(({ f, label }) => h('option', { value: f.id, selected: source?.folder_id === f.id }, label)));
  const maxMinutes = Math.floor(protocol.max_duration_seconds / 60);
  const minutes = h('input', { id: id('minutes'), type: 'number', min: '1', max: String(maxMinutes), step: '1',
    value: String(Math.round((source?.max_duration_seconds ?? Math.min(protocol.max_duration_seconds, 3600)) / 60)) });
  const enabled = h('input', { type: 'checkbox', id: id('enabled'), checked: source ? source.enabled : true });
  const msg = h('div', { 'aria-live': 'polite' });
  const result = h('div', { 'aria-live': 'polite' });
  const values = () => ({
    name: name.value, folder_id: folder.value, max_minutes: minutes.value, domain: domain.value,
    video_flow_id: video.value === '__manual__' ? videoManual.value.trim() : video.value,
    audio_flow_id: audio.value === '__manual__' ? audioManual.value.trim() : audio.value,
  });
  const inputs = { name, folder_id: folder, max_minutes: minutes, video_flow_id: video, audio_flow_id: audio, domain };
  const showErrors = (errors) => {
    for (const [k, text] of Object.entries(errors)) { const el = inputs[k.replace(/^config\./, '')]; if (el) markInvalid(el, text); }
    formMessage(msg, 'error', `${Object.keys(errors).length} erreur(s) à corriger.`);
    host.querySelector('[aria-invalid="true"]')?.focus();
  };
  const clear = () => { formMessage(msg, null, ''); host.querySelectorAll('.field-error').forEach((x) => x.remove()); host.querySelectorAll('[aria-invalid]').forEach((x) => x.removeAttribute('aria-invalid')); };
  const config = (v) => ({ domain: v.domain || undefined, video_flow_id: v.video_flow_id, audio_flow_id: v.audio_flow_id || null });
  const test = h('button', { type: 'button', class: 'btn requires-online' }, icon('check', { size: 15 }), 'Vérifier');
  test.addEventListener('click', async () => {
    clear();
    const v = values();
    const errors = validateMxl({ ...v, name: v.name || 'x', folder_id: v.folder_id || 'x' }, { maxMinutes });
    if (Object.keys(errors).length) { showErrors(errors); return; }
    busy(test, true, 'Vérification…');
    try {
      const r = await api.testIngestSource({ protocol: 'mxl', config: config(v), folder_id: v.folder_id || null, source_id: source?.id });
      replace(result, h('div', { class: `checklist ${r.ok ? 'is-ok' : 'is-error'}`, role: r.ok ? 'status' : 'alert' },
        h('p', {}, h('strong', {}, r.ok ? 'Configuration valide.' : 'À corriger avant d’enregistrer un flux.')),
        h('ul', {}, r.checks.map((c) => h('li', { class: `check-${c.status}` }, h('strong', {}, `${c.label} : `), c.message)))));
      announce(r.ok ? 'Configuration valide.' : 'Configuration à corriger.');
    } catch (err) {
      if (err.fields) showErrors(err.fields);
      replace(result, h('p', { class: 'form-msg form-msg-error', role: 'alert' }, `Vérification impossible : ${err.message}`));
    }
    busy(test, false);
  });
  const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, creating ? 'Créer la source MXL' : 'Enregistrer');
  const form = h('form', { class: 'card ingest-form', novalidate: true, 'aria-labelledby': 'h-mxl-form' },
    h('h2', { id: 'h-mxl-form' }, creating ? 'Nouvelle source MXL' : `Modifier « ${source.name} »`),
    h('p', { class: 'help' }, 'Theia lit les flux MXL écrits par une application de ce serveur (mémoire partagée), les encode en H.264 / AAC et dépose chaque enregistrement dans la médiathèque. Pas de port réseau ni d’émetteur distant.'),
    protocol.available === false ? h('p', { class: 'notice notice-warn' }, h('strong', {}, 'Enregistrement indisponible pour l’instant : '), protocol.unavailable_reason) : null,
    msg,
    h('div', { class: 'form-grid' },
      fld('Nom de la source', name, 'Sert aussi au titre des médias enregistrés.'),
      choices.domains.length > 1 || !choices.domains.length ? fld('Domaine MXL', domain, 'Dossier partagé où écrivent les applications MXL.') : null,
      h('div', {}, fld('Flux vidéo', video, 'v210 non compressé, choisi parmi les flux du domaine (actifs d’abord).'), videoManual),
      h('div', {}, fld('Flux audio (facultatif)', audio, 'float32 ; mixé en stéréo AAC 48 kHz.'), audioManual),
      fld('Dossier de la médiathèque', folder, 'Les enregistrements y apparaissent comme médias ; les droits de ce dossier s’appliquent.'),
      fld('Durée maximale par enregistrement (min)', minutes, `Au-delà, l’enregistrement s’arrête (maximum ${maxMinutes} min). Il s’arrête aussi si le flux ne produit plus rien.`)),
    h('div', { class: 'field field-check' }, enabled, h('label', { for: enabled.id }, 'Démarrer la lecture dès l’enregistrement')),
    h('div', { class: 'actions' }, test), result,
    h('div', { class: 'actions' }, submit, h('button', { type: 'button', class: 'btn', onclick: onCancel }, 'Annuler')));
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    clear();
    const v = values();
    const errors = validateMxl(v, { maxMinutes });
    if (Object.keys(errors).length) { showErrors(errors); return; }
    const payload = { name: v.name.trim(), folder_id: v.folder_id, enabled: enabled.checked, config: config(v),
      max_duration_seconds: Number(v.max_minutes) * 60, max_bytes: 0 };
    busy(submit, true, 'Enregistrement…');
    try {
      const saved = creating ? await api.createIngestSource({ ...payload, protocol: 'mxl' }) : await api.updateIngestSource(source.id, payload);
      onSaved(saved, creating);
    } catch (err) {
      busy(submit, false);
      if (err.fields) showErrors(err.fields); else formMessage(msg, 'error', `Source non enregistrée : ${err.message}`);
    }
  });
  replace(host, form);
  name.focus();
}

/** Détails d'une source MXL (carte de la source). */
export function mxlDetails(s) {
  if (!s.config) return null;
  return h('dl', { class: 'meta compact' },
    h('dt', {}, 'Domaine'), h('dd', { class: 'mono' }, s.config.domain),
    h('dt', {}, 'Flux vidéo'), h('dd', { class: 'mono' }, s.config.video_flow_id),
    h('dt', {}, 'Flux audio'), h('dd', { class: 'mono' }, s.config.audio_flow_id || 'aucun'),
    h('dt', {}, 'Enregistrement'), h('dd', {}, 'H.264 / AAC en MPEG-TS, encodé à la réception'));
}
