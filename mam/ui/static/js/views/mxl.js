// MXL (bêta, administrateurs) : domaines MXL du serveur, domaine par défaut et son changement, flux et mesures de
// tous les domaines, enregistrement d'un flux depuis son propre domaine (plusieurs domaines en même temps) ;
// en direct. Inspirée de MXL Info GUI (cbcrc/mxl-hands-on), adaptée à Theia. Le domaine n'est présenté comme actif
// que lorsque le service d'ingest l'utilise réellement (statut « applied » renvoyé par l'API) ; droits, validation
// et journalisation sont faits par l'API.
import { announce, busy, confirmDialog, errorState, formMessage, h, loadingState, markInvalid, pageHeader, replace,
  stateBox } from '../dom.js';
import { assetPlayer, openIcon, playIcon } from '../assetplayer.js';
import { copyText } from '../copy.js';
import { formatBytes, formatDate, formatDuration } from '../format.js';
import { icon } from '../icons.js';
import { livePanel } from '../livepanel.js';
import { ingestTargets } from './ingest.js';
import { folderPath, uploadableFolders } from '../perm.js';
import { isGone } from '../polling.js';
import { LOCALE } from '../i18n.js';

// --- Logique sans DOM (testée dans tests/ui) ---------------------------------------------------------------

export const STATUS = {
  applied: ['Appliqué', 'badge-ok', 'Pris en compte par le service d’ingest.'],
  pending: ['En attente', 'badge-warn', 'Changement enregistré ; le service d’ingest le prend en compte dans quelques secondes.'],
  failed: ['Échec', 'badge-error', 'Le service d’ingest n’a pas pu prendre ce domaine en compte.'],
  unknown: ['Non confirmé', 'badge-warn', 'Service d’ingest injoignable : prise en compte non confirmée (elle aura lieu à son redémarrage).'],
  not_configured: ['Non configuré', 'badge-plain', 'MXL n’est pas activé sur ce serveur.'],
};

export const domainName = (rel) => (rel ? rel : 'racine');

/** Chemin relatif saisi : même règle que l'API (1 ou 2 niveaux, sans accent ni « .. »). Message, ou null. */
export function domainInputError(value) {
  const v = (value || '').trim().replace(/^\/+|\/+$/g, '');
  if (!v) return null;                                                     // la racine
  if (v.split('/').some((p) => p === '..' || p === '.')) return 'Chemin sous la racine uniquement (sans « .. »).';
  if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}(\/[A-Za-z0-9][A-Za-z0-9._-]{0,63})?$/.test(v)) {
    return '1 ou 2 niveaux, lettres sans accent, chiffres, . _ - (ex. domain_1).';
  }
  if (v.endsWith('.mxl-flow')) return 'C’est un flux, pas un domaine.';
  return null;
}

/** Mesures en direct utiles, à partir des champs de mxl-info. */
export function liveSummary(live) {
  if (!live) return null;
  const parts = [];
  if (live['Latency (grains, ms)']) parts.push(`latence ${live['Latency (grains, ms)']}`);
  if (live['Head index']) parts.push(`index ${live['Head index']}`);
  if (live['Grain/sample rate']) parts.push(live['Grain/sample rate']);
  return parts.length ? parts.join(' · ') : null;
}

/** Étapes affichées pendant un changement de domaine. */
export function changeSteps(st, target) {
  const steps = [{ label: 'Domaine validé et enregistré', state: 'ok' }];
  if (st.requested !== target) steps.push({ label: 'Demande remplacée par une autre', state: 'error' });
  else if (st.status === 'applied') steps.push({ label: 'Appliqué par le service d’ingest', state: 'ok' });
  else if (st.status === 'failed') steps.push({ label: `Refusé par le service d’ingest : ${st.apply_error || 'raison inconnue'}`, state: 'error' });
  else if (st.status === 'unknown') steps.push({ label: 'Service d’ingest injoignable : application non confirmée', state: 'warn' });
  else steps.push({ label: 'Application par le service d’ingest…', state: 'wait' });
  return steps;
}

const KIND = { video: 'Vidéo', audio: 'Audio', data: 'Données', other: 'Autre' };

export const FLOW_STATE = {
  active: ['Actif', 'badge-ok', 'Un écrivain écrit ce flux.'],
  interrupted: ['Interruption', 'badge-warn', 'Écrivain présent, mais plus aucune écriture depuis plus de 3 s.'],
  stopped: ['Arrêté', 'badge-plain', 'Aucun écrivain : l’application MXL n’écrit pas ce flux.'],
};
export const REC_STATE = {
  starting: ['Démarrage', 'badge-info'], recording: ['En cours', 'badge-error'], finalizing: ['Finalisation', 'badge-warn'],
  done: ['Terminé', 'badge-ok'], error: ['Erreur', 'badge-error'], stopped: ['Arrêté', 'badge-plain'],
};

/** Débit lisible : « 497,7 Mbit/s » ; null (inconnu) reste distinct de 0 (« 0 bit/s »). */
export function bitrateText(bytesPerSecond) {
  if (bytesPerSecond === null || bytesPerSecond === undefined) return null;
  const bits = bytesPerSecond * 8;
  const fmt = (v, u) => `${v.toLocaleString(LOCALE, { maximumFractionDigits: 1 })} ${u}`;
  if (bits >= 1e9) return fmt(bits / 1e9, 'Gbit/s');
  if (bits >= 1e6) return fmt(bits / 1e6, 'Mbit/s');
  if (bits >= 1e3) return fmt(bits / 1e3, 'kbit/s');
  return fmt(bits, 'bit/s');
}

export const MXL_LIVE_TYPE = 'video/mp4; codecs="avc1.42E01F"';    // vidéo seule (H.264 Constrained Baseline)

/** Texte d'état du lecteur de lecture en direct d'un flux MXL. */
export function liveText(st) {
  switch (st.state) {
    case 'loading': return 'Démarrage de la lecture…';
    case 'live': return `En direct${st.latency != null ? ` · retard d’environ ${Math.max(1, Math.round(st.latency))} s` : ''} · aperçu léger (288 lignes, 12,5 i/s), sans son`;
    case 'waiting': return 'Démarrage : premiers segments dans quelques secondes…';
    case 'ended': return 'Lecture arrêtée.';
    case 'unsupported': return st.message || 'Ce navigateur ne sait pas lire cette vidéo en direct.';
    default: return `Lecture interrompue : ${st.message || 'erreur inconnue'}.`;
  }
}

/** Domaine d'un enregistrement MXL : le sien, ou (anciens enregistrements) celui choisi par défaut sur la page. */
export function recDomainText(r, label = domainName) {
  return r.domain === null || r.domain === undefined ? 'domaine par défaut' : label(r.domain);
}

/** Destination d'un enregistrement MXL, en clair (fonction pure, testée). */
export function destText(r) {
  if (!r.storage_id) return 'Stockage objet de Theia';
  return `Stockage « ${r.storage_name || 'supprimé'} »${r.storage_subdir ? `, dossier « ${r.storage_subdir} »` : ''}`;
}

/** Format en clair (codec) d'après le type MIME MXL. */
export function formatText(mediaType) {
  return { 'video/v210': 'vidéo non compressée 10 bits 4:2:2 (v210)', 'audio/float32': 'audio PCM non compressé, flottant 32 bits',
    'video/smpte291': 'données auxiliaires SMPTE 291' }[mediaType] || mediaType || null;
}

/** Courbe du débit (SVG, valeurs mesurées seulement ; rien s'il y a moins de 2 points). */
export function sparkline(history, width = 220, height = 40) {
  const pts = (history || []).filter((p) => Array.isArray(p) && Number.isFinite(p[1]));
  if (pts.length < 2) return null;
  const max = Math.max(...pts.map((p) => p[1])) || 1;
  const coords = pts.map((p, i) => `${(i * width / (pts.length - 1)).toFixed(1)},${(height - (p[1] / max) * (height - 4) - 2).toFixed(1)}`);
  return coords.join(' ');
}
const rateText = (f) => (f.rate ? (f.kind === 'audio' ? f.rate : `${f.rate} i/s`) : '');
const nf = (v, d = 2) => v.toLocaleString(LOCALE, { maximumFractionDigits: d });

/** Cadence nominale en nombre : « 25 », « 30000/1001 », « 48000 Hz » → 25, 29.97…, 48000 ; null si illisible. */
export function rateValue(rate) {
  const m = String(rate ?? '').match(/^\s*(\d+(?:\.\d+)?)\s*(?:\/\s*(\d+))?/);
  if (!m) return null;
  const den = Number(m[2] || 1);
  return den ? Number(m[1]) / den : null;
}

