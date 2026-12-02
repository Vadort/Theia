// MXL (bêta, administrateurs) : domaines MXL du serveur, domaine actif et changement de domaine, flux et mesures
// en direct. Inspirée de MXL Info GUI (cbcrc/mxl-hands-on), adaptée à Theia. Le domaine n'est présenté comme actif
// que lorsque le service d'ingest l'utilise réellement (statut « applied » renvoyé par l'API) ; droits, validation
// et journalisation sont faits par l'API.
import { announce, busy, confirmDialog, errorState, formMessage, h, loadingState, markInvalid, pageHeader, replace,
  stateBox } from '../dom.js';
import { formatDate } from '../format.js';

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
const rateText = (f) => (f.rate ? (f.kind === 'audio' ? f.rate : `${f.rate} i/s`) : '');

// --- Page -------------------------------------------------------------------------------------------------

export async function render({ api, main, signal, params = {} }) {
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
    h('strong', {}, 'sur ce serveur uniquement'), '. Theia lit les flux du domaine actif et les enregistre comme médias (page Ingest). ',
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
      h('h2', { id: 'h-mxl-active' }, 'Domaine actif'),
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
          h('td', {}, h('strong', {}, d.label), d.domain === st.applied ? [' ', h('span', { class: 'badge badge-ok' }, 'Actif')] : null,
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
      const live = liveSummary(f.live);
      const detail = h('details', {}, h('summary', {}, 'Détails'), h('dl', { class: 'meta-list compact' },
        h('dt', {}, 'Identifiant'), h('dd', { class: 'mono' }, f.id),
        f.media_type ? [h('dt', {}, 'Format'), h('dd', {}, f.media_type)] : null,
        f.error ? [h('dt', {}, 'Erreur'), h('dd', {}, f.error)] : null,
        Object.entries(f.live || {}).map(([k, v]) => [h('dt', {}, k), h('dd', { class: 'mono' }, v)])));
      return h('tr', {},
        h('td', {}, h('span', { class: `badge ${f.active ? 'badge-ok' : 'badge-plain'}` }, f.active ? 'Actif' : 'Inactif')),
        h('td', {}, h('strong', {}, f.label), detail),
        h('td', {}, KIND[f.kind] || f.kind),
        h('td', {}, [f.width && f.height ? `${f.width}×${f.height}` : null, rateText(f), f.channels ? `${f.channels} canaux` : null].filter(Boolean).join(', ') || '—'),
        h('td', {}, live || h('span', { class: 'help' }, f.active ? '—' : 'aucun écrivain')),
        h('td', {}, f.kind === 'video' && viewed === st.applied ? h('a', { class: 'btn btn-small', href: `#/ingest?mxl_flow=${encodeURIComponent(f.id)}` }, 'Enregistrer…') : null));
    });
    replace(flowsHost, head,
      flows.flows.length ? h('div', { class: 'table-wrap' }, h('table', { class: 'table' },
        h('thead', {}, h('tr', {}, ['État', 'Flux', 'Type', 'Caractéristiques', 'En direct', ''].map((c) => h('th', { scope: 'col' }, c)))),
        h('tbody', {}, rows)))
        : stateBox({ kind: 'empty', title: 'Aucun flux', message: 'Aucune application n’écrit dans ce domaine pour l’instant.' }),
      h('p', { class: 'help' }, flows.live_at ? `Mesures en direct (outil mxl-info du SDK, service d’ingest) : ${formatDate(flows.live_at)}.`
        : viewed === st.applied ? 'Mesures en direct indisponibles (SDK MXL absent du service d’ingest, ou service injoignable).'
          : 'Mesures en direct : seulement pour le domaine actif.'));
  }

  // Actualisation -----------------------------------------------------------------------------------------
  async function tick(fast) {
    clearTimeout(timer);
    try {
      [st, flows] = await Promise.all([api.mxlStatus(signal), api.mxlDomainFlows(viewed, signal)]);
    } catch (err) { if (!signal.aborted) formMessage(msg, 'error', `Actualisation impossible : ${err.message}`); }
    if (signal.aborted) return;
    drawActive(); drawDomains(); drawFlows(); drawSteps();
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

  replace(main, header(), intro, activeHost, domainsHost, flowsHost);
  drawActive(); drawDomains(); drawFlows();
  tick(false);
  return () => clearTimeout(timer);
}
