// Ingest : réception de vidéos en flux (SRT). Sources (état, adresse à donner à l'émetteur, réception en
// cours), historique des enregistrements (avancement, erreurs, média créé dans la médiathèque) et, pour
// les administrateurs, configuration des sources. L'API revérifie les droits et valide chaque paramètre.
import { announce, busy, confirmDialog, errorState, formMessage, h, loadingState, markInvalid, pageHeader, replace, stateBox } from '../dom.js';
import { formatBytes, formatDate, formatDuration } from '../format.js';
import { livePanel } from '../livepanel.js';
import { folderPath } from '../perm.js';

const PAGE_SIZE = 25;
export const SOURCE_STATES = {
  listening: ['En écoute', 'ok'], receiving: ['Réception en cours', 'processing'], stopped: ['Arrêtée', 'pending'],
  error: ['Erreur', 'failed'], offline: ['Service injoignable', 'warn'],
};
export const RECORDING_STATES = {
  receiving: ['Réception', 'processing'], finalizing: ['Envoi dans la médiathèque', 'processing'],
  completed: ['Terminé', 'ready'], failed: ['En échec', 'failed'],
};
export const END_REASONS = {
  sender_closed: 'Fin du flux (émetteur déconnecté)', max_duration: 'Durée maximale atteinte',
  max_bytes: 'Taille maximale atteinte', disk_low: 'Arrêté : espace disque insuffisant',
  stopped: 'Arrêté (source modifiée, désactivée ou supprimée)', service_restart: 'Interrompu par un redémarrage du service',
  error: 'Erreur de réception',
};
const badge = (map, key) => { const [label, cls] = map[key] || [key, 'pending']; return h('span', { class: `badge badge-${cls}` }, label); };

/** Proxy en cours de création d'un enregistrement : { text, watch } (watch : lecture possible). */
export function liveInfo(r) {
  const n = r.live_segments || 0;
  switch (r.live_status) {
    case 'pending': return { text: 'Proxy en direct : en attente d’une place FFmpeg', watch: false };
    case 'live': return n ? { text: `Proxy en direct : ${formatDuration(r.live_duration_seconds)} lisibles`, watch: true }
      : { text: 'Proxy en direct : premiers segments en préparation', watch: false };
    case 'complete': return { text: 'Proxy provisoire complet', watch: n > 0 };
    case 'failed': return { text: `Proxy en direct interrompu${r.live_error ? ` : ${r.live_error}` : ''}`, watch: n > 0 };
    case 'skipped': return { text: r.live_error || 'Pas de proxy en direct (aucune place FFmpeg pendant la réception)', watch: false };
    default: return { text: null, watch: false };     // désactivé, ou remplacé par le proxy définitif
  }
}

/** Débit moyen lisible (Mbit/s) d'un enregistrement. */
export function bitrate(rec) {
  if (!rec.duration_seconds || !rec.bytes_received) return '—';
  return `${((rec.bytes_received * 8) / rec.duration_seconds / 1e6).toLocaleString('fr-FR', { maximumFractionDigits: 1 })} Mbit/s`;
}

/** Actualisation : rapide pendant une réception ou un envoi, assez fréquente pour voir arriver un flux
 *  tant qu'une source écoute, lente sinon. */
export function refreshDelay(sources, recordings) {
  const active = sources.some((s) => s.state === 'receiving') || recordings.some((r) => r.status === 'receiving' || r.status === 'finalizing');
  if (active) return 2000;
  return sources.some((s) => s.state === 'listening') ? 3000 : 10000;
}