/** Cadence mesurée comparée à la nominale : null si l'une manque ; ok si l'écart est d'au plus 2 %. */
export function cadenceCheck(f) {
  const nominal = rateValue(f?.rate);
  const measured = f?.measured?.grain_rate;
  if (!nominal || measured === null || measured === undefined) return null;
  const deviation = (measured - nominal) / nominal;
  return { nominal, measured, deviation, ok: Math.abs(deviation) <= 0.02 };
}

/** Latence de mxl-info « 2, [55.53 .. 95.53] » → { grains: 2, min: 55.53, max: 95.53 } ; null si illisible. */
export function parseLatency(text) {
  const m = String(text ?? '').match(/^\s*(\d+)\s*(?:,\s*\[\s*([\d.]+)\s*\.\.\s*([\d.]+)\s*\])?/);
  if (!m) return null;
  return { grains: Number(m[1]), min: m[2] !== undefined ? Number(m[2]) : null, max: m[3] !== undefined ? Number(m[3]) : null };
}

export function latencyText(text, kind) {
  const l = parseLatency(text);
  if (!l) return null;
  const unit = kind === 'audio' ? (l.grains > 1 ? 'échantillons' : 'échantillon') : (l.grains > 1 ? 'grains' : 'grain');
  const lo = l.min === null ? null : nf(l.min, 1); const hi = l.max === null ? lo : nf(l.max, 1);
  const ms = lo === null ? '' : lo === hi ? ` · ${lo} ms` : ` · ${lo} à ${hi} ms`;
  return `${l.grains.toLocaleString(LOCALE)} ${unit}${ms}`;
}

/** Durée écoulée lisible (secondes) : « 0,04 s », « 12 s », « 3 min », « 2 h » ; null si inconnue. */
export function ageText(seconds) {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return null;
  const s = Math.max(0, seconds);
  if (s < 10) return `${nf(s, s < 1 ? 2 : 1)} s`;
  if (s < 120) return `${Math.round(s)} s`;
  if (s < 7200) return `${Math.round(s / 60)} min`;
  return `${Math.round(s / 3600)} h`;
}

/** Âge de la dernière écriture au moment du relevé (pas « maintenant » : les mesures datent de quelques secondes). */
export function writeAge(lastWriteIso, measuredAtIso) {
  const w = Date.parse(lastWriteIso || ''); const at = Date.parse(measuredAtIso || '');
  return Number.isNaN(w) || Number.isNaN(at) ? null : (at - w) / 1000;
}

/** Signal en une ligne : « 1920×1080p25 · 10 bits 4:2:2 » ou « 2 voies · 48 kHz · 32 bits ». */
export function signalSummary(f) {
  if (f.kind === 'video') {
    const fps = rateValue(f.rate);
    const scan = f.interlace === 'progressive' ? 'p' : f.interlace ? 'i' : null;      // balayage inconnu : cadence à part
    const size = f.width && f.height ? `${f.width}×${f.height}${fps && scan ? `${scan}${nf(fps)}` : fps ? ` · ${nf(fps)} i/s` : ''}`
      : fps ? `${nf(fps)} i/s` : null;
    return [size, f.bit_depth ? `${f.bit_depth} bits` : null, f.sampling].filter(Boolean).join(' · ') || null;
  }
  if (f.kind === 'audio') {
    const hz = rateValue(f.rate);
    return [f.channels ? `${f.channels} voie${f.channels > 1 ? 's' : ''}` : null, hz ? (hz >= 1000 ? `${nf(hz / 1000, 1)} kHz` : `${nf(hz)} Hz`) : null,
      f.bit_depth ? `${f.bit_depth} bits` : null].filter(Boolean).join(' · ') || null;
  }
  return formatText(f.media_type);
}

/** Profondeur du tampon MXL en durée : grains (vidéo) ou longueur en échantillons (audio) ÷ cadence nominale. */
export function bufferText(f) {
  const rate = rateValue(f.rate);
  const n = Number(f.live?.[f.kind === 'audio' ? 'Buffer length' : 'Grain count']);
  if (!Number.isFinite(n) || n <= 0) return null;
  const unit = f.kind === 'audio' ? 'échantillons' : (n > 1 ? 'grains' : 'grain');
  return `${n.toLocaleString(LOCALE)} ${unit}${rate ? ` (${nf((n / rate) * 1000, 0)} ms)` : ''}`;
}

const fold = (s) => String(s ?? '').normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();

/** Filtre de la liste : texte (libellé, identifiant, groupe, description ; casse et accents ignorés), état, type. */
export function filterFlows(flows, { q = '', state = '', kind = '' } = {}) {
  const words = fold(q).split(/\s+/).filter(Boolean);
  return (flows || []).filter((f) => (!state || f.state === state) && (!kind || f.kind === kind)
    && words.every((w) => fold(`${f.label} ${f.id} ${f.group || ''} ${f.description || ''}`).includes(w)));
}

/** Flux regroupés par fonction média (group hint NMOS), dans l'ordre de la liste ; sans groupe : à la fin. */
export function groupFlows(flows) {
  const groups = new Map();
  for (const f of flows || []) {
    const k = f.group || '';
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k).push(f);
  }
  return [...groups].sort((a, b) => (a[0] === '') - (b[0] === '')).map(([name, items]) => ({ name: name || null, flows: items }));
}

/** Compteurs de l'en-tête : flux par état et débit total des flux actifs (null si aucun débit connu). */
export function flowCounts(flows) {
  const c = { total: 0, active: 0, interrupted: 0, stopped: 0, bytes: null };
  for (const f of flows || []) {
    c.total += 1;
    if (c[f.state] !== undefined) c[f.state] += 1;
    const b = f.measured?.bytes_per_second;
    if (f.state === 'active' && Number.isFinite(b)) c.bytes = (c.bytes || 0) + b;
  }
  return c;
}

// Champs de mxl-info (SDK MXL), traduits ; les horodatages (ns depuis l'époque Unix) sont convertis en dates.
const INFO_LABELS = {
  Version: 'Version du flux', 'Struct size': 'Taille de la structure (octets)', Format: 'Type (SDK)',
  'Grain/sample rate': 'Cadence (SDK)', 'Commit batch size': 'Lot de validation', 'Sync batch size': 'Lot de synchronisation',
  'Payload Location': 'Emplacement des données', 'Device Index': 'Périphérique', Flags: 'Indicateurs', 'Grain count': 'Grains du tampon',
  'Channel count': 'Voies', 'Buffer length': 'Longueur du tampon (échantillons)', 'Head index': 'Index de tête',
  'Last write time': 'Dernière écriture', 'Last read time': 'Dernière lecture', 'Latency (grains, ms)': 'Latence (grains, ms)', Active: 'Actif (SDK)',
};
export function nsToIso(value) {
  if (!/^\d{16,20}$/.test(String(value ?? ''))) return null;
  const ms = Number(BigInt(value) / 1000000n);
  return Number.isFinite(ms) && ms > 0 ? new Date(ms).toISOString() : null;
}
/** Lignes de la table « Toutes les informations » : [libellé, valeur affichée, clé brute]. */
export function infoRows(live) {
  return Object.entries(live || {}).map(([k, v]) => {
    let shown = v;
    if (/time$/i.test(k)) { const iso = nsToIso(v); shown = iso ? formatDate(iso) : v; }
    else if (k === 'Payload Location' && v === 'Host') shown = 'mémoire de l’hôte (Host)';
    else if (k === 'Device Index' && v === '-1') shown = 'aucun (-1, mémoire hôte)';
    else if (k === 'Active') shown = v === 'true' ? 'oui' : v === 'false' ? 'non' : v;
    return [INFO_LABELS[k] || k, shown, k];
  });
}

// --- Page -------------------------------------------------------------------------------------------------

