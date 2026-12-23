// Jobs : générations de vignettes et transcodages des proxys vidéo, avec état, avancement, média
// associé et erreurs ; envois « Send to » vers le playout (type de job distinct : étape, avancement, conformité,
// destination exacte, erreur, relance). Relance d'un job en échec : bouton « Relancer » (sans clic droit), ou menu
// contextuel (clic droit, touche Menu, Maj+F10). « Supprimer le job » (menu contextuel) : le retire de la liste
// sans détruire le fichier produit ; un job en attente est annulé, un job en cours ne peut pas être supprimé.
// Les droits sont revérifiés par l'API à chaque action.
import { announce, busy, closeContextMenu, confirmDialog, errorState, formMessage, h, isContextMenuOpen, loadingState, menuAnchor,
  openContextMenu, pageHeader, replace, stateBox, statusBadge } from '../dom.js';
import { KIND_LABELS, formatBytes, formatDate, formatRelative, pageInfo, statusLabel } from '../format.js';
import { icon } from '../icons.js';
import { decisionLabel, decisionNode, encoderNode } from '../decision.js';
import { choosingPriority, priorityControl, priorityLabel } from '../priority.js';
import { selection } from '../selection.js';
import { MODE_LABELS, qcSummary } from '../send.js';

const PAGE_SIZE = 50;
const ACTIVE = new Set(['pending', 'processing']);
const STATUS_ORDER = ['processing', 'pending', 'failed', 'ready'];
const STATUS_CHIPS = { processing: 'En cours', pending: 'En attente', failed: 'En échec', ready: 'Terminés' };

/** Erreur affichée une seule fois : texte court tel quel ; texte long en deux parties (début visible, suite dépliable),
 *  jamais répété. Fonction pure (sans DOM) : { head, tail }, testée. */
export function splitError(text, max = 90) {
  const t = (text || '').trim();
  if (t.length <= max) return { head: t, tail: '' };
  const cut = t.lastIndexOf(' ', max) > max / 2 ? t.lastIndexOf(' ', max) : max;
  return { head: t.slice(0, cut), tail: t.slice(cut) };
}

const errorNode = (text) => {
  const { head, tail } = splitError(text);
  if (!tail) return h('span', { class: 'job-error' }, head);
  return h('details', { class: 'job-error' }, h('summary', {}, head, h('span', { class: 'ellipsis', 'aria-hidden': 'true' }, ' …')),
    h('span', {}, tail));
};

/** Texte de la colonne « Dernière erreur » d'un envoi : le détail d'une non-conformité figure déjà dans la colonne
 *  « Conformité » ; il n'est pas répété (fonction pure, testée). */
export function sendErrorText(s) {
  if (!s.error) return null;
  if (s.qc && s.qc.conform === false && /^non conforme/.test(s.error)) return 'Fichier non publié : contrôle de conformité en échec (rapport téléchargeable).';
  return s.error;
}

/** Colonne « Étape » d'un envoi : courte (le chemin figure déjà dans « Destination ») ; fonction pure, testée. */
export function sendStepText(s) {
  if (s.status === 'failed') return 'échec';
  if (s.status === 'done') return `fichier vérifié à destination${s.bytes_done ? ` (${formatBytes(s.bytes_done)})` : ''}`;
  return s.detail || '—';
}

/** Adresse de la page Jobs pour des paramètres (vides omis) ; fonction pure, testée. */
export function jobsHash(params) {
  const q = new URLSearchParams();
  for (const k of ['status', 'kind', 'asset', 'page']) if (params[k]) q.set(k, params[k]);
  const qs = q.toString();
  return `#/jobs${qs ? `?${qs}` : ''}`;
}

const SEND_STATUS = { pending: 'pending', processing: 'processing', done: 'ready', failed: 'failed' };
/** État des envois pour un filtre d'état des jobs (« Terminés » = done) ; fonction pure, testée. */
export const sendStatusFilter = (status) => (status === 'ready' ? 'done' : status || '');
/** Les envois sont-ils affichés pour ce filtre de type ? (tous les types, ou « Send to ») ; fonction pure, testée. */
export const showSends = (kind) => !kind || kind === 'send';

/** Texte de la colonne « Progression ». */
export function progressText(job) {
  if (job.status === 'ready') return 'Terminé';
  if (job.status === 'processing' && job.waiting) return 'En attente d’une place FFmpeg';
  if (job.status === 'processing') return job.progress === null || job.progress === undefined ? 'En cours…' : `${job.progress} %`;
  if (job.status === 'pending') return 'En attente';
  return job.progress ? `Interrompu à ${job.progress} %` : '—';
}