/** Contrôles de saisie du formulaire de source (l'API refait tous les contrôles). */
export function validateSource(v, { creating, protocol }) {
  const errors = {};
  if (!v.name.trim()) errors.name = 'Saisissez un nom.';
  else if (v.name.trim().length > 100) errors.name = '100 caractères au plus.';
  if (!v.folder_id) errors.folder_id = 'Choisissez le dossier qui recevra les médias.';
  const port = Number(v.port);
  if (!Number.isInteger(port) || port < protocol.port_min || port > protocol.port_max) {
    errors.port = `Port entre ${protocol.port_min} et ${protocol.port_max} (plage ouverte sur le serveur).`;
  }
  const latency = Number(v.latency_ms);
  if (!Number.isInteger(latency) || latency < 20 || latency > 8000) errors.latency_ms = 'Latence entre 20 et 8 000 ms.';
  if (v.passphrase || creating) {
    if (v.passphrase.length < 10 || v.passphrase.length > 79) errors.passphrase = 'Phrase secrète de 10 à 79 caractères.';
    else if (!/^[\x20-\x7e]+$/.test(v.passphrase)) errors.passphrase = 'Caractères ASCII imprimables uniquement (sans accent).';
  }
  const minutes = Number(v.max_minutes);
  const maxMinutes = Math.floor(protocol.max_duration_seconds / 60);
  if (!Number.isFinite(minutes) || minutes < 1 || minutes > maxMinutes) errors.max_duration_seconds = `Durée entre 1 et ${maxMinutes} min.`;
  const gb = Number(v.max_gb);
  const maxGb = protocol.max_bytes / 1024 ** 3;
  if (!Number.isFinite(gb) || gb < 0.01 || gb > maxGb) errors.max_bytes = `Taille entre 0,01 et ${maxGb.toLocaleString('fr-FR', { maximumFractionDigits: 2 })} Gio.`;
  return errors;
}