export async function render({ api, main, signal, state: appState, params = {} }) {
  const title = 'MXL';
  const beta = h('span', { class: 'badge badge-warn', title: 'Fonction expérimentale, potentiellement limitée' }, 'Bêta');
  const header = () => pageHeader(title, beta);
  replace(main, header(), loadingState('Lecture des domaines MXL…'));
  let st;
  try { st = await api.mxlStatus(signal); } catch (err) {
    if (signal.aborted) return undefined;
    replace(main, header(), errorState(err, { onRetry: () => render({ api, main, signal, params }), what: 'l’état MXL' }));
    return undefined;
  }
  const intro = h('p', { class: 'help' }, 'MXL (Media eXchange Layer) échange des flux non compressés en mémoire partagée, ',
    h('strong', {}, 'sur ce serveur uniquement'), '. Theia lit les flux de tous les domaines, en montre l’aperçu et le débit, et les enregistre comme médias depuis cette page (chaque enregistrement depuis le domaine de son flux). ',
    'Fonction ', h('strong', {}, 'bêta'), ' : elle ne remplace pas l’ingest SRT ni les dépôts.');
  if (!st.configured) {
    replace(main, header(), intro, stateBox({ kind: 'info', title: 'MXL n’est pas activé sur ce serveur',
      message: 'Activez-le avec scripts/install.sh (activé par défaut ; --mxl-domain pour choisir la racine des domaines). Voir docs/installation.md, « Ingest MXL ».' }));
    return undefined;
  }
  let viewed = params.domain ?? st.requested;          // domaine dont on affiche les flux
  let flows = null;
  let timer = null;
  let changing = null;                                 // { target, started, host }
  let selected = params.flow || null;                  // flux choisi (fiche détaillée)
  let recordings = [];
  let player = null;                                                   // lecteur flottant d'un enregistrement terminé
  const playerHost = h('div');
  let storages = [];                                   // destinations possibles (mêmes règles que l'ingest SRT)
  api.storages(signal).then((d) => { storages = d.items || []; if (!detailHost.contains(document.activeElement)) drawDetail(); }).catch(() => {});
  let watching = null;                                 // lecteur ouvert : { flow, panel, session? }
  const detailHost = h('section', { class: 'mxl-detail', 'aria-labelledby': 'h-mxl-flow', id: 'mxl-detail' });
  const recHost = h('section', { class: 'card', 'aria-labelledby': 'h-mxl-recs' });
  const liveHost = h('div', { 'aria-live': 'polite' });                // lecteur vidéo : hors de la fiche actualisée
  const msg = h('div', { 'aria-live': 'polite' });
  // La carte est redessinée à chaque actualisation (5 s) : le formulaire « Changer le domaine » a son propre
  // emplacement, hors de la partie redessinée, pour rester ouvert sans perdre la saisie ni le focus.
  const activeBody = h('div', {});
  const changeHost = h('div', {});
  const activeHost = h('section', { class: 'card', 'aria-labelledby': 'h-mxl-active' }, activeBody, changeHost);
  const domainsHost = h('section', { class: 'card', 'aria-labelledby': 'h-mxl-domains' });
  const flowsHost = h('section', { class: 'card', 'aria-labelledby': 'h-mxl-flows' });
  const label = (rel) => st.domains.find((d) => d.domain === rel)?.label || domainName(rel);

  // Domaine actif et services --------------------------------------------------------------------------------
  function drawActive() {
    const [txt, cls, help] = STATUS[st.status] || [st.status, 'badge-plain', ''];
    const ok = st.services.every((x) => x.state === 'ok');
    // Le domaine par défaut ne limite rien : seulement affiché à l'ouverture et proposé pour les enregistrements. Une
    // seule ligne quand tout va bien ; le détail (domaine encore utilisé, erreur) seulement s'il n'est pas appliqué.
    replace(activeBody,
      h('div', { class: 'mxl-default' },
        h('h2', { id: 'h-mxl-active' }, 'Domaine par défaut'),
        h('span', { id: 'mxl-applied', class: 'mxl-default-name' }, h('strong', {}, label(st.requested)), ' ',
          h('span', { class: 'mono help' }, `/${st.requested}`)),
        h('span', { class: `badge ${cls}`, id: 'mxl-status', title: help }, txt),
        h('span', { class: 'mxl-default-actions' },
          h('button', { type: 'button', class: 'btn btn-small requires-online', id: 'mxl-change', onclick: () => openChange() }, 'Changer…'),
          st.previous !== null && st.previous !== undefined && st.previous !== st.requested
            ? h('button', { type: 'button', class: 'btn btn-small btn-quiet requires-online', id: 'mxl-revert', onclick: () => revert() }, `Revenir à « ${label(st.previous)} »`) : null)),
      st.root_state !== 'ok' ? stateBox({ kind: 'error', title: 'Racine des domaines MXL indisponible', message: st.root_message }) : null,
      st.status !== 'applied' ? h('p', { class: `notice ${st.status === 'failed' ? 'notice-error' : 'notice-warn'}`, id: 'mxl-status-why' }, help,
        st.apply_error ? ` ${st.apply_error}` : '',
        st.applied !== null && st.applied !== undefined && st.applied !== st.requested ? [' Domaine encore pris en compte : ', h('strong', {}, label(st.applied)), '.'] : '') : null,
      h('p', { class: 'help' }, 'Domaine affiché à l’ouverture de la page et proposé pour les enregistrements. Il ne limite rien : chaque enregistrement lit le domaine de son flux, et plusieurs domaines peuvent être enregistrés en même temps.'),
      h('details', { class: 'mxl-services', open: !ok }, h('summary', {}, ok ? 'Services MXL : tous OK' : 'Services MXL : attention requise'),
        h('div', { class: 'table-wrap' }, h('table', { class: 'table compact' },
          h('thead', {}, h('tr', {}, ['Service', 'Rôle', 'État'].map((c) => h('th', { scope: 'col' }, c)))),
          h('tbody', {}, st.services.map((x) => h('tr', {}, h('td', { class: 'mono' }, x.name), h('td', {}, x.role),
            h('td', {}, h('span', { class: `badge badge-${{ ok: 'ok', warning: 'warn', error: 'error', unknown: 'warn' }[x.state]}` },
              { ok: 'OK', warning: 'Attention', error: 'Erreur', unknown: 'Inconnu' }[x.state]), ' ', x.message)))))),
        h('p', { class: 'help' }, 'Les applications MXL qui écrivent les flux sont hors de Theia : leur activité se voit dans la liste des flux (« actif »).')),
      changing ? changing.host : null, msg);
  }


  // Changement de domaine -----------------------------------------------------------------------------------
  function openChange(preset) {
    const choices = st.domains.filter((d) => d.domain !== st.requested);
    const custom = h('input', { id: 'mxl-domain-input', autocomplete: 'off', spellcheck: 'false', placeholder: 'domain_1',
      value: preset ?? '', 'aria-describedby': 'mxl-domain-help' });
    const radios = choices.map((d) => h('div', { class: 'radio-card' },
      h('input', { type: 'radio', name: 'mxl-target', id: `mxl-t-${d.domain || 'root'}`, value: d.domain, checked: preset === d.domain }),
      h('label', { for: `mxl-t-${d.domain || 'root'}` }, h('strong', {}, d.label), ' ', h('span', { class: 'mono help' }, `/${d.domain}`)),
      h('p', { class: 'help' }, `${d.flows} flux dont ${d.active_flows} actif${d.active_flows > 1 ? 's' : ''}`, d.description ? ` — ${d.description}` : '')));
    const formMsg = h('div', { 'aria-live': 'polite' });
    const preview = h('div', { 'aria-live': 'polite' });
    const verify = h('button', { type: 'button', class: 'btn' }, 'Vérifier');
    const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Enregistrer');
    const cancel = h('button', { type: 'button', class: 'btn btn-quiet', onclick: () => { replace(changeHost); document.querySelector('#mxl-change')?.focus(); } }, 'Annuler');
    const target = () => {
      const r = form.querySelector('input[name=mxl-target]:checked');
      return (custom.value.trim() ? custom.value : r ? r.value : '').trim().replace(/^\/+|\/+$/g, '');
    };
    async function check() {
      form.querySelectorAll('.field-error').forEach((el) => el.remove()); custom.removeAttribute('aria-invalid');
      const t = target();
      if (!t && !form.querySelector('input[name=mxl-target]:checked') && !radios.length && !custom.value) { markInvalid(custom, 'Choisissez ou saisissez un domaine.'); return null; }
      const err = domainInputError(t);
      if (err) { markInvalid(custom, err); custom.focus(); return null; }
      if (t === st.requested) { markInvalid(custom, 'C’est déjà le domaine demandé.'); return null; }
      replace(preview, h('p', { class: 'help' }, 'Lecture du domaine…'));
      try {
        const f = await api.mxlDomainFlows(t, signal);
        if (!f.readable) { replace(preview); markInvalid(custom, f.error); custom.focus(); return null; }
        const active = f.flows.filter((x) => x.active).length;
        replace(preview, h('p', { class: 'form-msg form-msg-ok', role: 'status' }, `Domaine « ${label(t)} » lisible : ${f.flows.length} flux, dont ${active} actif${active > 1 ? 's' : ''}.`));
        return { t, f };
      } catch (e2) { replace(preview, h('p', { class: 'form-msg form-msg-error', role: 'alert' }, `Vérification impossible : ${e2.message}`)); return null; }
    }
    verify.addEventListener('click', check);
    const form = h('form', { class: 'card inset', id: 'mxl-change-form', 'aria-labelledby': 'h-mxl-change', novalidate: true },
      h('h3', { id: 'h-mxl-change' }, 'Changer le domaine par défaut'),
      radios.length ? h('fieldset', {}, h('legend', {}, 'Domaines trouvés sous la racine'), radios)
        : h('p', { class: 'help' }, 'Aucun autre domaine trouvé sous la racine (un domaine est un dossier avec un domain_def.json ou des flux).'),
      h('div', { class: 'field' }, h('label', { for: custom.id }, 'Ou saisir un domaine (chemin sous la racine)'), custom,
        h('p', { class: 'help', id: 'mxl-domain-help' }, 'Le domaine doit déjà exister : Theia ne crée ni ne modifie de domaine. Laisser vide et ne rien cocher pour revenir à la racine.')),
      preview, formMsg, h('div', { class: 'actions' }, verify, submit, cancel));
    // Choix exclusifs : saisir un chemin décoche les domaines, cocher un domaine vide la saisie.
    custom.addEventListener('input', () => form.querySelectorAll('input[name=mxl-target]').forEach((r) => { r.checked = false; }));
    form.addEventListener('change', (e) => { if (e.target.name === 'mxl-target') custom.value = ''; });
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const ok = await check();
      if (!ok) return;
      const sure = await confirmDialog({ title: `Domaine par défaut : « ${label(ok.t)} » ?`, confirmLabel: 'Changer le domaine par défaut', danger: false,
        message: 'Ce domaine sera affiché à l’ouverture de la page et proposé pour les enregistrements. Pris en compte en quelques secondes, sans redémarrage.',
        consequences: ['Les enregistrements en cours ne sont pas modifiés.',
          'Les nouveaux enregistrements utilisent toujours le domaine de leur flux, quel que soit ce choix.',
          'Les applications MXL (écrivains) ne sont pas modifiées.', 'Retour possible au domaine précédent depuis cette page.'] });
      if (!sure) return;
      busy(submit, true, 'Enregistrement…');
      try {
        st = await api.mxlSetDomain(ok.t);
        replace(changeHost);
        follow(ok.t);
      } catch (err) { formMessage(formMsg, 'error', `Domaine non changé : ${err.message}`); if (err.fields?.domain) markInvalid(custom, err.fields.domain); }
      busy(submit, false);
    });
    replace(changeHost, form);   // un seul formulaire, même après plusieurs clics sur « Changer… »
    (radios.length ? form.querySelector('input[name=mxl-target]') : custom).focus();
  }

  function drawSteps() {
    if (!changing) return;
    const steps = changeSteps(st, changing.target);
    const icons = { ok: '✓', error: '✗', warn: '!', wait: '…' };
    replace(changing.host, h('h3', {}, `Domaine par défaut : « ${label(changing.target)} »`),
      h('ol', { class: 'check-list', id: 'mxl-steps' }, steps.map((s) => h('li', { class: s.state === 'ok' ? 'ok' : s.state === 'error' ? 'ko' : '' },
        h('span', { 'aria-hidden': 'true' }, `${icons[s.state]} `), s.label))));
  }

  function follow(t) {
    changing = { target: t, started: Date.now(), host: h('div', { class: 'card inset', 'aria-live': 'polite' }) };
    viewed = t;
    tick(true);
  }

  async function revert() {
    const sure = await confirmDialog({ title: `Revenir au domaine par défaut « ${label(st.previous)} » ?`, confirmLabel: 'Revenir', danger: false,
      message: 'Pris en compte en quelques secondes, sans redémarrage.',
      consequences: ['Les enregistrements en cours ne sont pas modifiés.'] });
    if (!sure) return;
    const t = st.previous;
    try { st = await api.mxlRevertDomain(); follow(t); } catch (err) { formMessage(msg, 'error', `Retour impossible : ${err.message}`); }
  }

  // Domaines ------------------------------------------------------------------------------------------------
  function drawDomains() {
    replace(domainsHost, h('h2', { id: 'h-mxl-domains' }, 'Domaines'),
      st.domains.length ? h('div', { class: 'table-wrap' }, h('table', { class: 'table' },
        h('thead', {}, h('tr', {}, ['Domaine', 'Chemin', 'Flux', 'Identifiant', ''].map((c) => h('th', { scope: 'col' }, c)))),
        h('tbody', {}, st.domains.map((d) => h('tr', { class: d.domain === viewed ? 'is-checked' : null },
          h('td', {}, h('strong', {}, d.label), d.domain === st.applied ? [' ', h('span', { class: 'badge badge-ok' }, 'Par défaut')] : null,
            d.description ? h('div', { class: 'help' }, d.description) : null),
          h('td', { class: 'mono' }, `/${d.domain}`),
          h('td', {}, `${d.flows} (${d.active_flows} actif${d.active_flows > 1 ? 's' : ''})`),
          h('td', { class: 'mono help' }, d.id || '—'),
          h('td', {}, h('button', { type: 'button', class: 'btn btn-small', 'aria-pressed': String(d.domain === viewed),
            onclick: () => { viewed = d.domain; flows = null; selected = null; drawDomains(); drawFlows(); tick(false); flowsHost.scrollIntoView({ block: 'start' }); } }, 'Voir les flux'),
          d.domain !== st.requested ? h('button', { type: 'button', class: 'btn btn-quiet btn-small requires-online', onclick: () => openChange(d.domain) }, 'Utiliser…') : null))))))
        : stateBox({ kind: 'empty', title: 'Aucun domaine', message: 'Aucun flux ni domain_def.json sous la racine : aucune application MXL n’écrit encore sur ce serveur.' }));
  }

  // Flux : navigateur (liste groupée par fonction média + fiche d'informations) ----------------------------------
  // Structure créée une fois : la barre de filtres garde le focus et la saisie pendant les actualisations (5 s).
  const filter = { q: params.q || '', state: '', kind: '' };
  let rawOpen = false;                                  // « Toutes les informations » restée ouverte entre deux relevés
  const flowsTitle = h('h2', { id: 'h-mxl-flows' }, 'Flux');
  const domainSel = h('select', { id: 'mxl-view-domain', 'aria-label': 'Domaine affiché' });
  domainSel.addEventListener('change', () => { viewed = domainSel.value; flows = null; selected = null; drawFlows(); drawDomains(); tick(false); });
  const search = h('input', { type: 'search', id: 'mxl-flow-q', placeholder: 'Rechercher un flux (nom, identifiant, groupe)…',
    'aria-label': 'Rechercher un flux', value: filter.q, autocomplete: 'off' });
  search.addEventListener('input', () => { filter.q = search.value; drawFlows(); });
  const stateSel = h('select', { id: 'mxl-flow-state-filter', 'aria-label': 'Filtrer par état' },
    h('option', { value: '' }, 'Tous les états'), Object.entries(FLOW_STATE).map(([k, [t]]) => h('option', { value: k }, t)));
  stateSel.addEventListener('change', () => { filter.state = stateSel.value; drawFlows(); });
  const kindSel = h('select', { id: 'mxl-flow-kind-filter', 'aria-label': 'Filtrer par type' },
    h('option', { value: '' }, 'Tous les types'), Object.entries(KIND).map(([k, t]) => h('option', { value: k }, t)));
  kindSel.addEventListener('change', () => { filter.kind = kindSel.value; drawFlows(); });
  const summaryEl = h('p', { class: 'mxl-summary', id: 'mxl-summary', 'aria-live': 'off' });
  const listHost = h('div', { class: 'mxl-flow-list', id: 'mxl-flow-list' });
  const footHost = h('div');
  listHost.addEventListener('keydown', (e) => {                       // ↑ ↓ Début Fin : flux précédent / suivant
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(e.key)) return;
    const items = [...listHost.querySelectorAll('button.mxl-flow')];
    if (!items.length) return;
    const i = items.indexOf(document.activeElement);
    const next = e.key === 'Home' ? 0 : e.key === 'End' ? items.length - 1 : Math.min(items.length - 1, Math.max(0, i + (e.key === 'ArrowDown' ? 1 : -1)));
    e.preventDefault();
    choose(items[next].dataset.flow, true);
  });
  const browser = h('div', { class: 'mxl-browser' }, h('nav', { class: 'mxl-browser-list', 'aria-label': 'Flux du domaine' }, listHost), detailHost);
  replace(flowsHost, h('div', { class: 'mxl-flows-head' }, flowsTitle, summaryEl),
    h('div', { class: 'toolbar mxl-toolbar' }, h('label', { for: domainSel.id, class: 'mxl-toolbar-label' }, 'Domaine'), domainSel,
      h('span', { class: 'toolbar-sep', 'aria-hidden': 'true' }), search, stateSel, kindSel),
    browser, footHost);

  function choose(id, focus) {
    selected = id;
    drawFlows(); drawDetail();
    if (focus) listHost.querySelector(`button[data-flow="${CSS.escape(id)}"]`)?.focus();
  }

  function drawDomainSelect() {
    if (document.activeElement === domainSel) return;
    const opts = st.domains.some((d) => d.domain === viewed) ? st.domains : [...st.domains, { domain: viewed, label: domainName(viewed), flows: 0, active_flows: 0 }];
    replace(domainSel, opts.map((d) => h('option', { value: d.domain, selected: d.domain === viewed },
      `${d.label}${d.domain === st.applied ? ' — par défaut' : ''} (${d.active_flows}/${d.flows} actifs)`)));
  }

  function spark(points, w, hgt, label) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', `0 0 ${w} ${hgt}`); svg.setAttribute('width', String(w)); svg.setAttribute('height', String(hgt));
    svg.setAttribute('class', 'mxl-spark');
    if (label) { svg.setAttribute('role', 'img'); svg.setAttribute('aria-label', label); } else svg.setAttribute('aria-hidden', 'true');
    const line = document.createElementNS('http://www.w3.org/2000/svg', 'polyline');
    line.setAttribute('points', points); line.setAttribute('fill', 'none'); line.setAttribute('stroke', 'currentColor');
    line.setAttribute('stroke-width', '1.6'); line.setAttribute('vector-effect', 'non-scaling-stroke');
    svg.append(line);
    return svg;
  }

  function flowItem(f) {
    const [stTxt] = FLOW_STATE[f.state] || [f.state];
    const rate = bitrateText(f.measured?.bytes_per_second);
    const pts = f.state === 'active' ? sparkline(f.measured?.history, 64, 18) : null;
    const rec = recordings.find((r) => r.video_flow_id === f.id && ['starting', 'recording', 'finalizing'].includes(r.state));
    return h('li', {}, h('button', { type: 'button', class: `mxl-flow state-${f.state}`, 'data-flow': f.id, 'aria-pressed': String(selected === f.id),
      tabindex: selected === f.id || (!selected) ? '0' : '-1', onclick: () => choose(f.id, false) },
      h('span', { class: `mxl-dot dot-${f.state}`, title: stTxt, 'aria-hidden': 'true' }),
      h('span', { class: `mxl-kind kind-${f.kind}`, 'aria-hidden': 'true' }, { video: 'VID', audio: 'AUD', data: 'ANC' }[f.kind] || '—'),
      h('span', { class: 'mxl-flow-main' }, h('span', { class: 'mxl-flow-label' }, f.label, rec ? h('span', { class: 'badge badge-live mxl-rec-badge' }, 'REC') : null),
        h('span', { class: 'mxl-flow-sig' }, signalSummary(f) || KIND[f.kind] || '—')),
      h('span', { class: 'mxl-flow-rate' }, pts ? spark(pts, 64, 18) : null,
        h('span', { class: 'num' }, f.state === 'stopped' ? '—' : rate ?? '?')),
      h('span', { class: 'visually-hidden' }, `, ${KIND[f.kind] || f.kind}, ${stTxt}${rate ? `, ${rate}` : ''}${rec ? ', enregistrement en cours' : ''}`)));
  }

  function drawFlows() {
    drawDomainSelect();
    flowsTitle.textContent = `Flux — ${label(viewed)}`;
    if (!flows) { replace(summaryEl); replace(listHost, loadingState('Lecture des flux…')); replace(footHost); return; }
    if (!flows.readable) { replace(summaryEl); replace(listHost, stateBox({ kind: 'error', title: 'Domaine illisible', message: flows.error })); replace(footHost); return; }
    const c = flowCounts(flows.flows);
    const total = bitrateText(c.bytes);
    replace(summaryEl, h('span', {}, h('strong', { class: 'num' }, String(c.total)), ` flux`),
      h('span', { class: 'sum-active' }, h('strong', { class: 'num' }, String(c.active)), ` actif${c.active > 1 ? 's' : ''}`),
      c.interrupted ? h('span', { class: 'sum-interrupted' }, h('strong', { class: 'num' }, String(c.interrupted)), ` interrompu${c.interrupted > 1 ? 's' : ''}`) : null,
      h('span', { class: 'sum-stopped' }, h('strong', { class: 'num' }, String(c.stopped)), ` arrêté${c.stopped > 1 ? 's' : ''}`),
      total ? h('span', {}, 'débit total ', h('strong', { class: 'num' }, total)) : null);
    const shown = filterFlows(flows.flows, filter);
    if (!flows.flows.length) {
      replace(listHost, stateBox({ kind: 'empty', title: 'Aucun flux', message: 'Aucune application n’écrit dans ce domaine pour l’instant (pour un essai : scripts/mxl-test-source.sh start).' }));
    } else if (!shown.length) {
      replace(listHost, stateBox({ kind: 'empty', title: 'Aucun flux ne correspond', message: 'Modifiez la recherche ou les filtres.',
        actions: [h('button', { type: 'button', class: 'btn btn-small', onclick: () => { filter.q = ''; filter.state = ''; filter.kind = ''; search.value = ''; stateSel.value = ''; kindSel.value = ''; drawFlows(); } }, 'Effacer les filtres')] }));
    } else {
      if (!shown.some((f) => f.id === selected)) {                  // flux choisi absent : le premier, pour toujours montrer une fiche
        const had = selected;
        selected = (shown.find((f) => f.kind === 'video' && f.state === 'active') || shown[0]).id;
        if (had !== selected && !detailHost.contains(document.activeElement)) queueMicrotask(drawDetail);
      }
      const focusedId = listHost.contains(document.activeElement) ? document.activeElement.dataset.flow : null;
      replace(listHost, groupFlows(shown).map((g) => h('section', { class: 'mxl-group', 'aria-label': g.name || 'Sans fonction média' },
        h('h3', { class: 'mxl-group-title' }, h('span', {}, g.name || 'Sans fonction média'), h('span', { class: 'num' }, String(g.flows.length))),
        h('ul', { class: 'mxl-flow-ul', role: 'list' }, g.flows.map(flowItem)))));
      if (focusedId) listHost.querySelector(`button[data-flow="${CSS.escape(focusedId)}"]`)?.focus();
    }
    replace(footHost, h('p', { class: 'help' }, flows.live_at ? `Mesures du service d’ingest (outil mxl-info du SDK), actualisées toutes les 5 s — dernier relevé : ${formatDate(flows.live_at)}. Débit = rythme mesuré des grains × taille d’un grain non compressé. Flèches ↑ ↓ : flux précédent ou suivant.`
      : 'Mesures en direct indisponibles (SDK MXL absent du service d’ingest, ou service injoignable) : débit, latence et tampon inconnus.'));
  }

  const unknown = (t = 'inconnu') => h('span', { class: 'help' }, t);
  const row = (dt, dd, attrs = {}) => (dd === null || dd === undefined || dd === '' ? null : [h('dt', {}, dt), h('dd', attrs, dd)]);
  function tile(name, value, sub, cls = '', id = null) {
    return h('div', { class: `mxl-tile ${cls}`, id }, h('span', { class: 'mxl-tile-label' }, name),
      h('span', { class: 'mxl-tile-value num' }, value ?? unknown()), sub ? h('span', { class: 'mxl-tile-sub' }, sub) : null);
  }

  async function copyId(id, btn) {
    try { await copyText(id); btn.textContent = 'Copié'; announce('Identifiant du flux copié.'); }
    catch { btn.textContent = 'Copie impossible'; }
    setTimeout(() => { btn.textContent = 'Copier l’identifiant'; }, 1500);
  }

  // Fiche du flux choisi : indicateurs en direct, signal, identité, informations du SDK, aperçu, enregistrement -----
  function drawDetail() {
    const f = flows?.flows?.find((x) => x.id === selected);
    if (!f) {
      replace(detailHost, h('h2', { id: 'h-mxl-flow', class: 'visually-hidden' }, 'Flux choisi'),
        h('div', { class: 'mxl-detail-empty' }, flows?.flows?.length ? 'Choisissez un flux dans la liste pour voir ses informations.' : 'Aucun flux à afficher.'));
      return;
    }
    const [stTxt, stCls, stHelp] = FLOW_STATE[f.state] || [f.state, 'badge-plain', ''];
    const m = f.measured;
    const live = f.live || {};
    const points = sparkline(m?.history, 320, 56);
    const rate = bitrateText(m?.bytes_per_second);
    const unit = f.kind === 'audio' ? 'éch./s' : 'i/s';
    const cad = cadenceCheck(f);
    const age = writeAge(m?.last_write, flows.live_at);
    const rec = recordings.find((r) => r.video_flow_id === f.id && ['starting', 'recording', 'finalizing'].includes(r.state))
      || recordings.find((r) => r.video_flow_id === f.id);
    const diag = [];
    if (f.state === 'stopped') diag.push('Aucun écrivain : démarrez l’application MXL qui produit ce flux.');
    if (f.state === 'interrupted') diag.push(`Écrivain présent mais aucune écriture depuis ${ageText(age) || 'plus de 3 s'} : l’application MXL est bloquée ou sa source est coupée.`);
    if (cad && !cad.ok && f.state === 'active') diag.push(`Cadence mesurée (${nf(cad.measured)} ${unit}) différente de la nominale (${nf(cad.nominal)} ${unit}) : écart de ${nf(cad.deviation * 100, 1)} %. Écrivain en retard, ou horloge de la source décalée.`);
    if (!m && f.state !== 'stopped') diag.push('Mesures en direct indisponibles (SDK MXL absent du service d’ingest, ou service injoignable).');
    if (m && m.bytes_per_second === null && f.state === 'active') diag.push('Format non reconnu par Theia : rythme mesuré, débit en octets inconnu.');
    if (f.error) diag.push(`Définition du flux : ${f.error}`);

    // Indicateurs en direct
    const rateTile = tile('Débit', rate ? rate : f.state === 'stopped' ? '—' : null,
      points ? spark(points, 320, 56, `Évolution du débit sur 2 minutes, maximum ${bitrateText(Math.max(...m.history.map((p) => p[1])))}`) : null, '', 'mxl-rate');
    const cadTile = tile('Cadence mesurée', m?.grain_rate !== null && m?.grain_rate !== undefined ? `${nf(m.grain_rate)} ${unit}` : f.state === 'stopped' ? '—' : null,
      cad ? h('span', { class: cad.ok ? 'tone-ok' : 'tone-warn' }, cad.ok ? `✓ conforme (${nf(cad.nominal)} nominal)` : `! écart ${nf(cad.deviation * 100, 1)} % (${nf(cad.nominal)} nominal)`)
        : f.rate ? `nominale ${rateText(f)}` : null, cad && !cad.ok && f.state === 'active' ? 'is-warn' : '');
    const lat = parseLatency(live['Latency (grains, ms)']);
    const latTile = tile('Latence', lat?.min !== null && lat?.min !== undefined ? `${nf(lat.max ?? lat.min, 1)} ms` : (f.state === 'stopped' ? '—' : null),
      lat ? `${latencyText(live['Latency (grains, ms)'], f.kind)} · écriture → lecture possible` : null);
    const writeTile = tile('Dernière écriture', age !== null ? `il y a ${ageText(age)}` : f.state === 'stopped' ? '—' : null,
      m?.last_write ? `au relevé · ${formatDate(m.last_write)}` : f.kind === 'audio' && m ? 'non fournie par le SDK pour l’audio' : null,
      f.state === 'interrupted' ? 'is-warn' : '');
    const buf = bufferText(f);
    const bufMs = buf?.match(/\(([^)]+)\)$/)?.[1];
    const bufTile = tile('Tampon', bufMs || buf || (f.state === 'stopped' ? '—' : null),
      [bufMs ? buf.replace(/\s*\([^)]+\)$/, '') : null, live['Head index'] ? `index de tête ${Number(live['Head index']).toLocaleString(LOCALE)}` : null].filter(Boolean).join(' · ') || null);

    // Signal (définition NMOS) et identité
    const signal = f.kind === 'video' ? [
      row('Résolution', f.width && f.height ? `${f.width} × ${f.height}` : null),
      row('Cadence nominale', f.rate ? `${rateText(f)}${rateValue(f.rate) && String(f.rate).includes('/') ? ` (${nf(rateValue(f.rate), 3)})` : ''}` : null),
      row('Balayage', f.interlace ? ({ progressive: 'progressif', interlaced_tff: 'entrelacé (trame haute d’abord)', interlaced_bff: 'entrelacé (trame basse d’abord)', interlaced_psf: 'PsF (segmenté)' }[f.interlace] || f.interlace) : null),
      row('Format', formatText(f.media_type)),
      row('Échantillonnage', [f.sampling, f.bit_depth ? `${f.bit_depth} bits` : null].filter(Boolean).join(' · ') || null),
      row('Colorimétrie', f.colorspace), row('Transfert', f.transfer),
      row('Plage', f.component_range ? ({ NARROW: 'réduite (narrow, 64–940)', FULL: 'complète (full)' }[f.component_range] || f.component_range) : null),
    ] : f.kind === 'audio' ? [
      row('Voies', f.channels ? String(f.channels) : null), row('Échantillonnage', rateValue(f.rate) >= 1000 ? `${nf(rateValue(f.rate) / 1000, 3)} kHz` : rateValue(f.rate) ? `${nf(rateValue(f.rate))} Hz` : f.rate),
      row('Format', formatText(f.media_type)), row('Profondeur', f.bit_depth ? `${f.bit_depth} bits` : null),
    ] : [row('Format', formatText(f.media_type))];
    const copyBtn = h('button', { type: 'button', class: 'btn btn-small btn-quiet', id: 'mxl-copy-id', onclick: (e) => copyId(f.id, e.currentTarget) }, 'Copier l’identifiant');
    const raw = infoRows(live);
    const rawBox = h('details', { class: 'mxl-raw', open: rawOpen }, h('summary', {}, `Toutes les informations du SDK (mxl-info, ${raw.length} champ${raw.length > 1 ? 's' : ''})`),
      raw.length ? h('div', { class: 'table-wrap' }, h('table', { class: 'table compact' },
        h('thead', {}, h('tr', {}, ['Information', 'Valeur', 'Champ mxl-info'].map((c) => h('th', { scope: 'col' }, c)))),
        h('tbody', {}, raw.map(([k, v, key]) => h('tr', {}, h('td', {}, k), h('td', { class: 'mono' }, v), h('td', { class: 'mono help' }, key))))))
        : h('p', { class: 'help' }, f.state === 'stopped' ? 'Flux arrêté : le SDK ne publie pas de mesures.' : 'Aucune information publiée par le service d’ingest pour ce flux.'));
    rawBox.addEventListener('toggle', () => { rawOpen = rawBox.open; });

    const recLive = rec?.state === 'recording' && rec.recording_id && ['live', 'complete'].includes(rec.live_status) ? rec : null;
    const preview = f.kind !== 'video' ? null
      : h('div', { class: 'mxl-preview' },
        watching?.flow === f.id ? h('p', { class: 'help', role: 'status' }, 'Lecture en cours ci-dessous.')
          : h('div', { class: 'mxl-preview-empty', role: 'status' }, f.state === 'stopped' ? 'Flux arrêté : aucun écrivain, rien à regarder.'
            : h('button', { type: 'button', class: 'btn btn-watch requires-online', id: 'mxl-watch', onclick: () => (recLive ? openLive(recLive) : watchFlow(f)) },
              icon('play', { size: 13 }), 'Regarder en direct')),
        h('p', { class: 'help' }, recLive ? 'Pendant l’enregistrement : vidéo du proxy en direct de l’enregistrement (H.264, avec le son).'
          : 'Vraie vidéo du flux, sans enregistrement : aperçu léger encodé à la demande (H.264 288 lignes, 12,5 i/s, sans son), premières images en quelques secondes ; arrêté à la fermeture du lecteur (10 min au plus).'));

    replace(detailHost,
      h('header', { class: 'mxl-detail-head' },
        h('div', {}, h('h2', { id: 'h-mxl-flow' }, h('span', { class: `mxl-kind kind-${f.kind}`, 'aria-hidden': 'true' }, { video: 'VID', audio: 'AUD', data: 'ANC' }[f.kind] || '—'), ' ',
          f.label, ' ', h('span', { class: `badge ${stCls}`, id: 'mxl-flow-state', title: stHelp }, stTxt)),
          h('p', { class: 'help' }, [signalSummary(f), f.group ? `${f.group}${f.group_role ? ` › ${f.group_role}` : ''}` : null].filter(Boolean).join(' — '))),
        h('div', { class: 'actions' }, copyBtn)),
      diag.length ? h('ul', { class: 'notice notice-warn mxl-diag', role: 'status' }, diag.map((d) => h('li', {}, d))) : null,
      h('div', { class: 'mxl-tiles', 'aria-label': 'Mesures en direct' }, rateTile, cadTile, latTile, writeTile, bufTile),
      h('div', { class: 'mxl-info-grid' },
        h('section', { 'aria-labelledby': 'h-mxl-signal' }, h('h3', { id: 'h-mxl-signal' }, 'Signal'),
          h('dl', { class: 'meta compact' }, signal)),
        h('section', { 'aria-labelledby': 'h-mxl-ident' }, h('h3', { id: 'h-mxl-ident' }, 'Identité'),
          h('dl', { class: 'meta compact' },
            row('Identifiant', f.id, { class: 'mono' }), row('Description', f.description),
            row('Fonction média', f.group), row('Rôle', f.group_role, { class: 'mono' }),
            row('Domaine', label(viewed)), row('Type MIME', f.media_type, { class: 'mono' }),
            row('Écrivain', f.state === 'stopped' ? 'aucun' : 'présent (verrou tenu sur le flux)')))),
      rawBox,
      f.kind === 'video' ? h('div', { class: 'mxl-act-grid' }, preview, recordingForm(f, rec)) : null);
  }

  function recordingForm(f, rec) {
    const box = h('div', { class: 'card inset', 'aria-labelledby': 'h-mxl-rec' });
    const formMsg = h('div', { 'aria-live': 'polite' });
    const title = h('h3', { id: 'h-mxl-rec' }, 'Enregistrement');
    if (rec && ['starting', 'recording', 'finalizing'].includes(rec.state)) {
      const [t, cls] = REC_STATE[rec.state];
      const stop = h('button', { type: 'button', class: 'btn btn-danger requires-online', id: 'mxl-rec-stop', disabled: rec.state === 'finalizing' }, 'Arrêter l’enregistrement');
      stop.addEventListener('click', async () => {
        const ok = await confirmDialog({ title: 'Arrêter l’enregistrement ?', confirmLabel: 'Arrêter', danger: false,
          message: 'Le fichier est terminé, vérifié puis déposé dans la médiathèque (quelques secondes).',
          consequences: ['Le flux MXL continue d’être écrit par son application : seul l’enregistrement s’arrête.'] });
        if (!ok) return;
        busy(stop, true, 'Arrêt…');
        try { await api.mxlStopRecording(rec.source_id); formMessage(formMsg, 'ok', 'Arrêt demandé : finalisation du média…'); announce('Arrêt de l’enregistrement demandé.'); await tick(true); } catch (err) { formMessage(formMsg, 'error', `Arrêt impossible : ${err.message}`); busy(stop, false); }
      });
      replace(box, title, h('p', {}, h('span', { class: `badge ${cls}`, id: 'mxl-rec-state' }, t), ' ',
        rec.state === 'starting' ? (rec.message || 'en attente des premières images du flux…')
          : `${formatDuration(rec.duration_seconds || 0)} · ${formatBytes(rec.bytes_received)}`),
      h('p', { class: 'help', id: 'mxl-rec-dest' }, `Destination : ${destText(rec)}`),
      rec.state === 'finalizing' && rec.message ? h('p', { class: 'form-msg form-msg-error', role: 'alert' }, `Écriture reportée : ${rec.message}. Nouvel essai automatique ; le média n’est créé qu’une fois le fichier complet.`) : null,
      h('div', { class: 'actions' }, stop), formMsg);
      return box;
    }
    const audios = (flows?.flows || []).filter((x) => x.kind === 'audio');
    const audioSel = h('select', { id: 'mxl-rec-audio' }, h('option', { value: '' }, 'Sans audio'),
      audios.map((a, i) => h('option', { value: a.id, selected: i === audios.findIndex((x) => x.state === 'active') || (i === 0 && !audios.some((x) => x.state === 'active')) }, `${a.label}${a.state === 'active' ? '' : ' (arrêté)'}`)));
    const all = appState?.folders || [];
    const folders = uploadableFolders(all);
    const folderSel = h('select', { id: 'mxl-rec-folder' }, folders.map((x) => h('option', { value: x.id },
      folderPath(all, x.id).map((p) => p.name).join(' › ') || x.name)));
    const minutes = h('input', { id: 'mxl-rec-minutes', type: 'number', min: '1', max: '720', value: '60', inputmode: 'numeric' });
    // Destination du fichier : stockage objet (défaut) ou stockage réseau SMB/NFS, comme un ingest SRT.
    const writable = ingestTargets(storages);
    const storageSel = h('select', { id: 'mxl-rec-storage' }, h('option', { value: '' }, 'Stockage objet de Theia'),
      writable.map((x) => h('option', { value: x.id, selected: rec?.storage_id === x.id }, `${x.name} (${x.protocol.toUpperCase()})`)));
    const subdir = h('input', { id: 'mxl-rec-subdir', type: 'text', maxlength: '200', placeholder: 'Direct/MXL', value: rec?.storage_id ? rec.storage_subdir || '' : '' });
    const subdirField = h('div', { class: 'field' }, h('label', { for: subdir.id }, 'Sous-dossier (facultatif)'), subdir);
    const syncStorage = () => { subdirField.hidden = !storageSel.value; };
    storageSel.addEventListener('change', syncStorage);
    syncStorage();
    const start = h('button', { type: 'submit', class: 'btn btn-primary requires-online', id: 'mxl-rec-start', disabled: f.state === 'stopped' },
      'Démarrer l’enregistrement');
    const form = h('form', { novalidate: true },
      h('div', { class: 'grid-2' },
        h('div', { class: 'field' }, h('label', { for: audioSel.id }, 'Flux audio'), audioSel),
        h('div', { class: 'field' }, h('label', { for: folderSel.id }, 'Dossier de destination'), folderSel),
        h('div', { class: 'field' }, h('label', { for: minutes.id }, 'Durée maximale (minutes)'), minutes),
        h('div', { class: 'field' }, h('label', { for: storageSel.id }, 'Écrire le fichier sur'), storageSel,
          h('p', { class: 'help' }, writable.length ? 'Sur un stockage réseau, le fichier y est écrit puis indexé sur place (média créé seulement une fois le fichier complet). Seuls les stockages en lecture et écriture confirmées sont proposés.'
            : 'Aucun stockage réseau en lecture et écriture : le fichier va dans le stockage objet de Theia (menu Stockage pour en connecter un).')),
        subdirField),
      h('p', { class: 'help', id: 'mxl-rec-domain' }, f.state === 'stopped' ? 'Flux arrêté : aucun écrivain.'
        : `Enregistré depuis le domaine « ${label(viewed)} » (vidéo et audio de ce domaine). Encodé en H.264 / AAC à la réception, puis déposé dans la médiathèque à l’arrêt (vignette et proxy comme pour un dépôt). Aperçu vidéo pendant l’enregistrement.`),
      h('div', { class: 'actions' }, start), formMsg);
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (start.disabled) return;
      const n = Number(minutes.value);
      if (!Number.isInteger(n) || n < 1 || n > 720) { markInvalid(minutes, 'Entre 1 et 720 minutes.'); minutes.focus(); return; }
      if (!folderSel.value) { markInvalid(folderSel, 'Choisissez un dossier.'); return; }
      busy(start, true, 'Démarrage…');                         // empêche les doubles clics ; l'API refuse aussi (409)
      try {
        await api.mxlStartRecording({ domain: viewed === '' ? '/' : viewed, video_flow_id: f.id, audio_flow_id: audioSel.value || null, folder_id: folderSel.value, max_duration_seconds: n * 60,
          storage_id: storageSel.value || null, storage_subdir: storageSel.value ? subdir.value.trim() || null : null });
        formMessage(formMsg, 'ok', 'Enregistrement demandé : il démarre dans quelques secondes.');
        announce('Enregistrement MXL demandé.');
        await tick(true);
      } catch (err) {
        if (err.fields?.storage_id) markInvalid(storageSel, err.fields.storage_id);
        if (err.fields?.storage_subdir) markInvalid(subdir, err.fields.storage_subdir);
        formMessage(formMsg, 'error', `Enregistrement non démarré : ${err.message}`);
        busy(start, false);
      }
    });
    replace(box, title, rec?.state === 'done' && rec.asset_id ? h('p', { class: 'form-msg form-msg-ok' }, 'Dernier enregistrement terminé : ', h('a', { href: `#/assets/${rec.asset_id}` }, 'ouvrir le média'), '.')
      : rec?.state === 'error' ? h('p', { class: 'form-msg form-msg-error' }, `Dernier enregistrement en erreur : ${rec.message || 'voir la page Jobs'}`) : null, form);
    return box;
  }

  function closeWatch() {
    if (watching?.session) api.mxlStopLive(watching.session).catch(() => {});   // libère l'encodage tout de suite
    clearTimeout(watching?.poll);
    watching?.panel.destroy();
    watching = null;
    replace(liveHost);
    drawDetail();
    document.querySelector('#mxl-watch')?.focus();
  }

  function showPanel(title, panel) {
    replace(liveHost, h('section', { class: 'card', 'aria-labelledby': 'h-mxl-live' },
      h('h2', { id: 'h-mxl-live' }, `En direct — ${title}`), panel.node,
      h('div', { 'aria-live': 'polite', id: 'mxl-live-msg' })));
    liveHost.scrollIntoView({ block: 'nearest' });
  }

  function openLive(rec) {                              // enregistrement en cours : son proxy en direct
    if (watching) closeWatch();
    const panel = livePanel({ api, recordingId: rec.recording_id, title: rec.name, atLiveEdge: rec.live_status === 'live', onClose: closeWatch });
    watching = { flow: rec.video_flow_id, panel };
    showPanel(rec.name, panel);
    drawDetail();
  }

  async function watchFlow(f) {                         // lecture à la demande, produite par le service d'ingest
    if (watching) closeWatch();
    let started;
    try { started = await api.mxlStartLive(f.id, viewed); } catch (err) { formMessage(msg, 'error', `Lecture en direct impossible : ${err.message}`); return; }
    const sid = started.session_id;
    const panel = livePanel({ api, title: f.label, onClose: closeWatch, type: MXL_LIVE_TYPE, label: 'Vidéo en direct', statusText: liveText,
      playlistPath: (token) => `/mxl/live/${encodeURIComponent(sid)}/index.m3u8?access=${encodeURIComponent(token)}` });
    watching = { flow: f.id, panel, session: sid };
    showPanel(f.label, panel);
    drawDetail();
    const poll = async () => {                          // erreurs du service (SDK absent, écrivain arrêté…)
      if (!watching || watching.session !== sid) return;
      try {
        const st = await api.mxlLiveStatus(sid, signal);
        const box = liveHost.querySelector('#mxl-live-msg');
        if (st.state === 'error' && box) replace(box, h('p', { class: 'form-msg form-msg-error', role: 'alert' }, `Lecture en direct impossible : ${st.error}`));
        else if (st.state === 'ended' && box) replace(box, h('p', { class: 'notice' }, st.error || 'Lecture arrêtée.', ' ',
          h('button', { type: 'button', class: 'btn btn-small', onclick: () => watchFlow(f) }, 'Relancer')));
        if (st.state === 'error' || st.state === 'ended') return;
      } catch (err) {                                    // lecture oubliée par le service : fin du suivi ; sinon, relu au prochain tour
        if (isGone(err)) {
          const box = watching?.session === sid && liveHost.querySelector('#mxl-live-msg');
          if (box) replace(box, h('p', { class: 'notice' }, 'Lecture arrêtée.', ' ',
            h('button', { type: 'button', class: 'btn btn-small', onclick: () => watchFlow(f) }, 'Relancer')));
          return;
        }
      }
      if (watching?.session !== sid) return;             // lecteur fermé pendant la requête
      watching.poll = setTimeout(poll, 3000);
    };
    poll();
  }

  // Enregistrements MXL ----------------------------------------------------------------------------------------
  function closePlayer() { player?.panel.destroy(); player = null; replace(playerHost); }
  function openPlayer(r) {
    closePlayer();
    player = { id: r.asset_id, panel: assetPlayer({ api, signal, host: playerHost, assetId: r.asset_id, title: r.name,
      onClose: () => { closePlayer(); recHost.querySelector(`[data-key="play-${r.asset_id}"]`)?.focus(); } }) };
  }
  function drawRecordings() {
    const focused = recHost.contains(document.activeElement) ? document.activeElement.dataset.key : null;   // actualisation : focus gardé
    replace(recHost, h('h2', { id: 'h-mxl-recs' }, 'Enregistrements MXL'),
      recordings.length ? h('div', { class: 'table-wrap' }, h('table', { class: 'table' },
        h('thead', {}, h('tr', {}, ['Flux', 'Domaine', 'État', 'Destination', 'Début', 'Durée', 'Taille', 'Média', ''].map((c) => h('th', { scope: 'col' }, c)))),
        h('tbody', {}, recordings.map((r) => {
          const [t, cls] = REC_STATE[r.state] || [r.state, 'badge-plain'];
          return h('tr', {}, h('td', {}, r.name), h('td', {}, recDomainText(r, label)), h('td', {}, h('span', { class: `badge ${cls}` }, t), r.message && ['error', 'finalizing'].includes(r.state) ? h('div', { class: r.state === 'error' ? 'help field-error' : 'help' }, r.message) : null),
            h('td', {}, destText(r)),
            h('td', {}, r.started_at ? formatDate(r.started_at) : '—'), h('td', {}, r.duration_seconds ? formatDuration(r.duration_seconds) : '—'),
            h('td', {}, r.bytes_received ? formatBytes(r.bytes_received) : '—'),
            h('td', {}, r.asset_id ? h('div', { class: 'media-actions' },
              playIcon({ 'data-key': `play-${r.asset_id}`, 'aria-pressed': player?.id === r.asset_id ? 'true' : 'false', onclick: () => openPlayer(r) }),
              openIcon(r.asset_id, { 'data-key': `open-${r.asset_id}` })) : '—'),
            h('td', {}, ['starting', 'recording'].includes(r.state) ? h('button', { type: 'button', class: 'btn btn-small requires-online',
              onclick: async (e) => { busy(e.currentTarget, true, 'Arrêt…'); try { await api.mxlStopRecording(r.source_id); await tick(true); } catch (err) { formMessage(msg, 'error', `Arrêt impossible : ${err.message}`); } } }, 'Arrêter') : null));
        }))))
        : h('p', { class: 'help' }, 'Aucun enregistrement MXL pour l’instant : choisissez un flux vidéo, puis « Démarrer l’enregistrement ».'));
    if (focused) recHost.querySelector(`[data-key="${focused}"]`)?.focus({ preventScroll: true });
  }

  // Actualisation -----------------------------------------------------------------------------------------
  async function tick(fast) {
    clearTimeout(timer);
    try {
      [st, flows, recordings] = await Promise.all([api.mxlStatus(signal), api.mxlDomainFlows(viewed, signal), api.mxlRecordings(signal)]);
    } catch (err) { if (!signal.aborted) formMessage(msg, 'error', `Actualisation impossible : ${err.message}`); }
    if (signal.aborted) return;
    drawActive(); drawDomains(); drawFlows(); drawSteps(); drawRecordings();
    if (!detailHost.contains(document.activeElement) || !detailHost.querySelector('form')) drawDetail();   // ne pas effacer une saisie
    if (changing) {
      const done = st.status === 'applied' || st.status === 'failed' || st.requested !== changing.target;
      const late = Date.now() - changing.started > 45000;
      if (done || late) {
        const text = st.status === 'applied' && st.requested === changing.target ? `Domaine par défaut « ${label(changing.target)} » appliqué par le service d’ingest.`
          : st.status === 'failed' ? `Domaine non appliqué : ${st.apply_error || 'refusé par le service d’ingest'}.`
            : 'Changement enregistré mais pas encore confirmé par le service d’ingest (injoignable ou arrêté) : il sera appliqué à son redémarrage.';
        formMessage(msg, st.status === 'applied' ? 'ok' : 'error', text);
        announce(text);
        changing = null;
        drawActive();
      }
    }
    timer = setTimeout(() => tick(false), changing || fast ? 1500 : 5000);
  }

  replace(main, header(), intro, activeHost, flowsHost, liveHost, recHost, domainsHost, playerHost);
  drawActive(); drawDomains(); drawFlows(); drawDetail(); drawRecordings();
  tick(false);
  return () => { clearTimeout(timer); closePlayer(); if (watching) { if (watching.session) api.mxlStopLive(watching.session).catch(() => {}); clearTimeout(watching.poll); watching.panel.destroy(); } };
}