/** Pastille du lien « Jobs » : échecs (prioritaires) sinon jobs en cours. Fonction pure (testée). */
/** Compteurs des jobs et des envois « Send to » réunis (pastille de navigation) ; fonction pure, testée. */
export function mergeCounts(jobs = {}, sends = {}) {
  return { failed: (jobs.failed || 0) + (sends.failed || 0), processing: (jobs.processing || 0) + (sends.processing || 0),
    pending: (jobs.pending || 0) + (sends.pending || 0), ready: (jobs.ready || 0) + (sends.done || 0) };
}

export function jobsBadge(counts) {
  if (!counts) return null;
  if (counts.failed) return { text: String(counts.failed), kind: 'failed', label: `${counts.failed} job${counts.failed > 1 ? 's' : ''} en échec` };
  const busy = (counts.processing || 0) + (counts.pending || 0);
  if (busy) return { text: String(busy), kind: 'busy', label: `${busy} job${busy > 1 ? 's' : ''} en cours ou en attente` };
  return null;
}

/** Jobs relançables d'une page (échec + droit de modification). Fonction pure (testée). */
export const retryable = (items) => items.filter((j) => j.status === 'failed' && j.can_retry);

/** « Supprimer le job » : disponibilité, raison si indisponible, et conséquences selon l'état (fonction pure, testée). */
export function deleteInfo(job) {
  const what = `${KIND_LABELS[job.kind].toLowerCase()} de « ${job.asset.title} »`;
  if (job.status === 'processing') return { disabled: true, what, hint: 'Job en cours d’exécution : attendre sa fin (ou son échec) pour le supprimer.' };
  if (!job.can_delete) return { disabled: true, what, hint: 'Droit de suppression requis sur le dossier du média.' };
  const consequences = {
    pending: ['Le job est annulé : il ne démarrera pas.', 'Le média reste sans ce dérivé tant qu’il n’est pas relancé depuis sa fiche.'],
    failed: ['L’erreur n’apparaît plus dans la page Jobs ; elle reste visible sur la fiche du média.'],
    ready: ['Le fichier produit est conservé : la fiche du média n’est pas modifiée.'],
  }[job.status] || [];
  return { disabled: false, what, consequences: [...consequences,
    'Le média n’est pas supprimé. Une relance ou une régénération fait réapparaître le job.'] };
}

/** « Supprimer l'envoi » (Send to) : disponibilité, raison si indisponible, conséquences (fonction pure, testée). */
export function sendDeleteInfo(send) {
  const what = `envoi de « ${send.asset_title || 'média supprimé'} » vers ${send.storage_name || 'un stockage supprimé'} › ${send.path}`;
  if (send.status === 'processing') return { disabled: true, what, hint: 'Envoi en cours d’exécution : attendre sa fin (ou son échec) pour le supprimer.' };
  if (!send.can_delete) return { disabled: true, what, hint: 'Droit de suppression requis sur le dossier du média.' };
  const consequences = {
    pending: ['L’envoi est annulé : il ne démarrera pas.'],
    failed: ['Son erreur ne sera plus affichée.'],
    done: ['Le fichier déjà livré reste sur le stockage de playout : il n’est pas supprimé.'],
  }[send.status] || [];
  return { disabled: false, what, consequences: [...consequences,
    'L’envoi disparaît de la page Jobs et de la fiche du média ; le journal d’audit garde la trace de la suppression.', 'Le média n’est pas supprimé.'] };
}

/** Délai avant la prochaine actualisation : rapide tant qu'un job visible est actif. */
export function refreshDelay(items) {
  return items.some((j) => ACTIVE.has(j.status)) ? 3000 : 15000;
}

