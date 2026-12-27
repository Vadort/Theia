// Ingest SRT : réception de vidéos en direct. Timeline des sources (une ligne par source, enregistrements sur un axe
// du temps qui défile, détail de l'enregistrement sélectionné). Configuration à part, dans un panneau repliable :
// sources (état du flux, adresse pour l'émetteur, réception en cours
// avec durée, volume, débit et limites), destinations (dossier de la médiathèque, stockage, format enregistré et
// format pivot), historique des enregistrements. Administrateurs : création guidée (essentiel d'abord, options SRT
// techniques en mode avancé), test de configuration avant d'enregistrer, démarrage / arrêt / redémarrage de
// l'écoute avec confirmation dès qu'une réception peut être interrompue. L'API revérifie droits et paramètres.
import { announce, busy, confirmDialog, errorState, formMessage, h, loadingState, markInvalid, openContextMenu, pageHeader, replace, stateBox } from '../dom.js';
import { copyText } from '../copy.js';
import { mediaUrl } from '../api.js';
import { formatBytes, formatDate, formatDuration, formatClock } from '../format.js';
import { icon } from '../icons.js';
import { livePanel, liveStatusText, shortLiveText } from '../livepanel.js';
import { liveThumbs } from '../livethumb.js';
import { miniPlayer } from '../miniplayer.js';
import { mediaToken } from '../store.js';
import { assetPlayer, openIcon, playIcon } from '../assetplayer.js';
import { folderPath, hasCap } from '../perm.js';
import { ingestTimeline } from '../ingest-timeline.js';
import { canSkip, deleteSchedule, scheduleDialog, scheduleFromRule, skipOccurrence } from '../ingest-schedule.js';
import { LOCALE } from '../i18n.js';

const PAGE_SIZE = 25;
/** Libellés des blocs de la timeline. */
export const TIMELINE_LABELS = { receiving: 'En enregistrement', finalizing: 'Envoi dans la médiathèque', completed: 'Terminé', failed: 'En échec' };
/** Plage lue pour la timeline : la plage affichée, élargie d'une demi-largeur de chaque côté (navigation sans attente). */
export function timelineRange(win) {
  const pad = (win.end - win.start) / 2;
  return { start: win.start - pad, end: win.end + pad };
}
export const SOURCE_STATES = {
  listening: ['En écoute', 'ok'], connected: ['Signal présent', 'ok'], receiving: ['Réception en cours', 'processing'], stopped: ['Arrêtée', 'pending'],
  error: ['Erreur', 'failed'], offline: ['Service injoignable', 'warn'],
};
export const SOURCE_HINTS = {
  listening: 'En attente d’un flux : l’émetteur peut se connecter.', connected: 'Flux reçu, non enregistré : REC pour l’enregistrer.',
  receiving: 'Flux reçu et enregistré.',
  stopped: 'L’écoute est arrêtée : aucun flux ne peut être reçu.', error: 'L’écoute a échoué : voir le message ci-dessous.',
  offline: 'Le service d’enregistrement ne répond pas.',
};
export const RECORDING_STATES = {
  receiving: ['Réception', 'processing'], finalizing: ['Envoi dans la médiathèque', 'processing'],
  completed: ['Terminé', 'ready'], failed: ['En échec', 'failed'],
};
export const END_REASONS = {
  sender_closed: 'Fin du flux (émetteur déconnecté)', max_duration: 'Durée maximale atteinte',
  max_bytes: 'Taille maximale atteinte', disk_low: 'Arrêté : espace disque insuffisant',
  stopped: 'Arrêté (source modifiée, arrêtée, redémarrée ou supprimée)', rec_stopped: 'Arrêté (STOP)', schedule_end: 'Fin du créneau planifié', service_restart: 'Interrompu par un redémarrage du service',
  error: 'Erreur de réception',
};
const CHECK_ICONS = { ok: ['check', 'ok'], warning: ['alert', 'warn'], error: ['alert', 'failed'] };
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

/** Lecture proposée pour un enregistrement : `play` (média créé : même lecteur que la fiche), `live` (proxy en direct
 *  pendant la réception, avant la création du média) ou rien, avec l'explication. Fonction pure, testée. */
export function recordingPlayback(r) {
  if (r.asset_id) return { play: true, live: false, text: null };
  const li = liveInfo(r);
  if (r.status === 'finalizing') return { play: false, live: li.watch, text: 'Envoi dans la médiathèque : lecture du média dès sa création.' };
  if (r.status === 'failed') return { play: false, live: li.watch, text: `Lecture indisponible : l’envoi dans la médiathèque a échoué${r.can_retry ? ' (« Relancer l’envoi »)' : ''}.` };
  if (r.status === 'completed') return { play: false, live: false, text: null };      // média supprimé depuis
  return { play: false, live: li.watch, text: li.text };
}

/** Débit moyen lisible (Mbit/s) d'un enregistrement. */
export function bitrate(rec) {
  if (!rec.duration_seconds || !rec.bytes_received) return '—';
  return `${((rec.bytes_received * 8) / rec.duration_seconds / 1e6).toLocaleString(LOCALE, { maximumFractionDigits: 1 })} Mbit/s`;
}

/** Débit récent (bit/s) entre deux relevés d'un flux, ajouté à l'historique `points` (20 valeurs au plus). Fonction pure, testée. */
export function addRate(points, prev, cur) {
  const dt = cur.t - prev.t, db = cur.bytes - prev.bytes;
  return dt > 0 && db >= 0 ? [...points, (db * 8) / dt].slice(-20) : points;
}

/** Tracé d'une courbe de débit dans une boîte `w` × `hgt`, base à zéro ; vide avec moins de deux points. */
export function sparkPoints(points, w, hgt) {
  if (points.length < 2) return '';
  const max = Math.max(...points) || 1;
  return points.map((v, i) => `${((i * w) / (points.length - 1)).toFixed(1)},${(hgt - 1 - (v / max) * (hgt - 2)).toFixed(1)}`).join(' ');
}

/** Part (0–1) d'une limite déjà consommée, bornée. */
export const ratio = (value, max) => (max > 0 && value > 0 ? Math.min(1, value / max) : 0);

/** Premier port libre de la plage (création d'une source). */
export function freePort(sources, protocol) {
  const used = new Set(sources.map((s) => s.listen_port).filter(Boolean));
  for (let p = protocol.port_min; p <= protocol.port_max; p += 1) if (!used.has(p)) return p;
  return protocol.port_min;
}

/** Phrase secrète aléatoire (32 caractères ASCII sans ambiguïté de lecture). */
export function generatePassphrase(random = (n) => crypto.getRandomValues(new Uint32Array(n))) {
  const alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789';
  return Array.from(random(32), (x) => alphabet[x % alphabet.length]).join('');
}

/** Format pivot appliqué aux médias reçus, d'après les paramètres. */
export function pivotText(settings) {
  if (!settings) return 'Format pivot : réglage indisponible';
  if (settings.profile === 'none') return 'Pas de format pivot (désactivé dans Paramètres)';
  const label = settings.profiles?.find((p) => p.id === settings.profile)?.label || settings.profile;
  return `${label} — ${settings.auto ? 'généré automatiquement après la réception' : 'généré à la demande depuis la fiche'}`;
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
  if (!v.name.trim()) errors.name = 'Saisissez un nom, par exemple « Plateau A ».';
  else if (v.name.trim().length > 100) errors.name = '100 caractères au plus.';
  if (!v.folder_id) errors.folder_id = 'Choisissez le dossier qui recevra les médias.';
  const port = Number(v.port);
  if (!Number.isInteger(port) || port < protocol.port_min || port > protocol.port_max) {
    errors.port = `Port entre ${protocol.port_min} et ${protocol.port_max} (plage ouverte sur le serveur).`;
  }
  const rtmp = protocol.protocol === 'rtmp';
  const latency = Number(v.latency_ms);
  if (!rtmp && (!Number.isInteger(latency) || latency < 20 || latency > 8000)) errors.latency_ms = 'Latence entre 20 et 8 000 ms.';
  if (v.mode === 'rendezvous' && !/^[A-Za-z0-9][A-Za-z0-9.-]*$/.test((v.peer || '').trim())) errors.peer = 'Adresse IPv4 ou nom de l’autre équipement, sans port.';
  if (rtmp && (v.passphrase || creating)) {
    if (!/^[A-Za-z0-9_-]{16,64}$/.test(v.passphrase)) errors.passphrase = 'Clé de flux de 16 à 64 caractères : lettres sans accent, chiffres, - et _ (bouton « Générer »).';
  } else if (v.passphrase || creating) {
    if (v.passphrase.length < 10 || v.passphrase.length > 79) errors.passphrase = 'Phrase secrète de 10 à 79 caractères (bouton « Générer » pour en créer une).';
    else if (!/^[\x20-\x7e]+$/.test(v.passphrase)) errors.passphrase = 'Caractères ASCII imprimables uniquement (sans accent).';
  }
  const minutes = Number(v.max_minutes);
  const maxMinutes = Math.floor(protocol.max_duration_seconds / 60);
  if (!Number.isFinite(minutes) || minutes < 1 || minutes > maxMinutes) errors.max_duration_seconds = `Durée entre 1 et ${maxMinutes} min.`;
  // Taille : facultative (vide = aucune limite), sauf plafond imposé par le serveur (protocol.max_bytes).
  const gbText = String(v.max_gb ?? '').trim().replace(',', '.');
  const maxGb = protocol.max_bytes ? protocol.max_bytes / 1024 ** 3 : null;
  if (gbText || maxGb) {
    const gb = Number(gbText);
    if (!gbText || !Number.isFinite(gb) || gb < 0.01 || (maxGb && gb > maxGb)) {
      errors.max_bytes = maxGb ? `Taille entre 0,01 et ${maxGb.toLocaleString(LOCALE, { maximumFractionDigits: 2 })} Gio.`
        : 'Taille d’au moins 0,01 Gio, ou champ vide pour ne pas limiter la taille.';
    }
  }
  return errors;
}