export async function render({ api, state, params, main, signal, navigate }) {
  const admin = state.me.is_admin;
  const page = Math.max(1, Number(params.page) || 1);
  const statusFilter = params.status || '';
  const msg = h('div', { 'aria-live': 'polite' });
  const formHost = h('div');
  const live = h('div');
  const viewer = h('div', { class: 'ingest-viewer' });
  let watching = null;          // { id, panel } : lecteur ouvert (conservé entre deux actualisations)
  let timer = null;
  let focusKey = null;
  let protocol = null;
  const folderLabel = (id) => folderPath(state.folders, id).map((f) => f.name).join(' › ') || 'Dossier inaccessible';

  // --- Formulaire (création / modification) — hors de la zone actualisée automatiquement ----------
  const openForm = (source = null) => {
    const creating = !source;
    const ids = (n) => `src-${n}`;
    const input = (n, attrs) => h('input', { id: ids(n), name: n, ...attrs });
    const name = input('name', { type: 'text', maxlength: '100', required: true, value: source?.name ?? '', autocomplete: 'off' });
    const folder = h('select', { id: ids('folder_id'), name: 'folder_id', required: true },
      h('option', { value: '' }, '— Choisir —'),
      [...state.folders].map((f) => ({ f, label: folderLabel(f.id) })).sort((a, b) => a.label.localeCompare(b.label, 'fr'))
        .map(({ f, label }) => h('option', { value: f.id, selected: source?.folder_id === f.id }, label)));
    const port = input('port', { type: 'number', min: String(protocol.port_min), max: String(protocol.port_max), step: '1', required: true,
      value: String(source?.listen_port ?? protocol.port_min), inputmode: 'numeric' });
    const latency = input('latency_ms', { type: 'number', min: '20', max: '8000', step: '1', value: String(source?.config?.latency_ms ?? 120) });
    const key = h('select', { id: ids('key_length'), name: 'key_length' },
      [[16, 'AES-128 (16 octets)'], [24, 'AES-192 (24 octets)'], [32, 'AES-256 (32 octets)']]
        .map(([v, l]) => h('option', { value: String(v), selected: (source?.config?.key_length ?? 16) === v }, l)));
    const pass = input('passphrase', { type: 'password', maxlength: '79', autocomplete: 'new-password',
      placeholder: creating ? '' : 'Laisser vide pour conserver la phrase actuelle' });
    const minutes = input('max_minutes', { type: 'number', min: '1', step: '1',
      value: String(Math.round((source?.max_duration_seconds ?? protocol.max_duration_seconds) / 60)) });
    const gb = input('max_gb', { type: 'number', min: '0.01', step: '0.01',
      value: String(Math.round(((source?.max_bytes ?? protocol.max_bytes) / 1024 ** 3) * 100) / 100) });
    const enabled = h('input', { type: 'checkbox', id: ids('enabled'), name: 'enabled', checked: source ? source.enabled : true });
    const storageSel = h('select', { id: ids('storage_id'), name: 'storage_id' }, h('option', { value: '' }, 'Stockage objet du MAM (défaut)'));
    const storageHelp = h('p', { class: 'help', id: `${storageSel.id}-help` }, 'Chargement des stockages…');
    storageSel.setAttribute('aria-describedby', storageHelp.id);
    // Stockages SMB/NFS en écriture : destination possible des fichiers reçus (indexés en place), chargés après
    // l'affichage du formulaire (le focus et la saisie ne les attendent pas).
    api.storages(signal).then((d) => d.items.filter((x) => !x.read_only)).catch(() => []).then((writable) => {
      writable.forEach((x) => storageSel.append(h('option', { value: x.id, selected: source?.storage_id === x.id },
        `Stockage « ${x.name} » (${x.protocol.toUpperCase()})`)));
      storageHelp.textContent = writable.length ? 'Sur un stockage réseau, le fichier y est écrit puis indexé en place.'
        : 'Aucun stockage en écriture connecté (menu Stockage).';
    });
    const subdir = input('storage_subdir', { type: 'text', maxlength: '200', value: source?.storage_subdir ?? '', placeholder: 'Direct/SRT' });
    const fld = (label, control, help) => {
      if (help) control.setAttribute('aria-describedby', `${control.id}-help`);
      return h('div', { class: 'field' }, h('label', { for: control.id }, label), control,
        help ? h('p', { class: 'help', id: `${control.id}-help` }, help) : null);
    };
    const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, creating ? 'Créer la source' : 'Enregistrer');
    const formMsg = h('div', { 'aria-live': 'polite' });
    const form = h('form', { class: 'card ingest-form', novalidate: true, 'aria-labelledby': 'h-src-form' },
      h('h2', { id: 'h-src-form' }, creating ? 'Nouvelle source SRT' : `Modifier « ${source.name} »`),
      formMsg,
      h('div', { class: 'form-grid' },
        fld('Nom de la source', name, 'Ex. « Plateau A » : sert aussi au titre des médias reçus.'),
        fld('Dossier de destination', folder, 'Les vidéos reçues y sont enregistrées.'),
        fld(`Port UDP (${protocol.port_min}–${protocol.port_max})`, port, 'Un port par source, dans la plage ouverte sur le serveur.'),
        fld('Latence (ms)', latency, '120 ms sur un réseau local ; augmenter (500–2 000) sur Internet ou un réseau instable.'),
        fld('Chiffrement', key),
        fld('Phrase secrète', pass, creating ? 'Obligatoire, 10 à 79 caractères ASCII. À saisir aussi dans l’émetteur ; elle ne sera plus affichée.'
          : 'Jamais réaffichée. Saisir une nouvelle phrase pour la remplacer (l’émetteur devra être mis à jour).'),
        fld('Durée maximale par enregistrement (min)', minutes),
        fld('Taille maximale par enregistrement (Gio)', gb),
        h('div', { class: 'field' }, h('label', { for: storageSel.id }, 'Écrire les fichiers reçus sur'), storageSel, storageHelp),
        fld('Sous-dossier sur le stockage (facultatif)', subdir, 'Lettres, chiffres, espaces, _ . - @ ( ) +, séparés par /.')),
      h('div', { class: 'field field-check' }, enabled, h('label', { for: enabled.id }, 'Source active (écoute en permanence)')),
      h('div', { class: 'actions' }, submit,
        h('button', { type: 'button', class: 'btn', onclick: () => { replace(formHost); document.getElementById('new-source')?.focus(); } }, 'Annuler')));
    const inputs = { name, folder_id: folder, port, latency_ms: latency, key_length: key, passphrase: pass,
      max_duration_seconds: minutes, max_bytes: gb, max_minutes: minutes, max_gb: gb, storage_id: storageSel, storage_subdir: subdir };
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      form.querySelectorAll('.field-error').forEach((x) => x.remove());
      form.querySelectorAll('[aria-invalid]').forEach((x) => x.removeAttribute('aria-invalid'));
      const values = { name: name.value, folder_id: folder.value, port: port.value, latency_ms: latency.value, passphrase: pass.value,
        max_minutes: minutes.value, max_gb: gb.value };
      const showErrors = (errors, prefix) => {
        for (const [field, text] of Object.entries(errors)) { if (inputs[field]) markInvalid(inputs[field], text); }
        const n = Object.keys(errors).length;
        formMessage(formMsg, 'error', `${prefix} : ${n} erreur${n > 1 ? 's' : ''} à corriger.`);
        form.querySelector('[aria-invalid="true"]')?.focus();
      };
      const errors = validateSource(values, { creating, protocol });
      if (Object.keys(errors).length) { showErrors(errors, 'Source non enregistrée'); return; }
      const config = { port: Number(port.value), latency_ms: Number(latency.value), key_length: Number(key.value) };
      if (pass.value) config.passphrase = pass.value;
      const payload = { name: name.value.trim(), folder_id: folder.value, enabled: enabled.checked, config,
        max_duration_seconds: Math.round(Number(minutes.value) * 60), max_bytes: Math.round(Number(gb.value) * 1024 ** 3) };
      if (storageSel.value) { payload.storage_id = storageSel.value; payload.storage_subdir = subdir.value.trim(); }
      else if (!creating && source.storage_id) payload.clear_storage = true;
      busy(submit, true, 'Enregistrement…');
      try {
        const saved = creating ? await api.createIngestSource({ ...payload, protocol: protocol.protocol }) : await api.updateIngestSource(source.id, payload);
        pass.value = '';
        replace(formHost);
        const text = creating ? `Source « ${saved.name} » créée.` : `Source « ${saved.name} » enregistrée.`;
        formMessage(msg, 'ok', `${text}${saved.enabled ? ' Le service d’enregistrement se met à l’écoute dans quelques secondes.' : ''}`);
        announce(text);
        focusKey = `src-${saved.id}`;
        await load();
      } catch (err) {
        busy(submit, false);
        if (err.fields) showErrors(err.fields, 'Source refusée par le serveur');
        else formMessage(formMsg, 'error', `Source non enregistrée : ${err.message}`);
      }
    });
    replace(formHost, form);
    name.focus();
  };

  // --- Sources et enregistrements (zone actualisée) ------------------------------------------------
  const sourceCard = (s, current) => {
    const actions = [];
    if (s.can_manage) {
      actions.push(h('button', { type: 'button', class: 'btn btn-small', 'data-key': `src-${s.id}`, onclick: () => openForm(s) }, 'Modifier'));
      actions.push(h('button', { type: 'button', class: 'btn btn-small requires-online', 'data-key': `toggle-${s.id}`, onclick: async (e) => {
        busy(e.currentTarget, true, s.enabled ? 'Arrêt…' : 'Démarrage…');
        try {
          await api.updateIngestSource(s.id, { enabled: !s.enabled });
          formMessage(msg, 'ok', s.enabled ? `Source « ${s.name} » désactivée : l’écoute s’arrête${s.state === 'receiving' ? ' et ce qui a été reçu est enregistré' : ''}.` : `Source « ${s.name} » activée.`);
          focusKey = `toggle-${s.id}`;
        } catch (err) { formMessage(msg, 'error', err.message); }
        await load({ quiet: true });
      } }, s.enabled ? 'Désactiver' : 'Activer'));
      actions.push(h('button', { type: 'button', class: 'btn btn-small btn-danger requires-online', onclick: async () => {
        const ok = await confirmDialog({ title: `Supprimer la source « ${s.name} » ?`,
          message: 'L’émetteur ne pourra plus se connecter sur ce port.',
          consequences: [s.state === 'receiving' ? 'La réception en cours est arrêtée ; ce qui a déjà été reçu est enregistré dans la médiathèque.' : 'Aucune réception n’est en cours.',
            'Les médias déjà reçus et l’historique des enregistrements sont conservés.', 'La phrase secrète est effacée.'],
          confirmLabel: 'Supprimer la source' });
        if (!ok) return;
        try {
          await api.deleteIngestSource(s.id);
          formMessage(msg, 'ok', `Source « ${s.name} » supprimée.`);
          announce(`Source ${s.name} supprimée.`);
        } catch (err) { formMessage(msg, 'error', err.message); }
        await load({ quiet: true });
      } }, 'Supprimer'));
    }
    const details = [];
    if (s.address) {
      const addr = h('input', { type: 'text', readonly: true, value: s.address, id: `addr-${s.id}`, class: 'mono', 'aria-describedby': `addr-${s.id}-help` });
      details.push(h('div', { class: 'field' }, h('label', { for: addr.id }, 'Adresse pour l’émetteur (mode caller)'), addr,
        h('p', { class: 'help', id: `addr-${s.id}-help` }, `Port ${s.listen_port}/${(s.transport || '').toUpperCase()} · latence ${s.config.latency_ms} ms · `,
          `chiffrement AES-${s.config.key_length * 8} · phrase secrète ${s.secret_set ? 'définie (non affichée, à demander à un administrateur)' : 'absente'}. `,
          `Limites : ${formatDuration(s.max_duration_seconds)}, ${formatBytes(s.max_bytes)} par enregistrement.`)));
    }
    return h('li', { class: 'card ingest-source', 'data-source': s.id },
      h('div', { class: 'ingest-head' }, h('h3', {}, s.name), badge(SOURCE_STATES, s.state),
        h('span', { class: 'help' }, s.protocol_label)),
      s.state_message ? h('p', { class: s.state === 'error' || s.state === 'offline' ? 'field-error' : 'help', role: s.state === 'error' ? 'alert' : null }, s.state_message) : null,
      current ? h('p', { class: 'ingest-live', role: 'status' }, h('strong', {}, 'Réception en cours : '),
        `${formatDuration(current.duration_seconds)} · ${formatBytes(current.bytes_received)} · ${bitrate(current)}`,
        liveInfo(current).text ? h('span', { class: 'help' }, ` · ${liveInfo(current).text}`) : null,
        liveInfo(current).watch ? [' ', watchButton(current)] : null) : null,
      h('p', {}, 'Destination : ', h('a', { href: `#/library?folder=${s.folder_id}` }, folderLabel(s.folder_id)),
        s.storage_id ? ` · fichiers écrits sur un stockage réseau${s.storage_subdir ? `, dossier « ${s.storage_subdir} »` : ''}` : ''),
      details, actions.length ? h('div', { class: 'actions' }, actions) : null);
  };

  const recordingRow = (r) => {
    const retry = r.can_retry ? h('button', { type: 'button', class: 'btn btn-small requires-online', 'data-key': `retry-${r.id}`, onclick: async (e) => {
      busy(e.currentTarget, true, 'Relance…');
      try {
        await api.retryIngestRecording(r.id);
        formMessage(msg, 'ok', `Nouvel envoi demandé pour l’enregistrement de « ${r.source_name} ».`);
      } catch (err) { formMessage(msg, 'error', err.message); }
      await load({ quiet: true });
    } }, 'Relancer l’envoi') : null;
    const media = r.asset_id ? h('a', { href: `#/assets/${r.asset_id}` }, 'Ouvrir le média')
      : r.status === 'completed' ? h('span', { class: 'help' }, 'Média supprimé') : '—';
    const li = liveInfo(r);
    const liveCell = li.text || li.watch ? h('div', { class: 'help' }, li.text, li.watch ? [' ', watchButton(r)] : null) : null;
    return h('tr', { 'data-recording': r.id },
      h('td', {}, r.source_name), h('td', {}, badge(RECORDING_STATES, r.status)),
      h('td', {}, formatDate(r.started_at)), h('td', {}, formatDuration(r.duration_seconds)),
      h('td', {}, formatBytes(r.bytes_received)), h('td', {}, r.end_reason ? END_REASONS[r.end_reason] || r.end_reason : r.status === 'receiving' ? 'En cours' : '—'),
      h('td', {}, r.error ? h('span', { class: 'job-error' }, r.error) : '—'),
      h('td', {}, media, retry ? ' ' : '', retry, liveCell));
  };

  // Lecteur du proxy en direct : hors de la zone actualisée, la vidéo n'est pas interrompue par le rafraîchissement.
  const watchButton = (r) => h('button', { type: 'button', class: 'btn btn-small', 'data-key': `watch-${r.id}`,
    'aria-pressed': watching?.id === r.id ? 'true' : 'false', onclick: () => openViewer(r) },
  r.live_status === 'live' ? 'Regarder en direct' : 'Revoir le direct');
  const closeViewer = () => { watching?.panel.destroy(); watching = null; replace(viewer); };
  const openViewer = (r) => {
    closeViewer();
    const panel = livePanel({ api, recordingId: r.id, title: r.source_name, atLiveEdge: r.live_status === 'live',
      onClose: () => { closeViewer(); live.querySelector(`[data-key="watch-${r.id}"]`)?.focus(); } });
    watching = { id: r.id, panel };
    replace(viewer, h('section', { class: 'card', 'aria-labelledby': 'h-viewer' },
      h('h2', { id: 'h-viewer' }, `Proxy en direct — ${r.source_name}`), panel.node,
      h('p', { class: 'help' }, 'Aperçu provisoire en H.264 créé pendant la réception (quelques secondes de retard). Le fichier reçu est enregistré tel quel ; vignette et proxy définitif suivent dans la médiathèque.')));
    viewer.querySelector('video')?.focus();
  };

  const chips = (counts) => h('ul', { class: 'chips', 'aria-label': 'Enregistrements par état' },
    h('li', {}, h('a', { class: 'chip', href: '#/ingest', 'aria-current': !statusFilter ? 'page' : null }, 'Tous',
      h('strong', {}, String(Object.values(counts).reduce((a, b) => a + b, 0))))),
    Object.entries(RECORDING_STATES).map(([k, [label]]) => h('li', {}, h('a', { class: 'chip', href: `#/ingest?status=${k}`,
      'aria-current': statusFilter === k ? 'page' : null }, label, h('strong', {}, String(counts[k] || 0))))));

  const schedule = (sources, recordings) => {
    clearTimeout(timer);
    if (signal.aborted) return;
    timer = setTimeout(() => { if (document.hidden) { schedule(sources, recordings); return; } load({ quiet: true }); },
      refreshDelay(sources, recordings));
  };

  async function load({ quiet = false } = {}) {
    if (!quiet) replace(live, loadingState('Chargement des ingests…'));
    let src, recs, active;
    try {
      [src, recs, active] = await Promise.all([api.ingestSources(signal),
        api.ingestRecordings({ status: statusFilter || undefined, limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE }, signal),
        api.ingestRecordings({ status: 'receiving', limit: 100 }, signal)]);
    } catch (err) {
      if (err.name === 'AbortError' || signal.aborted) return;
      if (quiet) { formMessage(msg, 'error', `Actualisation interrompue : ${err.message}`); schedule([], []); return; }
      replace(live, errorState(err, { onRetry: () => load(), what: 'les ingests' }));
      return;
    }
    if (signal.aborted) return;
    const receiving = new Map(active.items.map((r) => [r.id, r]));
    const children = [];
    if (!src.service_online) {
      children.push(stateBox({ kind: 'offline', title: 'Service d’enregistrement injoignable',
        message: 'Aucun flux ne peut être reçu pour l’instant. Les enregistrements déjà terminés restent disponibles ; un administrateur doit vérifier le service « ingest ».' }));
    }
    children.push(h('section', { 'aria-labelledby': 'h-sources' }, h('h2', { id: 'h-sources' }, 'Sources'),
      src.items.length ? h('ul', { class: 'ingest-sources' }, src.items.map((s) => sourceCard(s, receiving.get(s.current_recording_id))))
        : stateBox({ kind: 'empty', title: 'Aucune source d’ingest',
          message: admin ? 'Créez une source SRT : le MAM écoutera sur un port UDP et enregistrera les vidéos reçues dans le dossier choisi.'
            : 'Aucune source ne dépose dans les dossiers auxquels vous avez accès. Un administrateur peut en créer une.' })));
    const info = { pages: Math.max(1, Math.ceil(recs.total / PAGE_SIZE)) };
    children.push(h('section', { 'aria-labelledby': 'h-recs' }, h('h2', { id: 'h-recs' }, 'Enregistrements'), chips(recs.counts),
      recs.items.length ? h('div', { class: 'table-wrap' }, h('table', {},
        h('caption', {}, `${recs.total} enregistrement${recs.total > 1 ? 's' : ''}${info.pages > 1 ? ` — page ${page} sur ${info.pages}` : ''}`),
        h('thead', {}, h('tr', {}, ['Source', 'État', 'Début', 'Durée', 'Taille', 'Fin', 'Erreur', 'Média'].map((c) => h('th', { scope: 'col' }, c)))),
        h('tbody', {}, recs.items.map(recordingRow))))
        : stateBox({ kind: 'empty', title: statusFilter ? 'Aucun enregistrement dans cet état' : 'Aucun enregistrement pour l’instant',
          message: statusFilter ? null : 'Chaque flux reçu apparaît ici, puis comme média dans le dossier de destination.' }),
      info.pages > 1 ? h('nav', { class: 'pager', 'aria-label': 'Pagination' },
        h('button', { type: 'button', class: 'btn', disabled: page <= 1, onclick: () => navigate('/ingest', { ...params, page: page - 1 }) }, '← Précédente'),
        h('span', {}, `Page ${page} sur ${info.pages}`),
        h('button', { type: 'button', class: 'btn', disabled: page >= info.pages, onclick: () => navigate('/ingest', { ...params, page: page + 1 }) }, 'Suivante →')) : null));
    const active_ = document.activeElement;
    const keep = focusKey || (live.contains(active_) ? active_?.dataset?.key : null);
    replace(live, ...children);
    if (keep) { live.querySelector(`[data-key="${keep}"]`)?.focus(); focusKey = null; }
    schedule(src.items, recs.items);
  }

  replace(main, pageHeader('Ingest'), loadingState('Chargement…'));
  try {
    protocol = (await api.ingestProtocols(signal)).find((p) => p.protocol === 'srt');
  } catch (err) {
    if (signal.aborted) return undefined;
    replace(main, pageHeader('Ingest'), errorState(err, { onRetry: () => navigate('/ingest', params), what: 'les protocoles d’ingest' }));
    return undefined;
  }
  const newBtn = admin && protocol ? h('button', { type: 'button', class: 'btn btn-primary', id: 'new-source', onclick: () => openForm() }, 'Nouvelle source SRT') : null;
  replace(main, pageHeader('Ingest', newBtn),
    h('p', { class: 'help' }, 'Réception de vidéos en direct via SRT. Chaque flux reçu est enregistré tel quel, puis déposé dans la médiathèque où vignette et proxy sont générés comme pour un dépôt.',
      admin ? '' : ' Seuls les administrateurs configurent les sources.'),
    msg, formHost, viewer, live);
  await load();
  return () => { clearTimeout(timer); watching?.panel.destroy(); };
}
