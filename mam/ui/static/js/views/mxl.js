// MXL (bêta, administrateurs) : domaines MXL du serveur, domaine actif et changement de domaine, flux et mesures
// en direct. Inspirée de MXL Info GUI (cbcrc/mxl-hands-on), adaptée à Theia. Le domaine n'est présenté comme actif
// que lorsque le service d'ingest l'utilise réellement (statut « applied » renvoyé par l'API) ; droits, validation
// et journalisation sont faits par l'API.
import { announce, busy, confirmDialog, errorState, formMessage, h, loadingState, markInvalid, pageHeader, replace,
  stateBox } from '../dom.js';
import { formatBytes, formatDate, formatDuration } from '../format.js';
import { livePanel } from '../livepanel.js';
import { ingestTargets } from './ingest.js';
import { folderPath, uploadableFolders } from '../perm.js';

// --- Logique sans DOM (testée dans tests/ui) ---------------------------------------------------------------

export const STATUS = {
  applied: ['Appliqué', 'badge-ok', 'Le service d’ingest utilise ce domaine.'],
  pending: ['En attente', 'badge-warn', 'Changement enregistré ; le service d’ingest ne l’a pas encore appliqué.'],
  failed: ['Échec', 'badge-error', 'Le service d’ingest n’a pas pu appliquer ce domaine.'],
  unknown: ['Non confirmé', 'badge-warn', 'Service d’ingest injoignable : impossible de confirmer le domaine utilisé.'],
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
  const fmt = (v, u) => `${v.toLocaleString('fr-FR', { maximumFractionDigits: 1 })} ${u}`;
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
    case 'live': return `En direct${st.latency != null ? ` · retard d’environ ${Math.max(1, Math.round(st.latency))} s` : ''} · H.264 360 lignes, sans son`;
    case 'waiting': return 'Démarrage : premiers segments dans quelques secondes…';
    case 'ended': return 'Lecture arrêtée.';
    case 'unsupported': return st.message || 'Ce navigateur ne sait pas lire cette vidéo en direct.';
    default: return `Lecture interrompue : ${st.message || 'erreur inconnue'}.`;
  }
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
    h('strong', {}, 'sur ce serveur uniquement'), '. Theia lit les flux du domaine actif, en montre l’aperçu et le débit, et les enregistre comme médias depuis cette page. ',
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
  let storages = [];                                   // destinations possibles (mêmes règles que l'ingest SRT)
  api.storages(signal).then((d) => { storages = d.items || []; if (!detailHost.contains(document.activeElement)) drawDetail(); }).catch(() => {});
  let watching = null;                                 // lecteur ouvert : { flow, panel, session? }
  const detailHost = h('section', { class: 'card', 'aria-labelledby': 'h-mxl-flow', id: 'mxl-detail' });
  const recHost = h('section', { class: 'card', 'aria-labelledby': 'h-mxl-recs' });
  const liveHost = h('div', { 'aria-live': 'polite' });                // lecteur vidéo : hors de la fiche actualisée
  const msg = h('div', { 'aria-live': 'polite' });
  const activeHost = h('section', { class: 'card', 'aria-labelledby': 'h-mxl-active' });
  const domainsHost = h('section', { class: 'card', 'aria-labelledby': 'h-mxl-domains' });
  const flowsHost = h('section', { class: 'card', 'aria-labelledby': 'h-mxl-flows' });
  const label = (rel) => st.domains.find((d) => d.domain === rel)?.label || domainName(rel);

  // Domaine actif et services --------------------------------------------------------------------------------
  function drawActive() {
    const [txt, cls, help] = STATUS[st.status] || [st.status, 'badge-plain', ''];
    const shown = st.status === 'applied' ? st.applied : st.applied;
    replace(activeHost,
      h('h2', { id: 'h-mxl-active' }, 'Domaine utilisé par Theia'),
      st.root_state !== 'ok' ? stateBox({ kind: 'error', title: 'Racine des domaines MXL indisponible', message: st.root_message }) : null,
      h('dl', { class: 'meta-list' },
        h('dt', {}, 'Utilisé par le service d’ingest'), h('dd', { id: 'mxl-applied' }, shown !== null && shown !== undefined
          ? [h('strong', {}, label(shown)), ' ', h('span', { class: 'mono help' }, `/${shown}`)] : h('span', { class: 'help' }, 'inconnu')),
        h('dt', {}, 'Domaine demandé'), h('dd', {}, h('strong', {}, label(st.requested)), ' ', h('span', { class: `badge ${cls}`, id: 'mxl-status' }, txt),
          h('div', { class: 'help' }, help, st.apply_error ? ` ${st.apply_error}` : '')),
        st.requested_at ? [h('dt', {}, 'Changé le'), h('dd', {}, formatDate(st.requested_at))] : null),
      h('h3', {}, 'Services concernés'),
      h('div', { class: 'table-wrap' }, h('table', { class: 'table compact' },
        h('thead', {}, h('tr', {}, ['Service', 'Rôle', 'État'].map((c) => h('th', { scope: 'col' }, c)))),
        h('tbody', {}, st.services.map((s) => h('tr', {}, h('td', { class: 'mono' }, s.name), h('td', {}, s.role),
          h('td', {}, h('span', { class: `badge badge-${{ ok: 'ok', warning: 'warn', error: 'error', unknown: 'warn' }[s.state]}` },
            { ok: 'OK', warning: 'Attention', error: 'Erreur', unknown: 'Inconnu' }[s.state]), ' ', s.message)))))),
      h('p', { class: 'help' }, 'Applications MXL (écrivains des flux) : hors de Theia ; leur activité se voit dans la liste des flux (« actif »).'),
      h('div', { class: 'actions' },
        h('button', { type: 'button', class: 'btn btn-primary requires-online', id: 'mxl-change', onclick: () => openChange() }, 'Changer de domaine…'),
        st.previous !== null && st.previous !== undefined && st.previous !== st.requested
          ? h('button', { type: 'button', class: 'btn requires-online', id: 'mxl-revert', onclick: () => revert() }, `Revenir à « ${label(st.previous)} »`) : null),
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
    const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Changer de domaine');
    const cancel = h('button', { type: 'button', class: 'btn btn-quiet', onclick: () => { form.remove(); document.querySelector('#mxl-change')?.focus(); } }, 'Annuler');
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
      h('h3', { id: 'h-mxl-change' }, 'Changer de domaine'),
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
      const sure = await confirmDialog({ title: `Utiliser le domaine « ${label(ok.t)} » ?`, confirmLabel: 'Changer de domaine', danger: false,
        message: 'Le service d’ingest appliquera ce domaine dans les secondes qui suivent, sans redémarrage.',
        consequences: ['Les enregistrements MXL en cours continuent sur l’ancien domaine ; les suivants utiliseront le nouveau.',
          'Les sources MXL dont les flux n’existent pas dans ce domaine passeront en erreur « flux introuvable ».',
          'Les applications MXL (écrivains) ne sont pas modifiées.', 'Retour possible au domaine précédent depuis cette page.'] });
      if (!sure) return;
      busy(submit, true, 'Enregistrement…');
      try {
        st = await api.mxlSetDomain(ok.t);
        form.remove();
        follow(ok.t);
      } catch (err) { formMessage(formMsg, 'error', `Domaine non changé : ${err.message}`); if (err.fields?.domain) markInvalid(custom, err.fields.domain); }
      busy(submit, false);
    });
    activeHost.append(form);
    (radios.length ? form.querySelector('input[name=mxl-target]') : custom).focus();
  }

  function drawSteps() {
    if (!changing) return;
    const steps = changeSteps(st, changing.target);
    const icons = { ok: '✓', error: '✗', warn: '!', wait: '…' };
    replace(changing.host, h('h3', {}, `Changement vers « ${label(changing.target)} »`),
      h('ol', { class: 'check-list', id: 'mxl-steps' }, steps.map((s) => h('li', { class: s.state === 'ok' ? 'ok' : s.state === 'error' ? 'ko' : '' },
        h('span', { 'aria-hidden': 'true' }, `${icons[s.state]} `), s.label))));
  }

  function follow(t) {
    changing = { target: t, started: Date.now(), host: h('div', { class: 'card inset', 'aria-live': 'polite' }) };
    viewed = t;
    tick(true);
  }

  async function revert() {
    const sure = await confirmDialog({ title: `Revenir au domaine « ${label(st.previous)} » ?`, confirmLabel: 'Revenir', danger: false,
      message: 'Le service d’ingest appliquera le domaine précédent dans les secondes qui suivent.',
      consequences: ['Les enregistrements MXL en cours continuent ; les suivants utiliseront ce domaine.'] });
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
          h('td', {}, h('strong', {}, d.label), d.domain === st.applied ? [' ', h('span', { class: 'badge badge-ok' }, 'Utilisé par Theia')] : null,
            d.description ? h('div', { class: 'help' }, d.description) : null),
          h('td', { class: 'mono' }, `/${d.domain}`),
          h('td', {}, `${d.flows} (${d.active_flows} actif${d.active_flows > 1 ? 's' : ''})`),
          h('td', { class: 'mono help' }, d.id || '—'),
          h('td', {}, h('button', { type: 'button', class: 'btn btn-small', 'aria-pressed': String(d.domain === viewed),
            onclick: () => { viewed = d.domain; flows = null; drawDomains(); tick(false); } }, 'Voir les flux'),
          d.domain !== st.requested ? h('button', { type: 'button', class: 'btn btn-quiet btn-small requires-online', onclick: () => openChange(d.domain) }, 'Utiliser…') : null))))))
        : stateBox({ kind: 'empty', title: 'Aucun domaine', message: 'Aucun flux ni domain_def.json sous la racine : aucune application MXL n’écrit encore sur ce serveur.' }));
  }

  // Flux ----------------------------------------------------------------------------------------------------
  function drawFlows() {
    const head = h('h2', { id: 'h-mxl-flows' }, `Flux — ${label(viewed)}`);
    if (!flows) { replace(flowsHost, head, loadingState('Lecture des flux…')); return; }
    if (!flows.readable) { replace(flowsHost, head, stateBox({ kind: 'error', title: 'Domaine illisible', message: flows.error })); return; }
    const rows = flows.flows.map((f) => {
      const [stTxt, stCls] = FLOW_STATE[f.state] || [f.state, 'badge-plain'];
      const rate = bitrateText(f.measured?.bytes_per_second);
      const choose = h('button', { type: 'button', class: 'btn btn-small', 'aria-pressed': String(selected === f.id),
        onclick: () => { selected = f.id; drawFlows(); drawDetail(); detailHost.scrollIntoView({ block: 'nearest' }); } }, 'Choisir');
      return h('tr', { class: selected === f.id ? 'is-checked' : null, 'data-flow': f.id },
        h('td', {}, h('span', { class: `badge ${stCls}` }, stTxt)),
        h('td', {}, h('strong', {}, f.label), h('div', { class: 'mono help' }, f.id)),
        h('td', {}, KIND[f.kind] || f.kind),
        h('td', {}, [f.width && f.height ? `${f.width}×${f.height}` : null, rateText(f), f.channels ? `${f.channels} canaux` : null].filter(Boolean).join(', ') || '—'),
        h('td', {}, rate ?? h('span', { class: 'help', title: 'Débit non mesuré (flux arrêté, SDK absent, domaine non actif, ou format inconnu)' }, 'inconnu')),
        h('td', {}, f.measured?.last_write ? formatDate(f.measured.last_write) : h('span', { class: 'help' }, 'inconnue')),
        h('td', {}, choose));
    });
    replace(flowsHost, head,
      flows.flows.length ? h('div', { class: 'table-wrap' }, h('table', { class: 'table' },
        h('thead', {}, h('tr', {}, ['État', 'Flux', 'Type', 'Caractéristiques', 'Débit mesuré', 'Dernière écriture', ''].map((c) => h('th', { scope: 'col' }, c)))),
        h('tbody', {}, rows)))
        : stateBox({ kind: 'empty', title: 'Aucun flux', message: 'Aucune application n’écrit dans ce domaine pour l’instant (pour un essai : scripts/mxl-test-source.sh start).' }),
      viewed !== st.applied ? notUsedNotice() : null,
      h('p', { class: 'help' }, flows.live_at ? `Mesures du service d’ingest (outil mxl-info du SDK), actualisées toutes les 5 s : ${formatDate(flows.live_at)}. Débit = rythme mesuré des grains × taille d’un grain non compressé.`
        : 'Mesures en direct indisponibles (SDK MXL absent du service d’ingest, ou service injoignable) : débit inconnu.'));
  }

  // « Actif » qualifie un flux (un écrivain l'alimente) ; le domaine « utilisé par Theia » est celui que le service
  // d'ingest enregistre. Un domaine non utilisé reste visible et mesuré, mais pas enregistrable.
  function notUsedNotice() {
    return h('p', { class: 'notice notice-warn', id: 'mxl-not-used' }, 'Ce domaine n’est pas celui utilisé par Theia (domaine utilisé : ',
      h('strong', {}, label(st.applied ?? st.requested)), '). Ses flux sont visibles, mesurés et ont un aperçu, mais ne sont enregistrables qu’une fois ce domaine utilisé. ',
      h('button', { type: 'button', class: 'btn btn-small requires-online', onclick: () => openChange(viewed) }, 'Utiliser ce domaine…'));
  }

  // Fiche du flux choisi : aperçu, débit, informations, enregistrement ------------------------------------------
  function drawDetail() {
    const f = flows?.flows?.find((x) => x.id === selected);
    if (!f) { replace(detailHost, h('h2', { id: 'h-mxl-flow' }, 'Flux choisi'), h('p', { class: 'help' }, 'Choisissez un flux dans la liste pour voir son aperçu, son débit et l’enregistrer.')); return; }
    const [stTxt, stCls, stHelp] = FLOW_STATE[f.state] || [f.state, 'badge-plain', ''];
    const m = f.measured;
    const points = sparkline(m?.history);
    const rate = bitrateText(m?.bytes_per_second);
    const unit = f.kind === 'audio' ? 'échantillons/s' : 'images/s';
    const isActive = viewed === st.applied;
    const rec = recordings.find((r) => r.video_flow_id === f.id && ['starting', 'recording', 'finalizing'].includes(r.state))
      || recordings.find((r) => r.video_flow_id === f.id);
    const diag = [];
    if (f.state === 'stopped') diag.push('Aucun écrivain : démarrez l’application MXL qui produit ce flux.');
    if (f.state === 'interrupted') diag.push(`Écrivain présent mais aucune écriture depuis ${m?.last_write ? formatDate(m.last_write) : 'plus de 3 s'}.`);
    if (!m && f.state !== 'stopped') diag.push('Mesures en direct indisponibles (SDK MXL absent du service d’ingest, ou service injoignable).');
    if (m && m.bytes_per_second === null) diag.push('Format non reconnu : rythme mesuré, débit en octets inconnu.');
    if (f.error) diag.push(`Définition du flux : ${f.error}`);
    const recLive = rec?.state === 'recording' && rec.recording_id && ['live', 'complete'].includes(rec.live_status) ? rec : null;
    const preview = f.kind !== 'video' ? h('p', { class: 'help' }, 'Flux audio : pas de lecture vidéo.')
      : h('div', { class: 'mxl-preview' },
        watching?.flow === f.id ? h('p', { class: 'help', role: 'status' }, 'Lecture en cours ci-dessous.')
          : h('div', { class: 'mxl-preview-empty', role: 'status' }, f.state === 'stopped' ? 'Flux arrêté : aucun écrivain, rien à regarder.'
            : h('button', { type: 'button', class: 'btn btn-primary requires-online', id: 'mxl-watch', onclick: () => (recLive ? openLive(recLive) : watchFlow(f)) },
              'Regarder en direct')),
        h('p', { class: 'help' }, recLive ? 'Pendant l’enregistrement : vidéo du proxy en direct de l’enregistrement (H.264, avec le son).'
          : 'Vraie vidéo du flux, encodée à la demande en H.264 360 lignes, sans son, avec quelques secondes de retard ; arrêtée à la fermeture du lecteur (10 min au plus).'));
    replace(detailHost,
      h('h2', { id: 'h-mxl-flow' }, `Flux — ${f.label} `, h('span', { class: `badge ${stCls}`, id: 'mxl-flow-state' }, stTxt)),
      h('p', { class: 'help' }, stHelp),
      h('div', { class: 'mxl-detail-grid' },
        preview,
        h('div', {},
          h('dl', { class: 'meta-list' },
            h('dt', {}, 'Débit'), h('dd', { id: 'mxl-rate' }, rate ? h('strong', {}, rate) : h('span', { class: 'help' }, 'inconnu'),
              m?.grain_rate !== null && m?.grain_rate !== undefined ? ` (${m.grain_rate.toLocaleString('fr-FR', { maximumFractionDigits: 2 })} ${unit} mesurés)` : ''),
            points ? [h('dt', {}, 'Évolution (2 min)'), h('dd', {}, (() => {
              const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
              svg.setAttribute('viewBox', '0 0 220 40'); svg.setAttribute('width', '220'); svg.setAttribute('height', '40');
              svg.setAttribute('role', 'img'); svg.setAttribute('aria-label', 'Évolution du débit sur 2 minutes');
              const line = document.createElementNS('http://www.w3.org/2000/svg', 'polyline');
              line.setAttribute('points', points); line.setAttribute('fill', 'none'); line.setAttribute('stroke', 'currentColor'); line.setAttribute('stroke-width', '2');
              svg.append(line); return svg;
            })())] : null,
            h('dt', {}, 'Dernière écriture'), h('dd', {}, m?.last_write ? formatDate(m.last_write)
              : h('span', { class: 'help' }, f.kind === 'audio' && m ? 'non fournie par le SDK pour l’audio' : 'inconnue')),
            h('dt', {}, 'Format'), h('dd', {}, formatText(f.media_type) || h('span', { class: 'help' }, 'inconnu')),
            f.width ? [h('dt', {}, 'Résolution'), h('dd', {}, `${f.width}×${f.height}`)] : null,
            f.rate ? [h('dt', {}, f.kind === 'audio' ? 'Échantillonnage' : 'Cadence nominale'), h('dd', {}, rateText(f))] : null,
            f.channels ? [h('dt', {}, 'Voies'), h('dd', {}, String(f.channels))] : null,
            h('dt', {}, 'Durée'), h('dd', {}, 'flux continu (pas de durée)'),
            f.live?.['Latency (grains, ms)'] ? [h('dt', {}, 'Latence (grains, ms)'), h('dd', { class: 'mono' }, f.live['Latency (grains, ms)'])] : null,
            h('dt', {}, 'Identifiant'), h('dd', { class: 'mono' }, f.id),
            h('dt', {}, 'Domaine'), h('dd', {}, label(viewed))),
          diag.length ? h('ul', { class: 'notice notice-warn', role: 'status' }, diag.map((d) => h('li', {}, d))) : null)),
      f.kind === 'video' ? recordingForm(f, rec, isActive) : null);
  }

  function recordingForm(f, rec, isActive) {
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
    const start = h('button', { type: 'submit', class: 'btn btn-primary requires-online', id: 'mxl-rec-start', disabled: !isActive || f.state === 'stopped' },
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
      !isActive ? h('p', { class: 'help', id: 'mxl-rec-why' }, 'Enregistrement impossible : ce domaine n’est pas celui utilisé par Theia (domaine utilisé : ',
        h('strong', {}, label(st.applied ?? st.requested)), '). ', h('button', { type: 'button', class: 'btn btn-small requires-online', onclick: () => openChange(viewed) }, 'Utiliser ce domaine…'))
        : h('p', { class: 'help' }, f.state === 'stopped' ? 'Flux arrêté : aucun écrivain.' : 'Encodé en H.264 / AAC à la réception, puis déposé dans la médiathèque à l’arrêt (vignette et proxy comme pour un dépôt). Aperçu vidéo pendant l’enregistrement.'),
      h('div', { class: 'actions' }, start), formMsg);
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (start.disabled) return;
      const n = Number(minutes.value);
      if (!Number.isInteger(n) || n < 1 || n > 720) { markInvalid(minutes, 'Entre 1 et 720 minutes.'); minutes.focus(); return; }
      if (!folderSel.value) { markInvalid(folderSel, 'Choisissez un dossier.'); return; }
      busy(start, true, 'Démarrage…');                         // empêche les doubles clics ; l'API refuse aussi (409)
      try {
        await api.mxlStartRecording({ video_flow_id: f.id, audio_flow_id: audioSel.value || null, folder_id: folderSel.value, max_duration_seconds: n * 60,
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
      } catch { /* l'état sera relu au prochain tour */ }
      watching.poll = setTimeout(poll, 3000);
    };
    poll();
  }

  // Enregistrements MXL ----------------------------------------------------------------------------------------
  function drawRecordings() {
    replace(recHost, h('h2', { id: 'h-mxl-recs' }, 'Enregistrements MXL'),
      recordings.length ? h('div', { class: 'table-wrap' }, h('table', { class: 'table' },
        h('thead', {}, h('tr', {}, ['Flux', 'État', 'Destination', 'Début', 'Durée', 'Taille', 'Média', ''].map((c) => h('th', { scope: 'col' }, c)))),
        h('tbody', {}, recordings.map((r) => {
          const [t, cls] = REC_STATE[r.state] || [r.state, 'badge-plain'];
          return h('tr', {}, h('td', {}, r.name), h('td', {}, h('span', { class: `badge ${cls}` }, t), r.message && ['error', 'finalizing'].includes(r.state) ? h('div', { class: r.state === 'error' ? 'help field-error' : 'help' }, r.message) : null),
            h('td', {}, destText(r)),
            h('td', {}, r.started_at ? formatDate(r.started_at) : '—'), h('td', {}, r.duration_seconds ? formatDuration(r.duration_seconds) : '—'),
            h('td', {}, r.bytes_received ? formatBytes(r.bytes_received) : '—'),
            h('td', {}, r.asset_id ? h('a', { href: `#/assets/${r.asset_id}` }, 'Ouvrir') : '—'),
            h('td', {}, ['starting', 'recording'].includes(r.state) ? h('button', { type: 'button', class: 'btn btn-small requires-online',
              onclick: async (e) => { busy(e.currentTarget, true, 'Arrêt…'); try { await api.mxlStopRecording(r.source_id); await tick(true); } catch (err) { formMessage(msg, 'error', `Arrêt impossible : ${err.message}`); } } }, 'Arrêter') : null));
        }))))
        : h('p', { class: 'help' }, 'Aucun enregistrement MXL pour l’instant : choisissez un flux vidéo, puis « Démarrer l’enregistrement ».'));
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
        const text = st.status === 'applied' && st.requested === changing.target ? `Domaine « ${label(changing.target)} » appliqué par le service d’ingest.`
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

  replace(main, header(), intro, activeHost, domainsHost, flowsHost, detailHost, liveHost, recHost);
  drawActive(); drawDomains(); drawFlows(); drawDetail(); drawRecordings();
  tick(false);
  return () => { clearTimeout(timer); if (watching) { if (watching.session) api.mxlStopLive(watching.session).catch(() => {}); clearTimeout(watching.poll); watching.panel.destroy(); } };
}