/** Stockages proposés pour écrire les fichiers reçus (fonction pure, testée) : ceux que l'API déclare cibles d'ingest
 *  (pas ply, lecture et écriture confirmées) ; le stockage déjà affecté à la source reste affiché pour ne jamais
 *  basculer silencieusement vers le stockage de Theia. */
export function ingestTargets(storages, currentId = null) {
  return (storages || []).filter((x) => x.ingest_target || (currentId && x.id === currentId && !x.playout));
}

/** Protocoles de la page Ingest (MXL a sa propre page). */
const PAGE_PROTOCOLS = 'srt,rtmp';
/** États du tableau « Enregistrements » : les flux en cours ont leur propre liste, « En direct ». */
const ENDED = ['finalizing', 'completed', 'failed'];
/** Réglages envoyés à l'API pour une source existante : la latence et le chiffrement n'existent qu'en SRT. */
const savedConfig = (s) => (s.protocol === 'rtmp' ? { port: s.listen_port, tls: !!s.config.tls }
  : { port: s.listen_port, latency_ms: s.config.latency_ms, key_length: s.config.key_length, ...(s.config.mode === 'rendezvous' ? { mode: 'rendezvous', peer: s.config.peer } : {}) });

const ADVANCED_FIELDS = new Set(['latency_ms', 'key_length', 'max_duration_seconds', 'max_bytes', 'max_minutes', 'max_gb']);