export async function render({ api, params, main, signal, navigate }) {
  let page = Math.max(1, Number(params.page) || 1);
  const filters = { status: params.status || '', kind: params.kind || '', asset_id: params.asset || '' };
  const msg = h('div', { 'aria-live': 'polite', tabindex: '-1' });
  const results = h('section', { 'aria-labelledby': 'h-jobs-list' });
  let timer = null;
  let focusedId = null;

  const savePriority = async (call, id, value) => {
    try {
      await call(id, value);
      announce(`Priorité : ${priorityLabel(value)}`);
    } catch (err) {
      formMessage(msg, 'error', `Priorité non modifiée : ${err.message}`);
    }
    await load({ quiet: true });
  };

  const retry = async (job, trigger) => {
    if (trigger) busy(trigger, true, 'Relance…');
    try {
      await api.retryJob(job.id);
      const text = `Relance demandée : ${KIND_LABELS[job.kind].toLowerCase()} de « ${job.asset.title} ».`;
      formMessage(msg, 'ok', text);
      announce(text);
    } catch (err) {
      formMessage(msg, 'error', err.message);
    }
    await load();
  };

  const removeJob = async (job) => {
    const info = deleteInfo(job);
    if (info.disabled) { formMessage(msg, 'error', info.hint); return; }
    const ok = await confirmDialog({ title: `Supprimer le job : ${info.what} ?`, danger: true,
      confirmLabel: job.status === 'pending' ? 'Annuler et supprimer le job' : 'Supprimer le job',
      message: `Job ${statusLabel(job.status).toLowerCase()} : ${info.what}.`, consequences: info.consequences });
    if (!ok) return;
    try {
      await api.deleteJob(job.id);
      const text = `Job supprimé : ${info.what}${job.status === 'pending' ? ' (annulé avant son démarrage)' : ''}.`;
      formMessage(msg, 'ok', text);
      announce(text);
      focusedId = null;
    } catch (err) {
      formMessage(msg, 'error', `Suppression du job impossible : ${err.message}`);
    }
    await load({ quiet: true });
    msg.focus?.();
  };

  // Cases à cocher : jobs et envois en échec ou annulés (un job annulé est affiché « en échec »), droit de suppression requis.
  const canPick = () => filters.status === 'failed';      // cases à cocher : liste « En échec » seulement
  const canRemove = () => Boolean(filters.status);        // liste « Tous » : aucune suppression
  const selectable = (items) => items.filter((j) => j.status === 'failed' && j.can_delete).map((j) => j.id);
  const afterRemoval = async ({ errors, text }) => {
    formMessage(msg, errors.length ? 'error' : 'ok', text);
    focusedId = null;
    await load({ quiet: true });
    msg.focus?.();
  };
  const jobSelection = selection({ remove: (id) => api.deleteJob(id), after: afterRemoval,
    message: 'Les jobs choisis disparaissent de cette page. Les médias et les fichiers déjà produits sont conservés.' });
  const sendSelection = selection({ remove: (id) => api.deleteSend(id), after: afterRemoval,
    message: 'Les envois choisis disparaissent de cette page et de la fiche du média. Les médias et les fichiers déjà livrés sont conservés.' });

  const showMenu = (job, x, y, row) => {
    const del = deleteInfo(job);
    openContextMenu({ x, y, returnFocus: row, label: `Actions pour ${KIND_LABELS[job.kind].toLowerCase()} de « ${job.asset.title} »`,
      items: [
        { label: 'Relancer le job', disabled: !job.can_retry, action: () => retry(job, null),
          hint: job.status !== 'failed' ? 'Seul un job en échec peut être relancé.' : 'Droit de modification requis sur le dossier.' },
        { label: 'Ouvrir le média', action: () => navigate(`/assets/${job.asset.id}`) },
        { label: 'Voir tous les jobs de ce média', action: () => navigate('/jobs', { asset: job.asset.id }) },
        ...(canRemove() ? [{ label: 'Supprimer le job', danger: true, disabled: del.disabled, hint: del.hint, action: () => removeJob(job) }] : []),
      ] });
  };

  const row = (job) => {
    const actions = job.can_retry
      ? h('button', { type: 'button', class: 'btn btn-small requires-online', onclick: (e) => retry(job, e.currentTarget) }, icon('retry', { size: 15 }), 'Relancer')
      : job.status === 'failed' ? h('span', { class: 'help' }, 'Droit de modification requis') : '—';
    const progress = job.status === 'processing' && !job.waiting
      ? h('div', { class: 'job-progress' },
        job.progress === null || job.progress === undefined
          ? h('progress', { 'aria-label': 'Avancement inconnu' })
          : h('progress', { max: '100', value: String(job.progress), 'aria-label': `Avancement : ${job.progress} %` }),
        h('span', {}, progressText(job)))
      : progressText(job);
    const error = !job.error ? '—' : job.error.length > 90
      ? errorNode(job.error) : h('span', { class: 'job-error' }, job.error);
    const tr = h('tr', { class: `job-row is-${job.status}`, tabindex: '0', 'data-job': job.id,
      'aria-label': `${KIND_LABELS[job.kind]} de « ${job.asset.title} », ${statusLabel(job.status)}. Touche Menu ou Maj+F10 pour les actions.` },
      canPick() ? jobSelection.cell(job.id, `${KIND_LABELS[job.kind].toLowerCase()} de « ${job.asset.title} »`) : null,
      h('td', {}, h('a', { href: `#/assets/${job.asset.id}` }, job.asset.title), job.asset.code ? h('div', { class: 'muted mono' }, job.asset.code) : null),
      h('td', {}, KIND_LABELS[job.kind], job.decision ? h('div', { class: `decision-chip ${job.decision.outcome === 'conform' ? 'is-conform' : 'is-convert'}`, title: decisionLabel(job.decision) }, decisionNode(job.decision)) : null, encoderNode(job.encoder)),
      h('td', {}, statusBadge(job.status)),
      h('td', {}, priorityControl({ value: job.priority, editable: job.can_prioritize, what: `${KIND_LABELS[job.kind].toLowerCase()} de « ${job.asset.title} »`,
        save: (v) => savePriority(api.setJobPriority, job.id, v) })),
      h('td', {}, progress),
      h('td', { class: 'num' }, String(job.attempts)),
      h('td', {}, error),
      h('td', {}, h('time', { datetime: job.updated_at, title: formatDate(job.updated_at) }, formatRelative(job.updated_at))),
      h('td', {}, actions));
    tr.addEventListener('contextmenu', (e) => { e.preventDefault(); showMenu(job, e.clientX, e.clientY, tr); });
    tr.addEventListener('keydown', (e) => {
      if (e.target !== tr) return;
      if (e.key === 'ContextMenu' || (e.key === 'F10' && e.shiftKey)) {
        e.preventDefault();
        const { x, y } = menuAnchor(tr);
        showMenu(job, x, y, tr);
      }
    });
    tr.addEventListener('focus', () => { focusedId = job.id; });
    return tr;
  };

  // Filtre par état appliqué sur place : pas de nouveau rendu de la page, donc ni retour en haut ni perte du focus.
  // L'adresse est mise à jour (historique, lien partageable) ; un clic avec modificateur ouvre toujours un onglet.
  const applyStatus = async (status) => {
    filters.status = status;
    page = 1;
    statusSel.value = status;
    history.pushState(null, '', jobsHash({ ...params, status, page: undefined }));
    await load({ quiet: true, focusStatus: status || 'all' });
  };
  const chipLink = (status, label, count, cls) => h('a', { class: cls, href: jobsHash({ ...params, status, page: undefined }),
    'data-status': status || 'all', 'aria-current': (filters.status || '') === status ? 'page' : null,
    onclick: (e) => {
      if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      e.preventDefault();
      applyStatus(status);
    } }, label, h('strong', {}, String(count)));
  const chips = (counts) => h('ul', { class: 'chips', 'aria-label': 'Jobs par état' },
    h('li', {}, chipLink('', 'Tous', Object.values(counts).reduce((a, b) => a + b, 0), 'chip')),
    STATUS_ORDER.map((s) => h('li', {}, chipLink(s, STATUS_CHIPS[s], counts[s] || 0, `chip chip-${s}`))));

  const schedule = (items) => {
    clearTimeout(timer);
    if (signal.aborted) return;
    timer = setTimeout(() => {
      if (document.hidden || isContextMenuOpen() || choosingPriority()) { schedule(items); return; }  // pas d'actualisation sous le menu
      load({ quiet: true });
    }, refreshDelay(items));
  };

  async function load({ quiet = false, focusStatus = null } = {}) {
    if (!quiet) replace(results, loadingState('Chargement des jobs…'));
    let data;
    let sends = null;
    let sendsError = null;
    try {
      data = filters.kind === 'send' ? { items: [], total: 0, counts: {} }
        : await api.jobs({ ...filters, limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE }, signal);
      if (showSends(filters.kind)) {
        try {
          sends = await api.sends({ status: sendStatusFilter(filters.status) || undefined, asset_id: filters.asset_id || undefined, limit: 50 }, signal);
        } catch (err) {
          if (err.name === 'AbortError' || signal.aborted) return;
          sendsError = err;
        }
      }
    } catch (err) {
      if (err.name === 'AbortError' || signal.aborted) return;
      if (quiet) { formMessage(msg, 'error', `Actualisation interrompue : ${err.message}`); schedule([]); return; }
      replace(results, errorState(err, { onRetry: () => load(), what: 'les jobs' }));
      return;
    }
    if (signal.aborted) return;
    // Compteurs à jour pour la pastille « Jobs » de la navigation (comptes de tous les jobs visibles).
    if (!filters.asset_id) document.dispatchEvent(new CustomEvent('mam:jobs-counts', { detail: mergeCounts(data.counts, sends?.counts) }));
    const info = pageInfo(data.total, PAGE_SIZE, (page - 1) * PAGE_SIZE);
    const filtered = Boolean(filters.status || filters.kind || filters.asset_id);
    const children = filters.kind === 'send' ? [] : [h('h2', { id: 'h-jobs-list', class: 'jobs-section-title' }, 'Traitements des médias (vignettes, proxys, formats pivot)'),
      chips(data.counts)];
    if (filters.kind === 'send') {
      // envois seulement
    } else if (!data.items.length) {
      children.push(filtered
        ? stateBox({ kind: 'empty', title: 'Aucun job ne correspond à ces critères', actions: [h('a', { class: 'btn', href: '#/jobs' }, 'Voir tous les jobs')] })
        : stateBox({ kind: 'empty', title: 'Aucun job', message: 'Les jobs apparaissent après le dépôt d’une vidéo ou d’une image, dans les dossiers que vous pouvez consulter.' }));
    } else {
      const failed = retryable(data.items);
      jobSelection.start(selectable(data.items));
      const bulk = failed.length > 1 ? h('button', { type: 'button', class: 'btn btn-small requires-online', id: 'retry-all',
        onclick: async (e) => {
          const btn = e.currentTarget;
          const ok = await confirmDialog({ title: `Relancer ${failed.length} jobs en échec ?`, danger: false, confirmLabel: 'Relancer',
            message: 'Chaque job repart de zéro, dans la limite des traitements FFmpeg simultanés.',
            consequences: ['Seuls les jobs en échec affichés sur cette page, sur lesquels vous avez le droit de modification, sont relancés.',
              'Un job déjà relancé entre-temps n’est pas relancé une seconde fois (contrôle de l’API).'] });
          if (!ok) return;
          busy(btn, true, 'Relance…');
          let done = 0;
          const errors = [];
          for (const job of failed) {
            try { await api.retryJob(job.id); done += 1; } catch (err) { errors.push(`${job.asset.title} : ${err.message}`); }
          }
          const text = `${done} job${done > 1 ? 's' : ''} relancé${done > 1 ? 's' : ''}${errors.length ? `, ${errors.length} refusé${errors.length > 1 ? 's' : ''} (${errors.join(' ; ')})` : ''}.`;
          formMessage(msg, errors.length ? 'error' : 'ok', text);
          announce(text);
          await load();
        } }, icon('retry', { size: 15 }), `Relancer les échecs affichés (${failed.length})`) : null;
      children.push(h('div', { class: 'results-bar' },
        h('p', { class: 'help' }, 'Clic droit sur une ligne, ou touche Menu / Maj+F10 quand elle a le focus, pour ses actions.'),
        h('span', { class: 'actions' }, h('span', { class: 'refresh-note' }, 'Actualisation automatique'), bulk, canPick() ? jobSelection.button : null)),
        h('div', { class: 'table-wrap' }, h('table', {},
          h('caption', {}, `${data.total} job${data.total > 1 ? 's' : ''}${data.total > PAGE_SIZE ? ` — page ${info.page} sur ${info.pages}` : ''}`),
          h('thead', {}, h('tr', {}, canPick() ? jobSelection.head() : null, ['Média', 'Type', 'État', 'Priorité', 'Progression', 'Tentatives', 'Dernière erreur', 'Mis à jour', 'Actions']
            .map((c) => h('th', { scope: 'col' }, c)))),
          h('tbody', {}, data.items.map(row)))));
      jobSelection.sync();
      if (info.pages > 1) {
        children.push(h('nav', { class: 'pager', 'aria-label': 'Pagination' },
          h('button', { type: 'button', class: 'btn', disabled: !info.hasPrev, onclick: () => navigate('/jobs', { ...params, page: page - 1 }) }, '← Précédente'),
          h('span', {}, `Page ${info.page} sur ${info.pages}`),
          h('button', { type: 'button', class: 'btn', disabled: !info.hasNext, onclick: () => navigate('/jobs', { ...params, page: page + 1 }) }, 'Suivante →')));
      }
    }
    // Envois « Send to » en tête : sinon ils restaient sous la liste des jobs (50 lignes), invisibles sans défiler.
    if (showSends(filters.kind)) {
      sendSelection.start(selectable(sends?.items || []));
      children.unshift(sendsSection(sends, sendsError));
      sendSelection.sync();
    }
    const hadFocus = focusedId && results.contains(document.activeElement);
    replace(results, ...children);
    if (focusStatus) results.querySelector(`.chips a[data-status="${focusStatus}"]`)?.focus({ preventScroll: true });
    else if (hadFocus) results.querySelector(`[data-job="${focusedId}"], [data-send="${focusedId}"]`)?.focus({ preventScroll: true });
    if (focusStatus) announce(`${data.total} job${data.total > 1 ? 's' : ''} ${filters.status ? `: ${STATUS_CHIPS[filters.status].toLowerCase()}` : 'au total'}.`);
    schedule([...data.items, ...(sends?.items || []).map((x) => ({ status: x.status === 'done' ? 'ready' : x.status }))]);
  }

  // --- Envois « Send to » (type de job distinct du transcodage) -----------------------------------
  const retrySend = async (s, trigger) => {
    busy(trigger, true, 'Relance…');
    try {
      await api.retrySend(s.id);
      const text = `Envoi de « ${s.filename} » vers « ${s.storage_name} » relancé.`;
      formMessage(msg, 'ok', text);
      announce(text);
    } catch (err) {
      formMessage(msg, 'error', err.info?.code === 'exists'
        ? `« ${s.filename} » existe déjà sur « ${s.storage_name} » : relancez depuis la fiche du média pour choisir « ${err.info.suggestion} » ou confirmer le remplacement.`
        : `Relance impossible : ${err.message}`);
    }
    await load({ quiet: true });
  };

  // Rapport de conformité : téléchargé avec la session (droit de lecture revérifié par l'API), jamais par lien public.
  const downloadReport = async (s, trigger) => {
    busy(trigger, true, 'Téléchargement…');
    try {
      const res = await api.sendReport(s.id);
      const blob = await res.blob();
      const match = /filename\*=UTF-8''([^;]+)/.exec(res.headers.get('Content-Disposition') || '');
      const name = match ? decodeURIComponent(match[1]) : `rapport-conformite-${s.filename}.txt`;
      const url = URL.createObjectURL(blob);
      const a = h('a', { href: url, download: name, hidden: true });
      document.body.append(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 10000);
      announce(`Rapport de conformité téléchargé : ${name}.`);
    } catch (err) {
      formMessage(msg, 'error', `Rapport indisponible : ${err.message}`);
    }
    busy(trigger, false);
  };

  // « Envoyer quand même (format pivot) » : nouvel envoi, distinct de « Relancer » (qui refait la livraison PAD).
  const forcePivot = async (s, trigger, body = {}) => {
    busy(trigger, true, 'Envoi…');
    try {
      const job = await api.forcePivot(s.id, body);
      const text = `Envoi au format pivot de « ${s.asset_title} » lancé vers « ${job.storage_name} » › ${job.path} : ${s.force_pivot_info}. Suivi ci-dessous.`;
      formMessage(msg, 'ok', text);
      announce(text);
    } catch (err) {
      busy(trigger, false);
      if (err.info?.code === 'exists') {
        const ok = await confirmDialog({ title: `« ${err.info.message.split('»')[0].replace('«', '').trim()} » existe déjà`, danger: false,
          confirmLabel: `Utiliser « ${err.info.suggestion} »`, message: `${err.info.message}. Le fichier existant n’est pas modifié.` });
        if (ok) { await forcePivot(s, trigger, { filename: err.info.suggestion }); return; }
      } else {
        formMessage(msg, 'error', `Envoi du format pivot impossible : ${err.message}`);
      }
    }
    await load({ quiet: true });
  };

  const removeSend = async (s) => {
    const info = sendDeleteInfo(s);
    if (info.disabled) { formMessage(msg, 'error', info.hint); return; }
    const ok = await confirmDialog({ title: `Supprimer l’envoi : ${info.what} ?`, danger: true,
      confirmLabel: s.status === 'pending' ? 'Annuler et supprimer l’envoi' : 'Supprimer l’envoi',
      message: `Envoi ${s.status_label.toLowerCase()} : ${info.what}.`, consequences: info.consequences });
    if (!ok) return;
    try {
      await api.deleteSend(s.id);
      const text = `Envoi supprimé : ${info.what}${s.status === 'pending' ? ' (annulé avant son démarrage)' : ''}.`;
      formMessage(msg, 'ok', text);
      announce(text);
      focusedId = null;
    } catch (err) {
      formMessage(msg, 'error', `Suppression de l’envoi impossible : ${err.message}`);
    }
    await load({ quiet: true });
    msg.focus?.();
  };

  // Menu contextuel d'un envoi (clic droit, touche Menu, Maj+F10), comme pour les jobs de vignette, proxy et pivot.
  const showSendMenu = (s, x, y, row) => {
    const del = sendDeleteInfo(s);
    openContextMenu({ x, y, returnFocus: row, label: `Actions pour l’envoi de « ${s.asset_title || 'média supprimé'} »`,
      items: [
        { label: 'Relancer l’envoi', disabled: !s.can_retry, action: () => retrySend(s, null),
          hint: 'Seul un envoi en échec peut être relancé.' },
        ...(s.can_force_pivot ? [{ label: 'Envoyer quand même (format pivot)', action: () => forcePivot(s, null) }] : []),
        ...(s.qc ? [{ label: 'Télécharger le rapport de conformité', action: () => downloadReport(s, null) }] : []),
        { label: 'Ouvrir le média', disabled: !s.asset_title, hint: 'Média supprimé.', action: () => navigate(`/assets/${s.asset_id}`) },
        ...(canRemove() ? [{ label: 'Supprimer l’envoi', danger: true, disabled: del.disabled, hint: del.hint, action: () => removeSend(s) }] : []),
      ] });
  };

  const sendRow = (s) => {
    const tr = sendRowNode(s);
    tr.addEventListener('contextmenu', (e) => { e.preventDefault(); showSendMenu(s, e.clientX, e.clientY, tr); });
    tr.addEventListener('keydown', (e) => {
      if (e.target !== tr) return;
      if (e.key === 'ContextMenu' || (e.key === 'F10' && e.shiftKey)) {
        e.preventDefault();
        const { x, y } = menuAnchor(tr);
        showSendMenu(s, x, y, tr);
      }
    });
    return tr;
  };

  const sendRowNode = (s) => h('tr', { class: `job-row send-row is-${SEND_STATUS[s.status]}`, tabindex: '0', 'data-send': s.id,
    'aria-label': `Send to de « ${s.asset_title} » vers ${s.storage_name}, ${s.status_label}. Touche Menu ou Maj+F10 pour les actions.`, onfocus: () => { focusedId = s.id; } },
    canPick() ? sendSelection.cell(s.id, `envoi de « ${s.asset_title || s.filename} »`) : null,
    h('td', {}, h('a', { href: `#/assets/${s.asset_id}` }, s.asset_title || 'Média supprimé')),
    h('td', {}, h('strong', {}, s.kind === 'pivot' ? 'Send to · format pivot' : 'Send to'),
      s.mode || s.kind === 'pivot' ? h('div', { class: 'help' }, MODE_LABELS[s.mode || 'pivot']) : null,
      s.forced_from ? h('div', { class: 'help' }, '« Envoyer quand même » après un échec') : null),
    h('td', {}, `${s.storage_name || 'Stockage supprimé'} › `, h('span', { class: 'mono' }, s.path)),
    h('td', {}, h('span', { class: `badge badge-${SEND_STATUS[s.status]}` }, s.status_label)),
    h('td', {}, priorityControl({ value: s.priority, editable: s.can_prioritize, what: `envoi de « ${s.asset_title || s.filename} »`,
      save: (v) => savePriority(api.setSendPriority, s.id, v) })),
    h('td', {}, s.status === 'processing' && s.progress != null
      ? h('div', { class: 'job-progress' }, h('progress', { max: '100', value: String(s.progress), 'aria-label': `Avancement de l’envoi de ${s.filename}` }),
        h('span', {}, `${s.progress} %`)) : null,
      h('div', { class: 'help' }, sendStepText(s))),
    h('td', {}, s.qc ? [h('span', { class: s.qc.conform ? '' : 'field-error' }, qcSummary(s.qc)),
      h('button', { type: 'button', class: 'btn btn-small btn-quiet report-btn', 'data-report': s.id,
        'aria-label': `Télécharger le rapport de conformité de « ${s.asset_title} » (${s.path})`,
        onclick: (e) => downloadReport(s, e.currentTarget) }, icon('download', { size: 14 }), 'Rapport')] : '—'),
    h('td', {}, sendErrorText(s) ? errorNode(sendErrorText(s)) : '—'),
    h('td', {}, h('time', { datetime: s.finished_at || s.started_at || s.created_at, title: formatDate(s.finished_at || s.started_at || s.created_at) },
      formatRelative(s.finished_at || s.started_at || s.created_at))),
    h('td', {}, sendActions(s)));

  const sendActions = (s) => {
    if (!s.can_retry) return '—';
    return h('div', { class: 'send-actions' },
      h('button', { type: 'button', class: 'btn btn-small requires-online', title: 'Refaire la livraison au profil PAD (contrôle complet)',
        onclick: (e) => retrySend(s, e.currentTarget) }, icon('retry', { size: 14 }), 'Relancer'),
      s.kind !== 'pivot' ? (s.can_force_pivot
        ? h('button', { type: 'button', class: 'btn btn-small requires-online', title: `Livrer : ${s.force_pivot_info}`,
          onclick: (e) => forcePivot(s, e.currentTarget) }, icon('send', { size: 14 }), 'Envoyer quand même (format pivot)')
        : null) : null);
  };

  const sendsSection = (sends, err) => h('section', { class: 'sends-jobs', 'aria-labelledby': 'h-sends-jobs' },
    h('h2', { id: 'h-sends-jobs' }, 'Envois vers le playout (Send to)'),
    err ? errorState(err, { onRetry: () => load(), what: 'les envois' })
      : !sends.items.length ? stateBox({ kind: 'empty', title: 'Aucun envoi', message: 'Les envois « Send to » lancés depuis la fiche d’un média apparaissent ici, avec leurs étapes, leur conformité et leurs erreurs.' })
        : [h('ul', { class: 'chips', 'aria-label': 'Envois par état' }, ['processing', 'pending', 'failed', 'done'].map((k) =>
          h('li', {}, h('span', { class: `chip chip-${SEND_STATUS[k]}` }, { processing: 'En cours', pending: 'En attente', failed: 'En échec', done: 'Terminés' }[k],
            h('strong', {}, String(sends.counts[k] || 0)))))),
        canPick() ? h('div', { class: 'actions' }, sendSelection.button) : null,
        h('div', { class: 'table-wrap' }, h('table', {},
          h('caption', {}, `${sends.total} envoi${sends.total > 1 ? 's' : ''}${sends.total > sends.items.length ? ` (les ${sends.items.length} plus utiles affichés : échecs et envois actifs d’abord)` : ''}`),
          h('thead', {}, h('tr', {}, canPick() ? sendSelection.head() : null, ['Média', 'Type', 'Destination', 'État', 'Priorité', 'Étape', 'Conformité', 'Dernière erreur', 'Mis à jour', 'Actions']
            .map((c) => h('th', { scope: 'col' }, c)))),
          h('tbody', {}, sends.items.map(sendRow))))]);

  const statusSel = h('select', { name: 'status', id: 'f-status' },
    [['', 'Tous les états'], ...STATUS_ORDER.map((s) => [s, statusLabel(s)])].map(([v, l]) => h('option', { value: v, selected: v === filters.status }, l)));
  const kindSel = h('select', { name: 'kind', id: 'f-kind' },
    [['', 'Tous les types'], ['thumbnail', 'Vignette'], ['proxy', 'Proxy vidéo'], ['pivot', 'Format pivot'], ['waveform', 'Forme d’onde'], ['send', 'Send to (envoi au playout)']].map(([v, l]) => h('option', { value: v, selected: v === filters.kind }, l)));
  const form = h('form', { class: 'toolbar inline-form', 'aria-label': 'Filtrer les jobs' },
    h('div', { class: 'field' }, h('label', { for: 'f-status' }, 'État'), statusSel),
    h('div', { class: 'field' }, h('label', { for: 'f-kind' }, 'Type'), kindSel),
    h('button', { type: 'submit', class: 'btn' }, 'Filtrer'),
    filters.asset_id ? h('a', { class: 'btn btn-quiet', href: '#/jobs' }, 'Tous les médias') : null);
  form.addEventListener('submit', (e) => {
    e.preventDefault();
    navigate('/jobs', { status: statusSel.value || undefined, kind: kindSel.value || undefined, asset: filters.asset_id || undefined });
  });

  replace(main, pageHeader('Jobs',
    h('p', { class: 'page-sub' }, filters.asset_id ? 'Jobs d’un seul média.' : 'Vignettes, proxys vidéo H.264, formats pivot et envois « Send to » des médias que vous pouvez consulter.')),
    form, msg, results);
  await load();
  return () => { clearTimeout(timer); closeContextMenu({ restoreFocus: false }); };
}