export async function render({ api, state, params, main, signal, navigate }) {
  const admin = hasCap(state.me, 'ingest.manage');   // configuration des sources (l'API refait le contrôle)
  const page = Math.max(1, Number(params.page) || 1);
  const statusFilter = params.status === 'receiving' ? '' : params.status || '';   // flux en cours : section « En direct »
  const msg = h('div', { 'aria-live': 'polite' });
  const formHost = h('div');
  const live = h('div');
  const viewer = h('div', { class: 'ingest-viewer' });
  const thumbs = liveThumbs({ api, signal });
  const rates = new Map();      // flux en cours : { last, points } (débit entre deux actualisations)
  let watching = null;          // { id, panel } : lecteur ouvert (conservé entre deux actualisations)
  let timer = null;
  let focusKey = null;
  let protos = [];
  let pivot = null;
  let storages = [];
  let lastSources = [];
  // Timeline : persistante (hors de la zone actualisée), elle défile seule ; ses données sont relues à chaque
  // actualisation et dès que la plage affichée sort de la plage lue.
  let tlRange = null;
  let tlRecs = [];
  let tlSlots = [];
  let tlSchedules = [];
  let mediaTok = null;          // jeton média (vignettes et proxys des enregistrements sur la timeline)
  let tlSeq = 0;
  let selectedRec = null;
  let configOpen = sessionStorage.getItem('mam.ingest.config') === 'open';
  const detail = h('div', { class: 'itl-detail-host' });
  const fetchTimeline = async (win) => {
    const range = timelineRange(win);
    const seq = ++tlSeq;
    const since = new Date(range.start).toISOString(), until = new Date(range.end).toISOString();
    const [data, plan] = await Promise.all([api.ingestRecordings({ protocol: PAGE_PROTOCOLS, since, until, limit: 500 }, signal),
      api.ingestSchedules({ since, until }, signal)]);
    return seq === tlSeq ? { range, items: data.items, slots: plan.occurrences, schedules: plan.items } : null;
  };
  const planBtn = h('button', { type: 'button', class: 'btn btn-small btn-primary', 'data-key': 'plan-new', hidden: true, onclick: () => planDialog() }, '＋ Planifier un enregistrement');
  const takeTimeline = (got) => { tlRange = got.range; tlRecs = got.items; tlSlots = got.slots; tlSchedules = got.schedules; };
  // Planification : formulaire (glisser sur une ligne, bouton « Planifier », clic sur un créneau). Données relues ensuite.
  const planDialog = (initial = {}) => scheduleDialog({ api, sources: lastSources, initial,
    folders: [...state.folders].map((f) => ({ id: f.id, label: folderLabel(f.id) })).sort((a, b) => a.label.localeCompare(b.label, 'fr')),
    onDone: async (text, error = false) => { formMessage(msg, error ? 'error' : 'ok', text); tlRange = null; await load({ quiet: true }); } });
  // REC / STOP : l'API revérifie droits et état ; le focus passe sur le bouton inverse (celui-ci devient inactif).
  const recAction = async (s, on) => {
    if (!on) {
      const ok = await confirmDialog({ title: `Arrêter l’enregistrement de « ${s.name} » ?`, confirmLabel: 'Arrêter (STOP)',
        message: s.state === 'receiving' ? 'Un enregistrement est en cours sur cette source.' : s.rec_armed ? 'REC est armé : aucun flux n’est encore enregistré.'
          : `Créneau planifié « ${s.scheduled_title} » en cours : aucun flux n’est encore enregistré.`,
        consequences: [s.state === 'receiving' ? 'Le fichier est fermé puis envoyé dans la médiathèque, où il est indexé comme un dépôt.' : 'L’enregistrement ne démarrera pas à la connexion de l’émetteur.',
          s.scheduled_title ? `Le créneau planifié « ${s.scheduled_title} » est annulé ; ses répétitions suivantes restent prévues.` : null,
          'L’émetteur reste connecté : REC relance un nouvel enregistrement.'].filter(Boolean) });
      if (!ok) { timeline.node.querySelector(`[data-key="stop-${s.id}"]`)?.focus(); return; }
    }
    try {
      await (on ? api.recIngestSource(s.id) : api.stopIngestSource(s.id));
      const text = on ? `REC sur « ${s.name} »${s.state === 'connected' || s.state === 'receiving' ? ' : enregistrement en cours.' : ' : l’enregistrement commencera à la connexion de l’émetteur.'}`
        : `STOP sur « ${s.name} » : enregistrement terminé, envoi dans la médiathèque.`;
      formMessage(msg, 'ok', text);
      announce(text);
    } catch (err) { formMessage(msg, 'error', `${on ? 'REC' : 'STOP'} impossible sur « ${s.name} » : ${err.message}`); }
    await load({ quiet: true });
    timeline.node.querySelector(`[data-key="${on ? 'stop' : 'rec'}-${s.id}"]`)?.focus();
  };
  const timeline = ingestTimeline({ stateLabels: SOURCE_STATES, recordingLabels: TIMELINE_LABELS,
    onRec: (s) => recAction(s, true), onStop: (s) => recAction(s, false),
    onPlan: (range) => planDialog(range),
    // Clic droit (ou touche Menu / Maj+F10) sur un créneau : modifier, annuler ce créneau, supprimer.
    onSlotMenu: (o, pos, el) => {
      const x = tlSchedules.find((y) => y.id === o.schedule_id);
      if (!x) return;
      const done = (text, error = false) => { formMessage(msg, error ? 'error' : 'ok', text); tlRange = null; load({ quiet: true }); };
      const noRight = 'Droit « Ingest : enregistrer » et dépôt sur le dossier requis.';
      openContextMenu({ ...pos, label: `Actions pour « ${x.title} »`, returnFocus: el, items: [
        { label: x.can_edit ? 'Modifier la planification…' : 'Voir la planification…', action: () => planDialog({ schedule: x, occurrence: o }) },
        ...(x.repeat !== 'none' ? [{ label: 'Annuler ce créneau…', disabled: !x.can_edit || !canSkip(x, o), hint: !x.can_edit ? noRight : 'Créneau déjà passé ou annulé.',
          action: () => skipOccurrence({ api, x, occ: o, onDone: done }) }] : []),
        { label: x.repeat !== 'none' ? 'Supprimer la planification (toutes les répétitions)…' : 'Supprimer la planification…', danger: true,
          disabled: !x.can_edit, hint: noRight, action: () => deleteSchedule({ api, x, onDone: done }) },
      ] });
    },
    // Créneau attrapé et déplacé : décalé dans le temps et/ou vers une autre source (une série : toutes les répétitions).
    canMove: (o) => o.state === 'planned' && Boolean(tlSchedules.find((y) => y.id === o.schedule_id)?.can_edit),
    onMove: async (o, next) => {
      const x = tlSchedules.find((y) => y.id === o.schedule_id);
      if (!x) return;
      const d = next.start - Date.parse(o.start);
      const body = { ...scheduleFromRule(x, d, d), source_id: next.source_id };
      const hm = (t) => new Date(t).toLocaleTimeString(LOCALE, { hour: '2-digit', minute: '2-digit' });
      const dest = lastSources.find((y) => y.id === next.source_id)?.name;
      try {
        await api.updateIngestSchedule(x.id, body);
        const text = `« ${x.title} » déplacé : ${hm(next.start)} → ${hm(next.end)}${next.source_id !== o.source_id ? ` sur « ${dest} »` : ''}${x.repeat !== 'none' ? ' (toutes les répétitions)' : ''}.`;
        formMessage(msg, 'ok', text);
        announce(text);
      } catch (err) {
        formMessage(msg, 'error', `« ${x.title} » non déplacé : ${err.fields ? Object.values(err.fields)[0] : err.message}`);
      }
      tlRange = null;
      await load({ quiet: true });
    },
    // Vignette dans le bloc et aperçu vidéo (proxy) au survol, pour un enregistrement dont le média existe.
    thumbUrl: (r) => (r.asset_id && mediaTok ? mediaUrl(r.asset_id, 'thumbnail', mediaTok) : null),
    liveUrl: (r) => (r.status === 'receiving' && mediaTok && ['pending', 'live'].includes(r.live_status)
      ? `/ingest/recordings/${encodeURIComponent(r.id)}/live/index.m3u8?access=${encodeURIComponent(mediaTok)}` : null),
    previewUrl: (r) => (r.asset_id && mediaTok && r.status === 'completed' ? mediaUrl(r.asset_id, 'proxy', mediaTok) : null),
    canResize: (o) => Boolean(tlSchedules.find((y) => y.id === o.schedule_id)?.can_edit),
    // Bord d'un créneau glissé : la planification est décalée d'autant (une série : toutes ses occurrences).
    onResize: async (o, next) => {
      const x = tlSchedules.find((y) => y.id === o.schedule_id);
      if (!x) return;
      const body = scheduleFromRule(x, next.start - Date.parse(o.start), next.end - Date.parse(o.end));
      const when = `${new Date(next.start).toLocaleTimeString(LOCALE, { hour: '2-digit', minute: '2-digit' })} → ${new Date(next.end).toLocaleTimeString(LOCALE, { hour: '2-digit', minute: '2-digit' })}`;
      try {
        await api.updateIngestSchedule(x.id, body);
        const text = `« ${x.title} » : ${when}${x.repeat !== 'none' ? ' (toutes les répétitions)' : ''}.`;
        formMessage(msg, 'ok', text);
        announce(text);
      } catch (err) {
        formMessage(msg, 'error', `Créneau « ${x.title} » non modifié : ${err.fields ? Object.values(err.fields)[0] : err.message}`);
      }
      tlRange = null;
      await load({ quiet: true });
    },
    onSlot: (o) => {
      const x = tlSchedules.find((y) => y.id === o.schedule_id);
      if (x) planDialog({ schedule: x, occurrence: o });
      if (o.recording_ids.length) { selectedRec = o.recording_ids[o.recording_ids.length - 1]; drawDetail(); }
    },
    onSelect: (r) => { selectedRec = r.id; drawDetail(); detail.querySelector('h3')?.scrollIntoView({ block: 'nearest' }); },
    onWindow: async (win) => {
      if (tlRange && win.start >= tlRange.start && win.end <= tlRange.end) return;
      try {
        const got = await fetchTimeline(win);
        if (!got || signal.aborted) return;
        takeTimeline(got);
        timeline.setData(lastSources, tlRecs, tlSlots);
        drawDetail();
      } catch (err) {
        if (err.name !== 'AbortError' && !signal.aborted) formMessage(msg, 'error', `Timeline : lecture impossible (${err.message}).`);
      }
    } });
  const folderLabel = (id) => folderPath(state.folders, id).map((f) => f.name).join(' › ') || 'Dossier inaccessible';
  const storageLabel = (s) => {
    if (!s.storage_id) return 'Stockage objet de Theia';
    const st = storages.find((x) => x.id === s.storage_id);
    return `${st ? `Stockage « ${st.name} » (${st.protocol.toUpperCase()})` : 'Stockage réseau'}${s.storage_subdir ? `, dossier « ${s.storage_subdir} »` : ''}`;
  };
  const closeForm = (focus = 'new-source') => { replace(formHost); document.getElementById(focus)?.focus(); };
  // --- Création guidée / modification d'une source --------------------------------------------------------
  const openForm = (source = null, { section, proto = 'srt', keep = {} } = {}) => {
    const creating = !source;
    const protocol = protos.find((p) => p.protocol === (source?.protocol || proto)) || protos[0];
    const rtmp = protocol.protocol === 'rtmp';
    const secretLabel = rtmp ? 'Clé de flux' : 'Phrase secrète (chiffrement)';
    const ids = (n) => `src-${n}`;
    const req = (text) => [text, h('span', { class: 'req', 'aria-hidden': 'true' }, ' *'), h('span', { class: 'visually-hidden' }, ' (obligatoire)')];
    const input = (n, attrs) => h('input', { id: ids(n), name: n, autocomplete: 'off', ...attrs });
    const fld = (label, control, help, { required = false } = {}) => {
      if (help) control.setAttribute('aria-describedby', `${control.id}-help`);
      if (required) control.setAttribute('aria-required', 'true');
      return h('div', { class: 'field' }, h('label', { for: control.id }, required ? req(label) : label), control,
        help ? h('p', { class: 'help', id: `${control.id}-help` }, help) : null);
    };
    // Essentiel
    const name = input('name', { type: 'text', maxlength: '100', value: source?.name ?? keep.name ?? '', placeholder: 'Plateau A' });
    const port = input('port', { type: 'number', min: String(protocol.port_min), max: String(protocol.port_max), step: '1', inputmode: 'numeric',
      value: String(source?.listen_port ?? freePort(lastSources, protocol)) });
    const pass = input('passphrase', { type: 'password', maxlength: rtmp ? '64' : '79', autocomplete: 'new-password', class: 'mono' });
    let replacingPass = creating;
    const passSlot = h('div');
    const reveal = h('button', { type: 'button', class: 'btn btn-small', 'aria-pressed': 'false', onclick: () => {
      const shown = pass.type === 'text';
      pass.type = shown ? 'password' : 'text';
      reveal.setAttribute('aria-pressed', String(!shown));
      reveal.textContent = shown ? 'Afficher' : 'Masquer';
    } }, 'Afficher');
    const generate = h('button', { type: 'button', class: 'btn btn-small', onclick: () => {
      pass.value = generatePassphrase();
      pass.type = 'text';
      reveal.setAttribute('aria-pressed', 'true');
      reveal.textContent = 'Masquer';
      announce(rtmp ? 'Clé de flux générée : notez-la pour l’émetteur, elle ne sera plus affichée après l’enregistrement.'
        : 'Phrase secrète générée : notez-la pour l’émetteur, elle ne sera plus affichée après l’enregistrement.');
      pass.focus();
      pass.select();
    } }, 'Générer');
    const drawPass = () => {
      if (replacingPass) {
        pass.setAttribute('aria-describedby', `${pass.id}-help`);
        pass.setAttribute('aria-required', 'true');
        replace(passSlot, h('div', { class: 'field' }, h('label', { for: pass.id }, ...req(secretLabel)),
          h('div', { class: 'input-row' }, pass, generate, reveal),
          h('p', { class: 'help', id: `${pass.id}-help` }, rtmp
            ? '16 à 64 lettres et chiffres. À coller dans l’émetteur (OBS : « Clé de stream ») : notez-la, elle ne sera plus affichée après l’enregistrement.'
            : '10 à 79 caractères ASCII. À saisir aussi dans l’émetteur : notez-la, elle ne sera plus affichée après l’enregistrement.')));
      } else {
        replace(passSlot, h('div', { class: 'field' }, h('span', { class: 'field-label' }, secretLabel),
          h('p', { class: 'secret-set' }, icon('lock', { size: 15 }), ' Enregistrée — masquée ',
            h('button', { type: 'button', class: 'btn btn-small', id: ids('replace-passphrase'), onclick: () => { replacingPass = true; drawPass(); pass.focus(); } },
              rtmp ? 'Remplacer la clé de flux' : 'Remplacer la phrase secrète')),
          h('p', { class: 'help' }, 'La remplacer oblige à mettre à jour l’émetteur.')));
      }
    };
    drawPass();
    const enabled = h('input', { type: 'checkbox', id: ids('enabled'), checked: source ? source.enabled : keep.enabled ?? true });
    // Destination
    const folder = h('select', { id: ids('folder_id') }, h('option', { value: '' }, '— Choisir un dossier —'),
      [...state.folders].map((f) => ({ f, label: folderLabel(f.id) })).sort((a, b) => a.label.localeCompare(b.label, 'fr'))
        .map(({ f, label }) => h('option', { value: f.id, selected: (source?.folder_id ?? keep.folder) === f.id }, label)));
    // Stockages proposés : jamais un stockage de playout (ply), lecture et écriture confirmées (règle vérifiée par l'API).
    const writable = ingestTargets(storages, source?.storage_id);
    const storageSel = h('select', { id: ids('storage_id') }, h('option', { value: '' }, 'Stockage objet de Theia'),
      writable.map((x) => h('option', { value: x.id, selected: (source?.storage_id ?? keep.storage) === x.id },
        `Stockage « ${x.name} » (${x.protocol.toUpperCase()})${x.ingest_target ? '' : ' — droits non confirmés, à changer'}`)));
    const subdir = input('storage_subdir', { type: 'text', maxlength: '200', value: source?.storage_subdir ?? keep.subdir ?? '', placeholder: 'Direct/SRT' });
    const subdirField = fld('Sous-dossier sur le stockage (facultatif)', subdir, 'Lettres, chiffres, espaces, _ . - @ ( ) +, séparés par /.');
    const syncStorage = () => { subdirField.hidden = !storageSel.value; };
    storageSel.addEventListener('change', syncStorage);
    // Avancé
    const latency = input('latency_ms', { type: 'number', min: '20', max: '8000', step: '1', value: String(source?.config?.latency_ms ?? 120) });
    const key = h('select', { id: ids('key_length') }, [[16, 'AES-128 (16 octets)'], [24, 'AES-192 (24 octets)'], [32, 'AES-256 (32 octets)']]
      .map(([v, l]) => h('option', { value: String(v), selected: (source?.config?.key_length ?? 16) === v }, l)));
    const minutes = input('max_minutes', { type: 'number', min: '1', step: '1',
      value: String(Math.round((source?.max_duration_seconds ?? protocol.max_duration_seconds) / 60)) });
    const sizeLimit = source ? source.max_bytes : protocol.max_bytes;
    const gb = input('max_gb', { type: 'number', min: '0.01', step: '0.01', placeholder: protocol.max_bytes ? '' : 'Sans limite',
      value: sizeLimit ? String(Math.round((sizeLimit / 1024 ** 3) * 100) / 100) : '' });
    const advanced = h('details', { class: 'advanced', open: section === 'advanced' },
      h('summary', {}, rtmp ? 'Options avancées (limites)' : 'Options SRT avancées (latence, chiffrement, limites)'),
      h('div', { class: 'form-grid' },
        rtmp ? null : fld('Latence (ms)', latency, '120 ms sur un réseau local ; 500 à 2 000 ms sur Internet ou un réseau instable. Doit correspondre à l’émetteur.'),
        rtmp ? null : fld('Chiffrement', key, 'AES-128 suffit dans la plupart des cas ; l’émetteur doit utiliser la même longueur de clé.'),
        fld('Durée maximale par enregistrement (min)', minutes, `Au-delà, l’enregistrement s’arrête (maximum ${Math.floor(protocol.max_duration_seconds / 60)} min).`),
        fld('Taille maximale par enregistrement (Gio)', gb, protocol.max_bytes
          ? `Au-delà, l’enregistrement s’arrête (maximum ${formatBytes(protocol.max_bytes)}).`
          : 'Facultatif : laisser vide pour ne pas limiter la taille. L’enregistrement s’arrête de toute façon, en conservant la partie reçue, si le disque du serveur est presque plein.')));

    const testBtn = h('button', { type: 'button', class: 'btn requires-online', id: ids('test') }, icon('check', { size: 15 }), 'Tester la configuration');
    const testResult = h('div', { class: 'test-result', 'aria-live': 'polite' });
    const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, creating ? 'Créer la source' : 'Enregistrer les modifications');
    const formMsg = h('div', { 'aria-live': 'polite' });
    // SRT : Theia attend l'émetteur, ou rendez-vous (les deux côtés s'appellent, utile derrière des pare-feu).
    const rdv = () => !rtmp && modes.querySelector('input:checked')?.value === 'rendezvous';
    const peer = input('peer', { type: 'text', maxlength: '253', class: 'mono', value: source?.config?.peer ?? '', placeholder: '203.0.113.10' });
    const peerField = fld('Adresse de l’autre équipement', peer, 'Adresse IPv4 ou nom, sans port. L’autre équipement est réglé en mode « rendezvous », vers l’adresse de Theia, sur le même port.', { required: true });
    const syncMode = () => { peerField.hidden = !rdv(); };
    const modes = h('fieldset', { class: 'field ingest-proto' }, h('legend', { class: 'field-label' }, 'Connexion SRT'),
      [['listener', 'Theia attend l’émetteur (cas courant ; émetteur en mode « caller »)'], ['rendezvous', 'Rendez-vous : les deux côtés s’appellent (utile quand chacun est derrière un pare-feu)']]
        .map(([v, label]) => h('label', {}, h('input', { type: 'radio', name: 'src-mode', id: ids(`mode-${v}`), value: v, checked: (source?.config?.mode || 'listener') === v, onchange: syncMode }), ` ${label}`)),
      peerField);
    syncMode();
    // RTMPS : même port, avec le certificat HTTPS de Theia. Proposé d'office quand le certificat existe.
    const tls = h('input', { type: 'checkbox', id: ids('tls'), checked: source ? !!source.config?.tls : protocol.tls === true,
      disabled: protocol.tls === false && !source?.config?.tls, 'aria-describedby': ids('tls-help') });
    const clearWarning = h('p', { class: 'notice notice-warn', role: 'note' }, 'RTMP n’est pas chiffré : la clé et les images circulent en clair. À réserver au réseau interne ou à un VPN ; sinon, choisir SRT ou RTMPS.');
    const syncTls = () => { clearWarning.hidden = tls.checked; };
    tls.addEventListener('change', syncTls);
    syncTls();
    const tlsField = !rtmp ? null : h('div', {}, h('div', { class: 'field field-check' }, tls, h('label', { for: tls.id }, 'Chiffrer le flux (RTMPS)')),
      h('p', { class: 'help', id: ids('tls-help') }, protocol.tls === false ? 'Indisponible : Theia n’a pas de certificat HTTPS sur ce serveur.'
        : 'Utilise le certificat HTTPS de Theia, que l’émetteur doit reconnaître. Avec l’autorité locale de Theia, l’installer sur l’émetteur ; un drone ou un téléphone demande souvent un certificat reconnu.'),
      clearWarning);
    const step = (n, title, ...content) => h('section', { class: 'wizard-step', 'aria-labelledby': `src-step-${n}` },
      h('h3', { id: `src-step-${n}` }, h('span', { class: 'step-num', 'aria-hidden': 'true' }, String(n)), title), ...content);
    // Protocole : choisi à la création seulement ; les champs communs déjà remplis sont gardés.
    const protocolChoice = !creating || protos.length < 2 ? null : h('fieldset', { class: 'field ingest-proto' }, h('legend', { class: 'field-label' }, 'Protocole'),
      protos.map((p) => h('label', {}, h('input', { type: 'radio', name: 'src-protocol', value: p.protocol, id: ids(`proto-${p.protocol}`), checked: p === protocol,
        onchange: () => { openForm(null, { proto: p.protocol, keep: { name: name.value, folder: folder.value, storage: storageSel.value, subdir: subdir.value, enabled: enabled.checked } });
          document.getElementById(ids(`proto-${p.protocol}`))?.focus(); } }),
      ` ${p.label} — `, p.protocol === 'rtmp' ? 'OBS, vMix, drones, téléphones ; chiffrement facultatif (RTMPS)' : 'encodeurs et régies ; chiffré, conseillé')));
    const form = h('form', { class: 'card ingest-form wizard', novalidate: true, 'aria-labelledby': 'h-src-form' },
      h('h2', { id: 'h-src-form' }, creating ? 'Nouvelle source' : `Modifier « ${source.name} »`),
      h('p', { class: 'help' }, rtmp ? 'Theia écoute sur un port TCP ; l’émetteur (OBS, vMix, drone, téléphone…) y envoie son flux avec la clé. Champs '
        : 'Theia reçoit sur un port UDP le flux chiffré d’un encodeur, d’une régie, de vMix, d’OBS… Champs ',
        h('span', { class: 'req' }, '*'), ' obligatoires.'),
      formMsg,
      step(1, 'Source', protocolChoice,
        h('div', { class: 'form-grid' },
        fld('Nom de la source', name, 'Ex. « Plateau A » ou « Car régie » : sert aussi au titre des médias reçus.', { required: true }),
        fld(`Port ${(protocol.transport || 'udp').toUpperCase()} (${protocol.port_min}–${protocol.port_max})`, port, 'Un port par source, dans la plage ouverte sur le serveur. Premier port libre proposé.', { required: true })),
      passSlot, rtmp ? tlsField : modes,
      h('div', { class: 'field field-check' }, enabled, h('label', { for: enabled.id }, 'Démarrer l’écoute dès l’enregistrement'))),
      step(2, 'Destination de l’enregistrement', h('div', { class: 'form-grid' },
        fld('Dossier de la médiathèque', folder, 'Les vidéos reçues y apparaissent comme médias ; les droits de ce dossier s’appliquent.', { required: true }),
        fld('Écrire les fichiers reçus sur', storageSel, writable.length ? 'Sur un stockage réseau, le fichier y est écrit puis indexé sur place. Seuls les stockages en lecture et écriture confirmées sont proposés (jamais un stockage de playout).'
          : 'Aucun stockage réseau en lecture et écriture confirmées (les stockages de playout « ply » sont exclus) : voir le menu Stockage.'),
        subdirField),
      h('div', { class: 'format-info' }, h('p', {}, h('strong', {}, 'Fichier enregistré : '), 'flux tel que reçu (MPEG-TS, sans réencodage).'),
        h('p', {}, h('strong', {}, 'Format pivot : '), pivotText(pivot), ' ', hasCap(state.me, 'settings.manage') ? h('a', { href: '#/admin/settings' }, 'Changer dans Paramètres') : null),
        h('p', { class: 'help' }, 'Vignette et proxy H.264 sont ensuite produits comme pour un dépôt ; un proxy provisoire permet de regarder pendant la réception.'))),
      step(3, 'Vérifier et enregistrer', advanced, h('div', { class: 'actions' }, testBtn), testResult),
      h('div', { class: 'actions' }, submit, h('button', { type: 'button', class: 'btn', onclick: () => closeForm(source ? `edit-${source.id}` : 'new-source') }, 'Annuler')));
    const inputs = { name, folder_id: folder, port, latency_ms: latency, key_length: key, passphrase: pass, peer,
      max_duration_seconds: minutes, max_bytes: gb, max_minutes: minutes, max_gb: gb, storage_id: storageSel, storage_subdir: subdir };
    const clearErrors = () => {
      formMessage(formMsg, 'ok', '');
      form.querySelectorAll('.field-error').forEach((x) => x.remove());
      form.querySelectorAll('[aria-invalid]').forEach((x) => x.removeAttribute('aria-invalid'));
    };
    const showErrors = (errors, prefix) => {
      if (Object.keys(errors).some((f) => ADVANCED_FIELDS.has(f))) advanced.open = true;
      for (const [field, text] of Object.entries(errors)) { if (inputs[field]) markInvalid(inputs[field], text); }
      const n = Object.keys(errors).length;
      formMessage(formMsg, 'error', `${prefix} : ${n} erreur${n > 1 ? 's' : ''} à corriger (signalée${n > 1 ? 's' : ''} sous chaque champ).`);
      form.querySelector('[aria-invalid="true"]')?.focus();
    };
    const values = () => ({ name: name.value, folder_id: folder.value, port: port.value, latency_ms: latency.value, mode: rdv() ? 'rendezvous' : 'listener', peer: peer.value,
      passphrase: replacingPass ? pass.value : '', max_minutes: minutes.value, max_gb: gb.value });
    const config = (v) => {
      const c = { port: Number(port.value), ...(rtmp ? { tls: tls.checked } : { latency_ms: Number(latency.value), key_length: Number(key.value), ...(rdv() ? { mode: 'rendezvous', peer: peer.value.trim() } : {}) }) };
      if (v.passphrase) c.passphrase = v.passphrase;
      return c;
    };
    testBtn.addEventListener('click', async () => {
      clearErrors();
      const v = values();
      const errors = validateSource({ ...v, name: v.name || 'x', folder_id: v.folder_id || 'x' }, { creating: replacingPass, protocol });
      delete errors.name;
      delete errors.folder_id;
      if (Object.keys(errors).length) { showErrors(errors, 'Test impossible'); return; }
      const body = { protocol: protocol.protocol, config: config(v), folder_id: folder.value || null,
        storage_id: storageSel.value || null, storage_subdir: storageSel.value ? subdir.value.trim() || null : null };
      if (source) body.source_id = source.id;
      busy(testBtn, true, 'Vérification…');
      try {
        const r = await api.testIngestSource(body);
        replace(testResult, h('div', { class: `checklist ${r.ok ? 'is-ok' : 'is-error'}`, role: r.ok ? 'status' : 'alert' },
          h('p', {}, h('strong', {}, r.ok ? 'Configuration valide.' : 'Configuration à corriger avant de recevoir un flux.')),
          h('ul', {}, r.checks.map((c) => h('li', { class: `check-${c.status}` }, icon(CHECK_ICONS[c.status][0], { size: 15 }), ' ',
            h('strong', {}, `${c.label} : `), c.message))),
          r.address ? h('p', {}, 'Adresse pour l’émetteur : ', h('code', {}, r.address)) : null,
          r.address_note ? h('p', { class: 'notice notice-warn', role: 'note' }, r.address_note) : null));
        announce(r.ok ? 'Configuration valide.' : 'Configuration à corriger.');
      } catch (err) {
        if (err.fields) showErrors(err.fields, 'Configuration refusée');
        replace(testResult, h('p', { class: 'form-msg form-msg-error', role: 'alert' }, `Test impossible : ${err.message}`));
      }
      busy(testBtn, false);
    });
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      clearErrors();
      const v = values();
      const errors = validateSource(v, { creating: replacingPass, protocol });
      if (!creating && !replacingPass) delete errors.passphrase;
      if (Object.keys(errors).length) { showErrors(errors, 'Source non enregistrée'); return; }
      const payload = { name: name.value.trim(), folder_id: folder.value, enabled: enabled.checked, config: config(v),
        max_duration_seconds: Math.round(Number(minutes.value) * 60), max_bytes: gb.value.trim() ? Math.round(Number(gb.value) * 1024 ** 3) : 0 };
      if (storageSel.value) { payload.storage_id = storageSel.value; payload.storage_subdir = subdir.value.trim(); }
      else if (!creating && source.storage_id) payload.clear_storage = true;
      // Toute modification autre que le nom relance l'écoute : une réception en cours serait interrompue.
      if (!creating && source.state === 'receiving') {
        const onlyName = payload.enabled === source.enabled && payload.folder_id === source.folder_id && !v.passphrase
          && payload.config.port === source.listen_port && (rtmp ? payload.config.tls === !!source.config.tls : (payload.config.latency_ms === source.config.latency_ms
          && payload.config.key_length === source.config.key_length && payload.config.mode === source.config.mode && payload.config.peer === source.config.peer)) && payload.max_duration_seconds === source.max_duration_seconds
          && (payload.max_bytes || null) === (source.max_bytes || null) && (payload.storage_id || null) === (source.storage_id || null)
          && (payload.storage_subdir || null) === (source.storage_subdir || null);
        if (!onlyName) {
          const ok = await confirmDialog({ title: `Interrompre la réception de « ${source.name} » ?`,
            message: 'Un flux est en cours de réception. Enregistrer ces modifications redémarre l’écoute.',
            consequences: ['La réception en cours est arrêtée ; ce qui a déjà été reçu est enregistré dans la médiathèque.',
              rtmp ? 'L’émetteur devra se reconnecter (avec la nouvelle clé de flux si elle change).' : 'L’émetteur devra se reconnecter (avec la nouvelle phrase secrète si elle change).'],
            confirmLabel: 'Enregistrer et redémarrer l’écoute' });
          if (!ok) return;
        }
      }
      busy(submit, true, 'Enregistrement…');
      try {
        const saved = creating ? await api.createIngestSource({ ...payload, protocol: protocol.protocol }) : await api.updateIngestSource(source.id, payload);
        pass.value = '';
        replace(formHost);
        const text = creating ? `Source « ${saved.name} » créée.` : `Source « ${saved.name} » enregistrée.`;
        formMessage(msg, 'ok', `${text}${saved.enabled ? ' Le service d’enregistrement se met à l’écoute dans quelques secondes.' : ''}`);
        announce(text);
        focusKey = `src-${saved.id}`;
        configOpen = true;
        sessionStorage.setItem('mam.ingest.config', 'open');
        await load();
      } catch (err) {
        busy(submit, false);
        if (err.fields) showErrors(err.fields, 'Source refusée par le serveur');
        else formMessage(formMsg, 'error', `Source non enregistrée : ${err.message}`);
      }
    });
    replace(formHost, form);
    syncStorage();
    (section === 'destination' ? folder : section === 'advanced' ? (rtmp ? minutes : latency) : name).focus();
  };

  // --- Actions sur une source -----------------------------------------------------------------------------
  const act = async (button, label, fn, key) => {
    busy(button, true, label);
    try { await fn(); } catch (err) { formMessage(msg, 'error', err.message); }
    focusKey = key;
    await load({ quiet: true });
  };
  const interrupting = (s, title, confirmLabel, extra) => (s.state !== 'receiving' ? Promise.resolve(true) : confirmDialog({
    title, message: 'Un flux est en cours de réception sur cette source.',
    consequences: ['La réception en cours est arrêtée ; ce qui a déjà été reçu est enregistré dans la médiathèque.', ...extra], confirmLabel }));
  const sourceActions = (s) => {
    if (!s.can_manage) return null;
    const btn = (label, key, onclick, cls = 'btn btn-small requires-online') => h('button', { type: 'button', class: cls, 'data-key': `${key}-${s.id}`, id: key === 'edit' ? `edit-${s.id}` : null, onclick }, label);
    const list = [];
    if (s.enabled) {
      list.push(btn('Arrêter l’écoute', 'toggle', async (e) => {
        const b = e.currentTarget;
        if (!(await interrupting(s, `Arrêter l’écoute de « ${s.name} » ?`, 'Arrêter l’écoute', ['L’émetteur ne pourra plus se connecter tant que l’écoute n’est pas redémarrée.']))) return;
        await act(b, 'Arrêt…', async () => {
          await api.updateIngestSource(s.id, { enabled: false });
          formMessage(msg, 'ok', `Écoute de « ${s.name} » arrêtée${s.state === 'receiving' ? ' ; ce qui a été reçu est enregistré' : ''}.`);
        }, `toggle-${s.id}`);
      }));
      list.push(btn('Redémarrer l’écoute', 'restart', async (e) => {
        const b = e.currentTarget;
        if (!(await interrupting(s, `Redémarrer l’écoute de « ${s.name} » ?`, 'Redémarrer l’écoute', ['L’émetteur pourra se reconnecter quelques secondes après.']))) return;
        await act(b, 'Redémarrage…', async () => {
          await api.restartIngestSource(s.id);
          formMessage(msg, 'ok', `Écoute de « ${s.name} » redémarrée : en écoute dans quelques secondes.`);
        }, `restart-${s.id}`);
      }));
    } else {
      list.push(btn('Démarrer l’écoute', 'toggle', (e) => act(e.currentTarget, 'Démarrage…', async () => {
        await api.updateIngestSource(s.id, { enabled: true });
        formMessage(msg, 'ok', `Écoute de « ${s.name} » démarrée : l’émetteur pourra se connecter dans quelques secondes.`);
      }, `toggle-${s.id}`), 'btn btn-small btn-primary requires-online'));
    }
    list.push(btn('Tester', 'test', (e) => act(e.currentTarget, 'Vérification…', async () => {
      const r = await api.testIngestSource({ protocol: s.protocol, source_id: s.id, folder_id: s.folder_id, storage_id: s.storage_id,
        storage_subdir: s.storage_subdir, config: savedConfig(s) });
      const bad = r.checks.filter((c) => c.status !== 'ok');
      formMessage(msg, r.ok ? 'ok' : 'error', `« ${s.name} » : ${r.ok ? 'configuration valide' : 'à corriger'}${bad.length ? ` — ${bad.map((c) => `${c.label} : ${c.message}`).join(' ; ')}` : '.'}`);
    }, `test-${s.id}`)));
    list.push(btn('Modifier', 'edit', () => openForm(s), 'btn btn-small'));
    list.push(btn('Supprimer', 'delete', async () => {
      const ok = await confirmDialog({ title: `Supprimer la source « ${s.name} » ?`,
        message: 'L’émetteur ne pourra plus se connecter sur ce port.',
        consequences: [s.state === 'receiving' ? 'La réception en cours est arrêtée ; ce qui a déjà été reçu est enregistré dans la médiathèque.' : 'Aucune réception n’est en cours.',
          'Les médias déjà reçus et l’historique des enregistrements sont conservés.', s.protocol === 'rtmp' ? 'La clé de flux est effacée.' : 'La phrase secrète est effacée.'],
        confirmLabel: 'Supprimer la source' });
      if (!ok) return;
      try {
        await api.deleteIngestSource(s.id);
        formMessage(msg, 'ok', `Source « ${s.name} » supprimée.`);
        announce(`Source ${s.name} supprimée.`);
      } catch (err) { formMessage(msg, 'error', err.message); }
      await load({ quiet: true });
    }, 'btn btn-small btn-danger requires-online'));
    return h('div', { class: 'actions' }, list);
  };

  // --- Sources, destinations et enregistrements (zone actualisée) -----------------------------------------
  const copyButton = (input) => h('button', { type: 'button', class: 'btn btn-small', onclick: async (e) => {
    const b = e.currentTarget;
    try { await copyText(input.value); b.textContent = 'Copiée'; announce('Adresse copiée.'); } catch {
      input.select(); b.textContent = 'Sélectionnée : Ctrl+C';
    }
    setTimeout(() => { b.textContent = 'Copier'; }, 2500);
  } }, 'Copier');

  const receivingBlock = (s, current) => {
    const li = liveInfo(current);
    const durRatio = ratio(current.duration_seconds, s.max_duration_seconds);
    const sizeRatio = ratio(current.bytes_received, s.max_bytes);
    return h('div', { class: 'ingest-live', role: 'status' },
      h('p', {}, h('strong', {}, 'Réception en cours'), ` depuis ${formatDate(current.started_at)}`),
      h('dl', { class: 'live-stats' },
        h('div', {}, h('dt', {}, 'Durée'), h('dd', {}, formatDuration(current.duration_seconds))),
        h('div', {}, h('dt', {}, 'Volume'), h('dd', {}, formatBytes(current.bytes_received))),
        h('div', {}, h('dt', {}, 'Débit moyen'), h('dd', {}, bitrate(current)))),
      s.max_duration_seconds ? h('div', { class: 'limit' }, h('span', {}, `Durée : ${Math.round(durRatio * 100)} % de la limite (${formatDuration(s.max_duration_seconds)})`),
        h('progress', { max: '100', value: String(Math.round(durRatio * 100)), 'aria-label': 'Part de la durée maximale' })) : null,
      s.max_bytes ? h('div', { class: 'limit' }, h('span', {}, `Taille : ${Math.round(sizeRatio * 100)} % de la limite (${formatBytes(s.max_bytes)})`),
        h('progress', { max: '100', value: String(Math.round(sizeRatio * 100)), 'aria-label': 'Part de la taille maximale' })) : null,
      li.text ? h('p', { class: 'help' }, li.text, li.watch ? [' ', watchButton(current)] : null) : null);
  };

  const sourceCard = (s, current) => {
    let details = null;
    if (s.address) {
      const addr = h('input', { type: 'text', readonly: true, value: s.address, id: `addr-${s.id}`, class: 'mono', 'aria-describedby': `addr-${s.id}-help` });
      details = [h('div', { class: 'field' }, h('label', { for: addr.id }, s.protocol === 'rtmp' ? 'Adresse à saisir dans l’émetteur (OBS : « Serveur »)'
        : s.config.mode === 'rendezvous' ? `Adresse à saisir dans l’autre équipement, ${s.config.peer} (mode rendezvous)` : 'Adresse à saisir dans l’émetteur (mode caller)'),
        h('div', { class: 'input-row' }, addr, copyButton(addr)),
        h('p', { class: 'help', id: `addr-${s.id}-help` }, s.protocol === 'rtmp' ? `Clé de flux ${s.secret_set ? 'définie (masquée, à demander à un administrateur)' : 'absente'}, à saisir à part.`
          : `Phrase secrète ${s.secret_set ? 'définie (masquée, à demander à un administrateur)' : 'absente'}.`,
          s.address_note ? [' ', h('strong', {}, s.address_note)] : null)),
      h('dl', { class: 'meta compact' },
        h('dt', {}, 'Port'), h('dd', {}, `${s.listen_port}/${(s.transport || 'udp').toUpperCase()}`),
        s.protocol === 'rtmp' ? null : [h('dt', {}, 'Latence'), h('dd', {}, `${s.config.latency_ms} ms`)],
        h('dt', {}, 'Chiffrement'), h('dd', {}, encryption(s)),
        h('dt', {}, 'Limites'), h('dd', {}, `${formatDuration(s.max_duration_seconds)} · ${s.max_bytes ? formatBytes(s.max_bytes) : 'sans limite de taille'} par enregistrement`))];
    }
    return h('li', { class: 'card ingest-source', 'data-source': s.id },
      h('div', { class: 'ingest-head' }, h('h3', {}, s.name), badge(SOURCE_STATES, s.state), h('span', { class: 'proto-chip' }, `${s.protocol_label} · écoute`)),
      h('p', { class: 'help' }, SOURCE_HINTS[s.state] || ''),
      s.state_message ? h('p', { class: s.state === 'error' || s.state === 'offline' ? 'field-error' : 'help', role: s.state === 'error' ? 'alert' : null }, s.state_message) : null,
      current ? receivingBlock(s, current) : null,
      details, sourceActions(s));
  };

  const destinations = (sources) => h('section', { 'aria-labelledby': 'h-dest' },
    h('h2', { id: 'h-dest' }, 'Destinations'),
    sources.length ? h('div', { class: 'table-wrap' }, h('table', {},
      h('caption', { class: 'visually-hidden' }, 'Destination des enregistrements de chaque source'),
      h('thead', {}, h('tr', {}, ['Source', 'Dossier de la médiathèque', 'Écriture des fichiers', 'Fichier enregistré', 'Format pivot'].map((c) => h('th', { scope: 'col' }, c)))),
      h('tbody', {}, sources.map((s) => h('tr', {},
        h('td', {}, s.name), h('td', {}, h('a', { href: `#/library?folder=${s.folder_id}` }, folderLabel(s.folder_id))),
        h('td', {}, s.can_manage || s.address ? storageLabel(s) : '—'), h('td', {}, 'MPEG-TS tel que reçu'),
        h('td', {}, pivotText(pivot)))))),
      // Modification : bouton « Modifier » de la carte de la source (une seule commande par action).
      h('p', { class: 'help' }, 'Pour changer la destination d’une source : « Modifier » sur sa carte ci-dessus.'))
      : h('p', { class: 'help' }, 'Les destinations apparaîtront ici une fois une source créée.'));

  const retryButton = (r, key = `retry-${r.id}`) => (r.can_retry ? h('button', { type: 'button', class: 'btn btn-small requires-online', 'data-key': key, onclick: async (e) => {
      busy(e.currentTarget, true, 'Relance…');
      try {
        await api.retryIngestRecording(r.id);
        formMessage(msg, 'ok', `Nouvel envoi demandé pour l’enregistrement de « ${r.source_name} ».`);
      } catch (err) { formMessage(msg, 'error', err.message); }
      await load({ quiet: true });
    } }, 'Relancer l’envoi') : null);
  const recordingRow = (r) => {
    const retry = retryButton(r);
    const media = r.asset_id ? openIcon(r.asset_id, { 'data-key': `open-${r.id}` })
      : r.status === 'completed' ? h('span', { class: 'help' }, 'Média supprimé') : '—';
    const pb = recordingPlayback(r);
    const liveCell = !pb.play && (pb.text || pb.live) ? h('div', { class: 'help' }, pb.text, pb.live ? [' ', watchButton(r)] : null) : null;
    return h('tr', { 'data-recording': r.id },
      h('td', {}, r.source_name), h('td', {}, badge(RECORDING_STATES, r.status)),
      h('td', {}, formatDate(r.started_at)), h('td', {}, formatDuration(r.duration_seconds)),
      h('td', {}, formatBytes(r.bytes_received)), h('td', {}, bitrate(r)),
      h('td', {}, r.end_reason ? END_REASONS[r.end_reason] || r.end_reason : r.status === 'receiving' ? 'En cours' : '—'),
      h('td', {}, r.error ? h('span', { class: 'job-error' }, r.error) : '—'),
      h('td', {}, h('div', { class: 'media-actions' }, pb.play ? playIcon(playAttrs(r)) : null, media, retry), liveCell));
  };

  // Lecteur du proxy en direct : hors de la zone actualisée, la vidéo n'est pas interrompue par le rafraîchissement.
  const watchButton = (r) => h('button', { type: 'button', class: 'btn btn-small btn-watch', 'data-key': `watch-${r.id}`,
    'aria-pressed': watching?.id === r.id ? 'true' : 'false', onclick: () => openViewer(r) },
  icon('play', { size: 13 }), r.live_status === 'live' ? 'Regarder en direct' : 'Revoir le direct');

  // Flux en cours : une ligne par flux, « Regarder » ouvre le lecteur flottant.
  const rateCell = (r) => {
    const cur = { t: Date.now() / 1000, bytes: r.bytes_received }, known = rates.get(r.id);
    const points = known ? addRate(known.points, known.last, cur) : [];
    rates.set(r.id, { last: cur, points });
    const d = sparkPoints(points, 90, 22);
    const line = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    line.setAttribute('viewBox', '0 0 90 22');
    line.setAttribute('aria-hidden', 'true');
    const path = document.createElementNS('http://www.w3.org/2000/svg', 'polyline');
    path.setAttribute('points', d);
    line.append(path);
    return h('div', { class: 'lf-rate' }, h('span', { class: 'lf-key' }, bitrate(r)), line);
  };
  const liveRow = (r) => {
    const src = lastSources.find((x) => x.id === r.source_id);
    const pb = recordingPlayback(r);
    const on = watching?.id === r.id;
    const kind = src?.protocol === 'rtmp' ? (src.config?.tls ? 'RTMPS' : 'RTMP') : src?.config?.mode === 'rendezvous' ? 'SRT rendez-vous' : r.protocol.toUpperCase();
    return h('li', { class: 'lf-row', 'data-live-row': r.id }, h('div', { class: 'lf-img' }, thumbs.node(r)),
      h('div', { class: 'lf-name' }, h('strong', {}, r.source_name), h('span', { class: 'help' }, kind)),
      h('div', {}, h('span', { class: 'lf-key' }, 'Durée'), h('span', { class: 'lf-time' }, formatClock(r.duration_seconds))),
      rateCell(r),
      h('div', { class: 'lf-dest' }, h('span', { class: 'lf-key' }, 'Destination'), h('span', { class: 'help' }, r.folder_id ? folderLabel(r.folder_id) : '—')),
      pb.live ? h('button', { type: 'button', class: 'btn btn-watch', 'data-key': `live-${r.id}`, 'aria-pressed': on ? 'true' : 'false',
        'aria-label': `Regarder « ${r.source_name} » en direct`, onclick: () => openViewer(r, `live-${r.id}`) }, icon('play', { size: 13 }), 'Regarder')
        : h('span', { class: 'help lf-wait' }, pb.text || 'Pas de proxy en direct'),
      src?.can_record && (src.rec_armed || src.scheduled_title) ? h('button', { type: 'button', class: 'itl-btn itl-btn-stop', 'data-key': `live-stop-${r.id}`,
        'aria-label': `Arrêter l’enregistrement de « ${src.name} »`, onclick: () => recAction(src, false) }, '■ STOP') : h('span'),
      liveTech(r, src));
  };
  // Informations techniques du flux ; adresse, port, latence et chiffrement : seulement à qui l'API les donne (gestion des sources).
  const encryption = (s) => (s.protocol === 'rtmp' ? (s.config.tls ? 'RTMPS (TLS)' : 'Aucun') : `AES-${s.config.key_length * 8}`);
  const liveTech = (r, s) => {
    const code = s?.address ? h('code', { title: s.address }, s.address) : null;
    const item = (label, value) => h('div', {}, h('dt', {}, label), h('dd', {}, value));
    return h('div', { class: 'lf-tech' }, h('dl', {}, item('Volume', formatBytes(r.bytes_received)),
      s?.address ? [item('Port', `${s.listen_port}/${(s.transport || 'udp').toUpperCase()}`),
        s.protocol === 'rtmp' ? null : item('Latence', `${s.config.latency_ms} ms`),
        item('Chiffrement', encryption(s)), item('Durée maximale', formatDuration(s.max_duration_seconds))] : null),
    s?.address ? h('div', { class: 'lf-addr' }, code, copyButton({ value: s.address, select: () => getSelection().selectAllChildren(code) })) : null);
  };
  const liveSection = (items) => {
    for (const id of rates.keys()) if (!items.some((r) => r.id === id)) rates.delete(id);
    thumbs.update(items);
    return items.length ? h('section', { 'aria-labelledby': 'h-live-flows', class: 'live-flows' },
      h('h2', { id: 'h-live-flows' }, 'En direct ', h('span', { class: 'lf-count' }, String(items.length))),
      h('ul', { class: 'lf-list' }, items.map(liveRow))) : null;
  };
  // Média créé : lecteur flottant de la fiche.
  const playAttrs = (r) => ({ 'data-key': `play-${r.id}`, 'aria-pressed': watching?.id === r.id ? 'true' : 'false', onclick: () => openPlayer(r) });
  const playButton = (r) => h('button', { type: 'button', class: 'btn btn-small', ...playAttrs(r) }, icon('play', { size: 14 }), 'Lire');
  const openPlayer = (r) => {
    closeViewer();
    watching = { id: r.id, panel: assetPlayer({ api, signal, host: viewer, assetId: r.asset_id, title: r.source_name,
      onClose: () => { closeViewer(); main.querySelector(`[data-key="play-${r.id}"]`)?.focus(); } }) };
  };
  const closeViewer = () => {
    watching?.panel.destroy(); watching = null; replace(viewer);
    main.querySelectorAll('[data-live-row] .btn-watch').forEach((b) => b.setAttribute('aria-pressed', 'false'));
  };
  const openViewer = (r, key = `watch-${r.id}`) => {
    closeViewer();
    const panel = livePanel({ api, recordingId: r.id, title: r.source_name, atLiveEdge: r.live_status === 'live',
      statusText: (st) => (st.state === 'live' ? shortLiveText(st) : liveStatusText(st)) });
    watching = { id: r.id, panel };
    miniPlayer({ host: viewer, title: r.source_name, body: panel.node,
      onClose: () => { closeViewer(); main.querySelector(`[data-key="${key}"]`)?.focus(); } });
    main.querySelectorAll('[data-live-row] .btn-watch').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.key === `live-${r.id}`)));
    viewer.querySelector('video')?.focus();
  };

  // Détail de l'enregistrement sélectionné sur la timeline (relu à chaque actualisation).
  function drawDetail() {
    const r = tlRecs.find((x) => x.id === selectedRec);
    const focused = detail.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    if (!r) {
      replace(detail, h('p', { class: 'help' }, selectedRec ? 'Cet enregistrement n’est plus dans la plage affichée.'
        : 'Cliquez un enregistrement sur la timeline pour afficher son détail, le regarder ou ouvrir le média.'));
      return;
    }
    const pb = recordingPlayback(r);
    const ended = r.ended_at ? formatDate(r.ended_at) : r.status === 'receiving' ? 'En cours' : '—';
    replace(detail, h('section', { class: 'card itl-detail', 'aria-labelledby': 'h-tl-detail', 'data-tl-detail': r.id },
      h('div', { class: 'itl-detail-head' }, h('h3', { id: 'h-tl-detail' }, `${r.source_name} — ${formatDate(r.started_at)}`),
        badge(RECORDING_STATES, r.status)),
      h('dl', { class: 'meta compact' },
        h('dt', {}, 'Début'), h('dd', {}, formatDate(r.started_at)),
        h('dt', {}, 'Fin'), h('dd', {}, ended),
        h('dt', {}, 'Durée'), h('dd', {}, formatDuration(r.duration_seconds)),
        h('dt', {}, 'Volume'), h('dd', {}, formatBytes(r.bytes_received)),
        h('dt', {}, 'Débit moyen'), h('dd', {}, bitrate(r)),
        r.end_reason ? [h('dt', {}, 'Raison de fin'), h('dd', {}, END_REASONS[r.end_reason] || r.end_reason)] : null,
        h('dt', {}, 'Dossier'), h('dd', {}, r.folder_id ? folderLabel(r.folder_id) : '—')),
      r.error ? h('p', { class: 'field-error' }, r.error) : null,
      pb.text && !pb.play ? h('p', { class: 'help' }, pb.text) : null,
      h('div', { class: 'actions' },
        (() => {                         // STOP depuis le détail d'un enregistrement en cours
          const src = lastSources.find((x) => x.id === r.source_id);
          return r.status === 'receiving' && src?.can_record && src.rec_armed
            ? h('button', { type: 'button', class: 'btn btn-small btn-danger', 'data-key': `tl-stop-${r.id}`, onclick: () => recAction(src, false) }, '■ Arrêter l’enregistrement (STOP)') : null;
        })(),
        pb.play ? playButton(r) : null, pb.live ? watchButton(r) : null,
        r.asset_id ? h('a', { class: 'btn btn-small', href: `#/assets/${r.asset_id}`, 'data-key': `tl-open-${r.id}` }, 'Ouvrir le média') : null,
        retryButton(r, `tl-retry-${r.id}`))));
    if (focused) detail.querySelector(`[data-key="${focused}"]`)?.focus({ preventScroll: true });
  }


  const chips = (counts) => h('ul', { class: 'chips', 'aria-label': 'Enregistrements par état' },
    h('li', {}, h('a', { class: 'chip', href: '#/ingest', 'aria-current': !statusFilter ? 'page' : null }, 'Tous',
      h('strong', {}, String(ENDED.reduce((a, k) => a + (counts[k] || 0), 0))))),
    Object.entries(RECORDING_STATES).filter(([k]) => ENDED.includes(k)).map(([k, [label]]) => h('li', {}, h('a', { class: 'chip', href: `#/ingest?status=${k}`,
      'aria-current': statusFilter === k ? 'page' : null }, label, h('strong', {}, String(counts[k] || 0))))));

  const schedule = (sources, recordings) => {
    clearTimeout(timer);
    if (signal.aborted) return;
    timer = setTimeout(() => { if (document.hidden) { schedule(sources, recordings); return; } load({ quiet: true }); },
      refreshDelay(sources, recordings));
  };

  async function load({ quiet = false } = {}) {
    if (!quiet) replace(live, loadingState('Chargement des ingests…'));
    let src, recs, active, tl;
    try {
      // Page Ingest : SRT et RTMP (MXL : page MXL, un seul parcours par protocole).
      [src, recs, active, tl] = await Promise.all([api.ingestSources(signal, PAGE_PROTOCOLS),
        api.ingestRecordings({ status: statusFilter || ENDED.join(','), protocol: PAGE_PROTOCOLS, limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE }, signal),
        api.ingestRecordings({ status: 'receiving', protocol: PAGE_PROTOCOLS, limit: 100 }, signal),
        fetchTimeline(timeline.window())]);
    } catch (err) {
      if (err.name === 'AbortError' || signal.aborted) return;
      if (quiet) { formMessage(msg, 'error', `Actualisation interrompue : ${err.message}`); schedule([], []); return; }
      replace(live, errorState(err, { onRetry: () => load(), what: 'les ingests' }));
      return;
    }
    if (signal.aborted) return;
    lastSources = src.items;
    planBtn.hidden = !lastSources.some((x) => x.can_record);
    try { mediaTok = await mediaToken(api); } catch { mediaTok = null; }      // sans jeton : blocs sans vignette
    if (tl) takeTimeline(tl);
    timeline.setData(src.items, tlRecs, tlSlots);
    drawDetail();
    const receiving = new Map(active.items.map((r) => [r.id, r]));
    const children = [];
    if (!src.service_online) {
      children.push(stateBox({ kind: 'offline', title: 'Service d’enregistrement injoignable',
        message: 'Aucun flux ne peut être reçu pour l’instant. Les enregistrements déjà terminés restent disponibles ; un administrateur doit vérifier le service « ingest ».' }));
    }
    const counts = { listening: src.items.filter((s) => s.state === 'listening').length, receiving: src.items.filter((s) => s.state === 'receiving').length };
    const config = [];
    config.push(h('section', { 'aria-labelledby': 'h-sources' },
      h('div', { class: 'section-head' }, h('h2', { id: 'h-sources' }, 'Sources'),
        src.items.length ? h('p', { class: 'help', role: 'status' }, `${src.items.length} source${src.items.length > 1 ? 's' : ''} · ${counts.listening} en écoute · `,
          counts.receiving ? h('strong', {}, `${counts.receiving} en réception`) : '0 en réception') : null),
      src.items.length ? h('ul', { class: 'ingest-sources' }, src.items.map((s) => sourceCard(s, receiving.get(s.current_recording_id))))
        : stateBox({ kind: 'empty', title: 'Aucune source',
          message: admin ? 'Créez une source en haut de la page : « Nouvelle source » (SRT ou RTMP).'
            : 'Aucune source ne dépose dans les dossiers auxquels vous avez accès. Un administrateur peut en créer une.' })));
    config.push(destinations(src.items));
    // Configuration à part : repliée par défaut (la timeline remplace la vue des sources), ouverte s'il n'y a
    // encore aucune source ; état mémorisé pour la session.
    children.push(h('details', { class: 'ingest-config', id: 'ingest-config', open: configOpen || !src.items.length,
      ontoggle: (e) => { configOpen = e.currentTarget.open; sessionStorage.setItem('mam.ingest.config', configOpen ? 'open' : 'closed'); } },
    h('summary', { 'data-key': 'config-summary' }, `Sources et destinations (${src.items.length} source${src.items.length > 1 ? 's' : ''})`), config));
    const info = { pages: Math.max(1, Math.ceil(recs.total / PAGE_SIZE)) };
    children.push(liveSection(active.items), h('section', { 'aria-labelledby': 'h-recs' }, h('h2', { id: 'h-recs' }, 'Enregistrements'), chips(recs.counts),
      recs.items.length ? h('div', { class: 'table-wrap' }, h('table', {},
        h('caption', {}, `${recs.total} enregistrement${recs.total > 1 ? 's' : ''}${info.pages > 1 ? ` — page ${page} sur ${info.pages}` : ''}`),
        h('thead', {}, h('tr', {}, ['Source', 'État', 'Début', 'Durée', 'Taille', 'Débit', 'Fin', 'Erreur', 'Média'].map((c) => h('th', { scope: 'col' }, c)))),
        h('tbody', {}, recs.items.map(recordingRow))))
        : stateBox({ kind: 'empty', title: statusFilter ? 'Aucun enregistrement dans cet état' : 'Aucun enregistrement terminé',
          message: statusFilter ? null : 'Chaque flux reçu apparaît ici, puis comme média dans le dossier de destination.' }),
      info.pages > 1 ? h('nav', { class: 'pager', 'aria-label': 'Pagination' },
        h('button', { type: 'button', class: 'btn', disabled: page <= 1, onclick: () => navigate('/ingest', { ...params, page: page - 1 }) }, '← Précédente'),
        h('span', {}, `Page ${page} sur ${info.pages}`),
        h('button', { type: 'button', class: 'btn', disabled: page >= info.pages, onclick: () => navigate('/ingest', { ...params, page: page + 1 }) }, 'Suivante →')) : null));
    const active_ = document.activeElement;
    const keep = focusKey || (live.contains(active_) ? active_?.dataset?.key : null);
    replace(live, ...children);
    if (keep) { live.querySelector(`[data-key="${keep}"]`)?.focus({ preventScroll: true }); focusKey = null; }
    schedule(src.items, [...active.items, ...recs.items]);
  }

  replace(main, pageHeader('Ingest'), loadingState('Chargement…'));
  try {
    const known = await api.ingestProtocols(signal);
    protos = PAGE_PROTOCOLS.split(',').map((id) => known.find((p) => p.protocol === id)).filter(Boolean);
  } catch (err) {
    timeline.destroy();
    if (signal.aborted) return undefined;
    replace(main, pageHeader('Ingest'), errorState(err, { onRetry: () => navigate('/ingest', params), what: 'les protocoles d’ingest' }));
    return undefined;
  }
  [pivot, storages] = await Promise.all([api.pivotSettings(signal).catch(() => null),
    api.storages(signal).then((d) => d.items).catch(() => [])]);
  const newBtn = admin && protos.length ? h('button', { type: 'button', class: 'btn btn-primary', id: 'new-source', onclick: () => openForm() }, icon('ingest'), 'Nouvelle source') : null;
  replace(main, pageHeader('Ingest', newBtn),
    h('p', { class: 'help' }, 'Réception de vidéos en direct par SRT ou RTMP : chaque source écoute en permanence (signal visible) et n’enregistre qu’entre ● REC et ■ STOP ou pendant un créneau planifié (glissez sur une ligne de la timeline pour planifier), tel quel, sans réencodage. Chaque enregistrement est déposé dans la médiathèque où vignette et proxy sont générés comme pour un dépôt.',
      admin ? '' : ' La configuration des sources demande le droit « Ingest : gérer ».'),
    msg, formHost,
    h('section', { 'aria-labelledby': 'h-timeline' },
      h('div', { class: 'section-head' }, h('h2', { id: 'h-timeline' }, 'Timeline des sources'),
        h('div', { class: 'actions' },
          planBtn)),
      timeline.node, detail),
    viewer, live);
  await load();
  return () => { clearTimeout(timer); timeline.destroy(); watching?.panel.destroy(); };
}
