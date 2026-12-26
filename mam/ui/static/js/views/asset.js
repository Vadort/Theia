// Fiche média : lecteur et, à côté, ses traitements et ses informations techniques ; dessous, des
// onglets : métadonnées, subclips, fichiers, envois, versions, historique.
// Les fichiers passent par l'API (droits revérifiés) avec un jeton média court lié à la session.
import { followPlayback } from '../playback.js';
import { mediaUrl } from '../api.js';
import { icon } from '../icons.js';
import { attachPlayer, formatTimecode, parseFps } from '../player.js';
import { markerTimeline } from '../markers.js';
import { waveformLane } from '../waveform.js';
import { livePanel } from '../livepanel.js';
import { announce, busy, confirmDialog, formMessage, h, loadingState, pageHeader, replace, stateBox, statusBadge } from '../dom.js';
import { idWithCopy } from '../copy.js';
import { KIND_LABELS, formatBytes, formatDate, formatDuration, mediaTypeLabel, statusLabel } from '../format.js';
import { can, canRunWorkflows, folderPath, hasCap, movableTargets } from '../perm.js';
import { folderById, mediaToken } from '../store.js';
import { customMetadataSection } from '../metadata.js';
import { productionSection } from '../fields.js';
import { renameControl, versionsSection } from '../versions.js';
import { filesSection } from '../asset-files.js';
import { archiveControl } from '../archive.js';
import { airSection } from '../air-events.js';
import { historySection } from '../history.js';
import { decisionNode, encoderNode } from '../decision.js';
import { sendSection } from '../send.js';
import { subclipSection } from '../subclips.js';
import { transcriptSection } from '../transcript.js';
import { linkedSection } from '../linked.js';
import { assetMarks } from '../marks.js';
import { projectKind, projectLogo } from '../projectlogo.js';
import { annotationsSection } from '../annotations.js';
import { sendToWorkflow } from '../workflow-send.js';
import { workflowRunsSection } from '../asset-workflows.js';

const EXPECTED = { video: ['thumbnail', 'proxy'], image: ['thumbnail'] };
const ACTIVE = new Set(['pending', 'processing']);
const ALL = ['read', 'upload', 'edit', 'delete', 'admin'];

/** Le traitement est-il encore en cours (indexation ou dérivés) ? */
export function isProcessing(asset) {
  if (ACTIVE.has(asset.status)) return true;
  if (asset.status !== 'indexed') return false;
  const expected = EXPECTED[asset.media_metadata?.detected_kind] || [];
  if (asset.derivatives.some((d) => d.kind === 'pivot' && ACTIVE.has(d.status))) return true;   // pivot en cours
  // Forme d'onde : en cours, ou attendue (proxy prêt, calcul pas encore commencé) : elle s'affiche sans recharger.
  const wave = asset.derivatives.find((d) => d.kind === 'waveform');
  if (wave ? ACTIVE.has(wave.status) : asset.derivatives.some((d) => d.kind === 'proxy' && d.status === 'ready')) return true;
  return expected.some((k) => { const d = asset.derivatives.find((x) => x.kind === k); return !d || ACTIVE.has(d.status); });
}

/** Ligne « Format pivot » : état et actions possibles (sans DOM, testable). Toujours d'après les Paramètres ACTUELS :
 *  un échec devenu sans objet (job retiré de la page Jobs, pivot désactivé ou format changé depuis) n'est plus montré
 *  ni relancé dans l'ancien format ; un pivot prêt dans un ancien format reste téléchargeable, signalé comme tel. */
export function pivotState(asset, settings, canEdit) {
  const found = asset.derivatives.find((x) => x.kind === 'pivot');
  const configured = Boolean(settings) && settings.profile !== 'none';
  const label = (id) => settings?.profiles?.find((p) => p.id === id)?.label || id;
  const target = configured ? label(settings.profile) : null;
  const obsoleteFailure = found && found.status === 'failed' && settings
    && (Boolean(found.removed_at) || !configured || (found.profile && found.profile !== settings.profile));
  const d = obsoleteFailure ? null : found;
  if (!d) {
    return { status: null, text: configured ? 'Pas encore généré' : 'Aucun format pivot configuré',
      action: canEdit && configured && asset.status === 'indexed' ? 'generate' : null, target };
  }
  const old = d.status === 'ready' && settings && d.profile && d.profile !== settings.profile;   // y compris « aucun »
  const outdated = Boolean(old) && configured;
  return { status: d.status, derivative: d, download: d.status === 'ready',
    text: d.status === 'ready' ? (d.uses_original ? `${label(d.profile)} — l’original est déjà au format pivot` : label(d.profile)) : null,
    outdated, note: old ? (configured ? `ancien format ; format actuel : ${target}` : 'ancien format ; aucun format pivot configuré actuellement') : null,
    action: !canEdit ? null : d.status === 'failed' ? 'retry' : outdated ? 'regenerate' : null, target };
}

/** Ce que l'aperçu peut montrer : video (proxy prêt), image (vignette prête), pending, failed ou none. */
export function previewState(asset) {
  const find = (k) => asset.derivatives.find((x) => x.kind === k);
  const ready = (d) => Boolean(d) && d.status === 'ready';
  const thumb = find('thumbnail');
  const proxy = find('proxy');
  if (ready(proxy)) return { mode: 'video', poster: ready(thumb) };
  // Ingest en direct : proxy provisoire (HLS) lisible tant que le proxy définitif n'est pas prêt.
  if (asset.live_proxy) return { mode: 'live', recording: asset.live_proxy.recording_id, growing: asset.live_proxy.status === 'live' };
  if (ACTIVE.has(asset.status)) return { mode: 'pending' };
  if (asset.status === 'failed') return { mode: 'failed' };
  const expected = EXPECTED[asset.media_metadata?.detected_kind] || [];
  if (!expected.length) return { mode: 'none' };
  const failed = expected.filter((k) => find(k)?.status === 'failed');
  if (ready(thumb)) {
    const proxyState = expected.includes('proxy') ? (failed.includes('proxy') ? 'failed' : 'pending') : null;
    return { mode: 'image', proxy: proxyState };
  }
  return { mode: failed.length ? 'failed' : 'pending' };
}

/** L'aperçu peut-il encore changer (traitement ou proxy définitif en cours) ? Fonction pure, testée : sert à
 *  actualiser un lecteur ouvert hors de la fiche (page Ingest) jusqu'à la lecture du proxy définitif. */
export const previewSettles = (st) => st.mode === 'pending' || st.mode === 'live' || (st.mode === 'image' && st.proxy === 'pending');

/** Aperçu d'un média — le même partout (fiche, page Ingest, panneau de la médiathèque) : proxy définitif lu avec le
 *  lecteur de Theia (timecode, raccourcis), proxy provisoire d'un ingest en direct, vignette, ou état expliqué
 *  (en préparation, échec). `opts.scope` / `opts.container` : portée des raccourcis du lecteur ; `opts.markers` : timeline à
 *  marqueurs IN/OUT (fiche média, subclips), exposée sur le nœud renvoyé (`node.markers`). */
export function previewNode(asset, token, tokenError, canEdit, reload, api, opts = {}) {
  const box = (cls, ...children) => h('div', { class: `preview ${cls}` }, ...children);
  const logo = projectLogo(asset.filename, 128);      // projet de montage : repère du logiciel, rien à lire
  if (logo) return box('', logo);
  if (tokenError) {
    return box('', h('p', {}, `Aperçu momentanément indisponible : ${tokenError.message}`),
      h('button', { type: 'button', class: 'btn', onclick: reload }, 'Réessayer'));
  }
  const st = previewState(asset);
  // La commande de relance est là où l'échec est affiché : barre d'actions (indexation) ou ligne « Traitements ».
  const retryHint = !canEdit ? 'Une personne ayant le droit de modification du dossier et le droit « Relancer les traitements » peut le relancer.'
    : asset.status === 'failed' ? 'Utilisez « Relancer le traitement » ci-dessus.' : 'Utilisez « Relancer le proxy » dans « Traitements ».';
  if (st.mode === 'video') {
    const container = box('has-media');
    // Fiche (opts.markers) : barre de contrôle intégrée au lecteur (timeline à marqueurs), sans contrôles natifs.
    const player = h('video', { controls: !opts.markers, preload: 'metadata', playsinline: true, src: mediaUrl(asset.id, 'proxy', token),
      poster: st.poster ? mediaUrl(asset.id, 'thumbnail', token) : null, 'aria-label': `Aperçu vidéo de « ${asset.title} »` },
      'Votre navigateur ne peut pas lire cette vidéo ; téléchargez l’original.');
    const fps = parseFps(asset.media_metadata);
    const markers = opts.markers ? markerTimeline(player, { fps: fps || 25, duration: asset.duration_seconds }) : null;
    const ctl = attachPlayer(player, { fps, scope: opts.scope || 'page', container: opts.container || null,
      duration: asset.duration_seconds, markers });
    // Fiche : forme d'onde (crêtes audio du proxy) juste au-dessus de la barre de lecture, cliquable.
    const waveform = markers ? waveformLane(player, { fps: fps || 25, duration: asset.duration_seconds }) : null;
    if (waveform) markers.node.insertBefore(waveform.node, markers.node.querySelector('.tl-track'));
    player.addEventListener('error', () => {
      container.classList.remove('has-media');
      ctl.bar.remove();
      replace(container, h('p', {}, 'Lecture impossible : l’accès a expiré ou le fichier est indisponible.'),
        h('button', { type: 'button', class: 'btn', onclick: reload }, 'Recharger l’aperçu'));
    });
    container.append(player);
    const wrap = h('div', { class: 'player', 'data-source': 'proxy' }, container, ctl.bar);
    wrap.destroy = () => { waveform?.destroy(); ctl.destroy(); };
    wrap.markers = markers;
    wrap.waveform = waveform;
    return wrap;
  }
  if (st.mode === 'live') {
    // Proxy provisoire d'un ingest en direct (SRT, MXL) : même lecteur (barre, raccourcis), source HLS par MSE.
    const panel = livePanel({ api, recordingId: st.recording, title: asset.title, atLiveEdge: st.growing,
      fps: parseFps(asset.media_metadata), duration: st.growing ? null : asset.duration_seconds,
      scope: opts.scope || 'page', container: opts.container || null });
    const node = h('div', {}, panel.node,
      h('p', { class: 'help' }, st.growing ? 'Ce média est en cours de réception : vous regardez le proxy provisoire, créé au fil du direct.'
        : 'Proxy définitif en préparation : en attendant, le proxy provisoire créé pendant la réception est lisible.'));
    node.destroy = panel.destroy;
    return node;
  }
  if (st.mode === 'image') {
    const note = st.proxy === 'failed' ? `La génération du proxy vidéo a échoué. ${retryHint}`
      : st.proxy === 'pending' ? 'Proxy vidéo en préparation : la lecture sera disponible à la fin du traitement.' : null;
    return h('div', {}, box('has-media', h('img', { src: mediaUrl(asset.id, 'thumbnail', token), alt: `Vignette de « ${asset.title} »` })),
      note ? h('p', { class: 'help', role: 'status' }, note) : null);
  }
  if (st.mode === 'pending') return box('', h('p', {}, 'Aperçu en préparation : cette fiche s’actualise automatiquement.'));
  if (st.mode === 'failed') return box('', h('p', {}, `Aperçu indisponible : le traitement a échoué. ${retryHint}`));
  return box('', h('p', {}, `${mediaTypeLabel(asset.mime_type)} : pas d’aperçu pour ce type de média. Téléchargez l’original.`));
}

export function canRetry(asset) {
  return asset.status === 'failed' || (asset.status === 'indexed' && asset.derivatives.some((d) => d.status === 'failed'));
}

/** Bouton « Relancer le traitement » de la barre d'actions : seulement si l'indexation a échoué. Un job de vignette,
 *  de proxy ou de pivot en échec se relance depuis sa ligne de « Traitements » (une seule commande par action). */
export const showAssetRetry = (asset) => asset.status === 'failed';

/** Onglet atteint au clavier (← → Début Fin), en boucle. Fonction pure (testée) ; null : touche sans effet. */
export function nextTab(ids, current, key) {
  const i = ids.indexOf(current);
  if (key === 'Home') return ids[0];
  if (key === 'End') return ids[ids.length - 1];
  if (key === 'ArrowRight') return ids[(i + 1) % ids.length];
  if (key === 'ArrowLeft') return ids[(i - 1 + ids.length) % ids.length];
  return null;
}

let lastTab = 'meta';                          // onglet gardé d'une fiche à l'autre (même session de travail)

/** Onglets de la fiche : [{ id, label, title, nodes }]. Les panneaux masqués restent en place (saisies conservées). */
function assetTabs(tabs) {
  const ids = tabs.map((t) => t.id);
  const buttons = {};
  const panels = {};
  const select = (id, focus = false) => {
    lastTab = id;
    for (const k of ids) {
      buttons[k].setAttribute('aria-selected', String(k === id));
      buttons[k].tabIndex = k === id ? 0 : -1;
      panels[k].hidden = k !== id;
    }
    if (focus) buttons[id].focus();
  };
  for (const t of tabs) {
    buttons[t.id] = h('button', { type: 'button', role: 'tab', class: 'tab', id: `tab-${t.id}`, 'aria-controls': `panel-${t.id}`, onclick: () => select(t.id) }, t.label);
    panels[t.id] = h('section', { role: 'tabpanel', class: 'tab-panel', id: `panel-${t.id}`, 'aria-labelledby': `tab-${t.id}` },
      h('h2', { id: `h-${t.id}`, class: 'visually-hidden' }, t.title || t.label), t.nodes);
  }
  const list = h('div', { class: 'tabs', role: 'tablist', 'aria-label': 'Détails du média' }, ids.map((k) => buttons[k]));
  list.addEventListener('keydown', (e) => {
    const id = e.ctrlKey || e.altKey || e.metaKey ? null : nextTab(ids, lastTab, e.key);
    if (!id) return;
    e.preventDefault();
    e.stopPropagation();                       // sinon le lecteur avance aussi d'une image
    select(id, true);
  });
  select(ids.includes(lastTab) ? lastTab : ids[0]);
  return h('div', { class: 'asset-tabs' }, list, ids.map((k) => panels[k]));
}

export async function render({ api, state, args, params = {}, main, signal, navigate }) {
  let timer = null;
  let delay = 4000;
  let lastStatus = null;
  let token = null;
  let tokenError = null;
  let preview = { key: null, node: null };   // conservé tant que l'état ne change pas : la vidéo n'est pas relancée
  let custom = { key: null, section: null };  // idem : une saisie en cours survit à l'actualisation automatique
  let production = { key: null, section: null };   // informations de production : même principe
  let rename = { key: null, control: null };   // renommage en cours : conservé lui aussi
  let transcript = null;                // onglet « Transcription », seulement si le média en a une
  let air = null;                              // onglet « Antenne », seulement si le média est passé à l'antenne
  let links = null;                            // fichiers d'un projet de montage
  let files = null;                            // arborescence des fichiers du média
  let history = null;                          // historique des actions (journal d'audit, workflows)
  let versions = null;                         // historique des versions, rechargé quand la version change
  let archive = null;                          // boutons « Archiver » / « Restaurer » et suivi du job
  let sends = null;                            // envois « Send to » (suivi autonome, actualisé tant qu'un envoi est actif)
  let subclips = { key: null, section: null }; // subclips (vidéos) : conservés tant que les droits ne changent pas
  let runs = null;                             // jobs de workflow du média (suivis tant qu'un job est actif)
  let annots = null;                           // marqueurs et pièces jointes posés par les workflows
  const pivotSettings = await api.pivotSettings(signal).catch(() => null);   // libellés et format attendu
  let fieldDefs = null;                                                       // schéma des métadonnées descriptives
  let fieldDefsError = null;
  try { fieldDefs = await api.metadataFields(signal); } catch (err) { fieldDefsError = err; }
  const msg = h('div', { 'aria-live': 'polite' });
  const loadToken = async () => {
    try { token = await mediaToken(api); tokenError = null; } catch (err) { tokenError = err; }
  };

  const schedule = (asset) => {
    clearTimeout(timer);
    if (!isProcessing(asset) || signal.aborted) return;
    timer = setTimeout(async () => {
      if (document.hidden) { schedule(asset); return; }  // pas d'appel inutile si l'onglet est masqué
      if (custom.section?.editing() || production.section?.editing() || subclips.section?.editing() || rename.control?.editing()) { schedule(asset); return; }  // saisie en cours : pas de rafraîchissement (focus)
      try {
        const fresh = await api.asset(args.id, signal);
        await loadToken();
        delay = Math.min(delay * 1.5, 30000);
        draw(fresh);
      } catch (err) {
        if (!signal.aborted && err.kind !== 'unauthorized') {
          formMessage(msg, 'error', `Actualisation interrompue : ${err.message}`);
        }
      }
    }, delay);
  };

  const draw = (asset) => {
    const folder = asset.folder_id ? folderById(asset.folder_id) : null;
    const rights = folder ? folder.rights : (state.me.is_admin ? ALL : []);
    if (lastStatus && lastStatus !== asset.status) announce(`Statut du média : ${statusLabel(asset.status)}.`);
    lastStatus = asset.status;
    const meta = asset.media_metadata || {};

    const actions = [];
    const mayRetry = can(rights, 'edit') && hasCap(state.me, 'jobs.retry');      // l'API exige les deux
    const mayDownload = hasCap(state.me, 'assets.download');
    if (mayRetry && showAssetRetry(asset)) {
      const retry = h('button', { type: 'button', class: 'btn requires-online', onclick: async () => {
        busy(retry, true, 'Relance…');
        try {
          const res = await api.retryAsset(asset.id);
          formMessage(msg, 'ok', `Relance demandée : ${res.queued.map((k) => KIND_LABELS[k] || 'indexation').join(', ')}.`);
          delay = 4000;
          await loadToken();
          draw(await api.asset(asset.id, signal));
        } catch (err) { busy(retry, false); formMessage(msg, 'error', err.message); }
      } }, icon('retry'), 'Relancer le traitement');
      actions.push(retry);
    }
    if (can(rights, 'delete') && hasCap(state.me, 'assets.delete')) {
      const del = h('button', { type: 'button', class: 'btn btn-danger requires-online', onclick: async () => {
        const ok = await confirmDialog({
          title: `Supprimer « ${asset.title} » ?`,
          message: 'Cette action est définitive.',
          consequences: [asset.location ? `Le fichier original reste sur le stockage « ${asset.location.storage_name} » (il n’est jamais supprimé par Theia) ; un prochain scan pourra l’indexer à nouveau.`
            : 'Le fichier original est supprimé du stockage.', 'Tout ce que Theia en a tiré est supprimé : proxy, vignette, forme d’onde, versions, sous-titres, rapports et fichiers écrits à côté de l’original.',
            'Le média disparaît de la recherche pour tous les utilisateurs.', 'La suppression est inscrite au journal d’audit.'],
          confirmLabel: 'Supprimer définitivement' });
        if (!ok) return;
        busy(del, true, 'Suppression…');
        try {
          await api.deleteAsset(asset.id);
          announce(`« ${asset.title} » a été supprimé.`);
          navigate('/library', asset.folder_id ? { folder: asset.folder_id } : {});
        } catch (err) { busy(del, false); formMessage(msg, 'error', err.message); }
      } }, icon('trash'), 'Supprimer');
      actions.push(del);
    }

    // Classement : alternative au glisser-déposer de la bibliothèque (clavier, lecteur d'écran, tactile).
    const targets = can(rights, 'edit') ? movableTargets(asset, state.folders, state.me) : [];
    let moveForm = null;
    if (targets.length) {
      const select = h('select', { id: 'move-target' }, targets.map((f) => h('option', { value: f.id },
        folderPath(state.folders, f.id).map((x) => x.name).join(' › '))));
      const submit = h('button', { type: 'submit', class: 'btn requires-online' }, 'Déplacer');
      moveForm = h('form', { class: 'actions move-form', 'aria-label': 'Classer dans un autre dossier' },
        h('label', { for: 'move-target' }, 'Déplacer vers'), select, submit);
      moveForm.addEventListener('submit', async (e) => {
        e.preventDefault();
        busy(submit, true, 'Déplacement…');
        try {
          await api.moveAsset(asset.id, select.value);
          const target = targets.find((f) => f.id === select.value);
          formMessage(msg, 'ok', `Média classé dans « ${target.name} ».`);
          announce(`Média classé dans ${target.name}.`);
          draw(await api.asset(asset.id, signal));
        } catch (err) { busy(submit, false); formMessage(msg, 'error', `Déplacement impossible : ${err.message}`); }
      });
    }

    const expected = EXPECTED[meta.detected_kind] || [];
    const derivRows = [...expected, ...(meta.detected_kind === 'video' ? ['waveform'] : [])].map((kind) => {
      const d = asset.derivatives.find((x) => x.kind === kind);
      // Relance de ce seul job (vignette ou proxy) ; l'API vérifie le droit de modification.
      const retryOne = d && d.status === 'failed' && mayRetry
        ? h('button', { type: 'button', class: 'btn btn-small requires-online', onclick: async (e) => {
          const btn = e.currentTarget;          // null après le premier await : conservé ici
          busy(btn, true, 'Relance…');
          try {
            await api.retryJob(d.id);
            formMessage(msg, 'ok', `Relance demandée : ${KIND_LABELS[kind].toLowerCase()}.`);
            delay = 4000;
            draw(await api.asset(asset.id, signal));
          } catch (err) { busy(btn, false); formMessage(msg, 'error', err.message); }
        } }, { proxy: 'Relancer le proxy', waveform: 'Relancer la forme d’onde' }[kind] || 'Relancer la vignette') : null;
      const progress = d && d.status === 'processing' && d.progress !== null && d.progress !== undefined
        ? h('span', { class: 'job-progress' }, h('progress', { max: '100', value: String(d.progress), 'aria-label': `Avancement : ${d.progress} %` }), ` ${d.progress} %`) : null;
      return h('li', {}, h('span', {}, h('strong', {}, KIND_LABELS[kind])),
        h('span', {}, d ? statusBadge(d.status) : statusBadge('pending'), progress,
          d && d.status === 'ready' ? ` ${d.format.toUpperCase()}${kind === 'waveform' ? '' : ` · ${d.width ?? '?'}×${d.height ?? '?'}`} · ${formatBytes(d.size_bytes)}` : '',
          !d && kind === 'waveform' ? h('span', { class: 'help' }, ' calculée une fois le proxy prêt') : '',
          d && d.error ? h('span', { class: 'field-error' }, ` ${d.error}`) : '', retryOne ? ' ' : '', retryOne,
          kind === 'proxy' ? encoderNode(d?.encoder) : null));
    });
    // Format pivot (vidéos) : état, format, téléchargement, génération à la demande ou relance.
    let pivotRow = null;
    if (meta.detected_kind === 'video') {
      const pv = pivotState(asset, pivotSettings, mayRetry);
      const d = pv.derivative;
      const act = async (e, fn, ok) => {
        const btn = e.currentTarget;            // null après le premier await : conservé ici
        busy(btn, true, 'Demande…');
        try { await fn(); formMessage(msg, 'ok', ok); delay = 4000; draw(await api.asset(asset.id, signal)); }
        catch (err) { busy(btn, false); formMessage(msg, 'error', err.message); }
      };
      const button = pv.action === 'retry'
        ? h('button', { type: 'button', class: 'btn btn-small requires-online', onclick: (e) => act(e, () => api.retryJob(d.id), 'Relance demandée : format pivot.') }, 'Relancer le pivot')
        : pv.action ? h('button', { type: 'button', class: 'btn btn-small requires-online', onclick: (e) => act(e, () => api.requestPivot(asset.id), `Pivot demandé (${pv.target}).`) },
          pv.action === 'regenerate' ? 'Régénérer au format actuel' : 'Générer le pivot') : null;
      const progress = d && d.status === 'processing' && d.progress !== null && d.progress !== undefined
        ? h('span', { class: 'job-progress' }, h('progress', { max: '100', value: String(d.progress), 'aria-label': `Avancement du pivot : ${d.progress} %` }), ` ${d.progress} %`) : null;
      pivotRow = h('li', {}, h('span', {}, h('strong', {}, KIND_LABELS.pivot)),
        h('span', {}, d ? statusBadge(d.status) : h('span', { class: 'help' }, pv.text), progress,
          d && d.status === 'ready' ? ` ${pv.text}${d.uses_original ? '' : ` · ${formatBytes(d.size_bytes)}`}` : '',
          pv.note ? h('span', { class: 'help' }, ` (${pv.note})`) : '',
          d?.decision ? decisionNode(d.decision) : '',
          encoderNode(d?.encoder),
          d && d.error ? h('span', { class: 'field-error' }, ` ${d.error}`) : '',
          pv.download && mayDownload && token && !tokenError ? [' ', h('a', { href: mediaUrl(asset.id, 'pivot', token), download: '' }, 'Télécharger')] : null,
          button ? ' ' : '', button));
    }
    const key = JSON.stringify([previewState(asset), Boolean(tokenError)]);
    if (key !== preview.key) {
      const reload = async () => { preview.key = null; state.media = null; await loadToken(); draw(await api.asset(asset.id, signal)); };
      preview.node?.destroy?.();                  // lecteur du proxy en direct : arrêt des chargements
      preview = { key, node: previewNode(asset, token, tokenError, mayRetry, reload, api, { markers: meta.detected_kind === 'video' }) };
      subclips.section?.sync();                   // nouveau lecteur : points et subclips reportés sur sa timeline
      annots?.sync();
    }
    // Forme d'onde : chargée dès qu'elle est prête (la fiche est relue tant qu'un traitement est en cours).
    preview.node?.waveform?.update(asset.derivatives.find((d) => d.kind === 'waveform'),
      token && !tokenError ? mediaUrl(asset.id, 'waveform', token) : null);
    const download = mayDownload && token && !tokenError ? h('a', { class: 'btn', href: mediaUrl(asset.id, 'original', token), download: asset.filename,
      title: asset.clip ? `Fichier entier du média d’origine (${formatBytes(asset.size_bytes)}) ; pour l’extrait seul : « Send to » ou un workflow` : `Fichier original tel que déposé (${formatBytes(asset.size_bytes)})` }, icon('download'), 'Télécharger l’original') : null;
    const canEditMeta = can(rights, 'edit');
    const customKey = JSON.stringify([asset.custom_metadata || [], canEditMeta]);
    if (!custom.section || (!custom.section.editing() && custom.key !== customKey)) {
      custom = { key: customKey, section: customMetadataSection({ asset, canEdit: canEditMeta,
        save: (items) => api.setAssetMetadata(asset.id, items),
        onSaved: (fresh) => { custom.key = JSON.stringify([fresh.custom_metadata || [], canEditMeta]); } }) };
    }
    const prodKey = JSON.stringify([asset.fields || {}, canEditMeta]);
    if (fieldDefs && (!production.section || (!production.section.editing() && production.key !== prodKey))) {
      production = { key: prodKey, section: productionSection({ asset, defs: fieldDefs, canEdit: canEditMeta,
        save: (values) => api.setAssetFields(asset.id, values),
        onSaved: (fresh) => { production.key = JSON.stringify([fresh.fields || {}, canEditMeta]); } }) };
    }
    const refresh = async () => { delay = 4000; await loadToken(); draw(await api.asset(asset.id, signal)); };
    const renameKey = JSON.stringify([asset.title, can(rights, 'edit')]);
    if (!rename.control?.editing() && rename.key !== renameKey) {
      rename = { key: renameKey, control: can(rights, 'edit') ? renameControl({ api, asset, onRenamed: async (fresh) => {
        await refresh();
        formMessage(msg, 'ok', `Média renommé « ${fresh.title} ».`);
        main.querySelector('#rename-open')?.focus();
      } }) : null };
    }
    const project = projectKind(asset.filename);        // projet de montage : ni « Send to » ni workflow
    if (!sends && !project) sends = sendSection({ api, asset, signal, fps: parseFps(meta) || 25, onMessage: (kind, text) => formMessage(msg, kind, text) });
    else sends?.update(asset);
    // Subclips (vidéos) : virtuels ; leur « Send to » est celui du média (même dialogue, segment en plus).
    const subKey = JSON.stringify([meta.detected_kind === 'video', can(rights, 'edit'), hasCap(state.me, 'assets.send'), asset.duration_seconds]);
    if (meta.detected_kind === 'video' && !asset.clip && subKey !== subclips.key && !subclips.section?.editing()) {
      subclips.section?.destroy();
      subclips = { key: subKey, section: subclipSection({ api, asset, signal, fps: parseFps(meta) || 25, canEdit: can(rights, 'edit'),
        canSend: hasCap(state.me, 'assets.send'), getMarkers: () => preview.node?.markers || null,
        onSend: (clip) => sends.open(clip),
        onWorkflow: canRunWorkflows(state.me) ? (clip) => sendToWorkflow({ api, asset, subclip: clip, host: msg }) : null }) };
    }
    if (!annots) {
      annots = annotationsSection({ api, asset, signal, fps: parseFps(meta) || 25, canEdit: can(rights, 'edit'),
        getMarkers: () => preview.node?.markers || null, getToken: () => (tokenError ? null : token) });
    }
    if (!versions) versions = versionsSection({ api, asset, token: tokenError || !mayDownload ? null : token });
    else versions.update(asset, tokenError ? null : token);
    const linkRights = { edit: can(rights, 'edit'), upload: can(rights, 'upload') };
    if (links) links.update(asset, linkRights);
    else if (project) links = linkedSection({ api, asset, rights: linkRights, getToken: () => (tokenError || !mayDownload ? null : token), onVersion: refresh });
    if (!files) files = filesSection({ api, asset, getToken: () => (tokenError ? null : token) });
    else files.update(asset);
    if (!history) history = historySection({ api, asset });
    else history.update(asset);
    if (runs) runs.update(asset);
    else if (!project && hasCap(state.me, 'workflows.view')) runs = workflowRunsSection({ api, asset, signal, manage: hasCap(state.me, 'workflows.manage') });
    if (!archive && !project && hasCap(state.me, 'assets.archive') && can(rights, asset.clip ? 'upload' : 'edit')) archive = archiveControl({ api, asset, signal, onChange: refresh });
    else archive?.update(asset);
    const toWorkflow = !project && canRunWorkflows(state.me) ? h('button', { type: 'button', class: 'btn requires-online',
      onclick: () => sendToWorkflow({ api, asset, host: msg, onDone: () => runs?.reload() }) }, icon('flow'), 'Envoyer vers un workflow') : null;
    const video = (meta.streams || []).find((s) => s.codec_type === 'video') || {};
    const audio = (meta.streams || []).find((s) => s.codec_type === 'audio') || {};

    const techInfo = h('dl', { class: 'meta' },
      ...pair('ID', h('span', { class: 'mono asset-code' }, idWithCopy(asset.code))),
      ...pair('Nom du fichier', h('span', { class: 'mono' }, asset.filename)),
      ...pair('Type MIME', asset.mime_type),
      ...pair('Type détecté', meta.detected_kind ? `${meta.detected_kind}${meta.type_mismatch ? ' (différent du type déclaré)' : ''}` : '—'),
      ...pair('Taille', formatBytes(asset.size_bytes)),
      ...pair('Durée', asset.duration_seconds ? `${formatDuration(asset.duration_seconds)} (${formatTimecode(asset.duration_seconds, parseFps(meta) || 25)})` : '—'),
      ...pair('Image', video.width ? `${video.width} × ${video.height}${parseFps(meta) ? ` · ${String(parseFps(meta)).replace('.', ',')} i/s` : ''}${video.field_order && !['progressive', 'unknown'].includes(video.field_order) ? ' · entrelacé' : ''}` : '—'),
      ...pair('Codec vidéo', video.codec_name ? `${video.codec_name}${video.profile ? ` (${video.profile})` : ''}${video.pix_fmt ? ` · ${video.pix_fmt}` : ''}` : '—'),
      ...pair('Codec audio', audio.codec_name ? `${audio.codec_name}${audio.channels ? `, ${audio.channels} ${audio.channels > 1 ? 'canaux' : 'canal'}` : ''}${audio.sample_rate ? ` · ${Number(audio.sample_rate) / 1000} kHz` : ''}` : '—'),
      ...pair('Conteneur', meta.format_name || '—'),
      ...pair('Dossier', folder ? folderPath(state.folders, folder.id).map((f) => f.name).join(' › ') : '—'),
      ...pair('Déposé le', formatDate(asset.created_at)),
      ...pair('Identifiant', h('span', { class: 'mono' }, asset.id)));
    const toolbar = download || moveForm || actions.length || sends || toWorkflow || archive
      ? h('div', { class: 'toolbar', role: 'group', 'aria-label': 'Actions sur le média' }, download, sends?.button || null, toWorkflow, archive?.button || null, moveForm ? h('span', { class: 'toolbar-sep', 'aria-hidden': 'true' }) : null,
        moveForm, annots?.reportButton || null, h('span', { class: 'spacer' }), actions) : null;

    // Fiche d'un projet de montage : ses fichiers d'abord.
    const tabs = assetTabs([
      links ? { id: 'links', label: 'Projet', title: 'Fichiers du projet', nodes: h('div', { class: 'card' }, links.node) } : null,
      { id: 'meta', label: 'Métadonnées', nodes: h('div', { class: 'meta-cards' },
        h('div', { class: 'card' }, production.section ? production.section.node
          : h('p', { class: 'field-error', role: 'alert' }, `Informations de production indisponibles : ${fieldDefsError?.message || 'schéma des champs non chargé'}.`)),
        h('div', { class: 'card' }, custom.section.node)) },
      subclips.section ? { id: 'subclips', label: 'Subclips et marqueurs', nodes: [h('div', { class: 'card' }, subclips.section.node), annots.node] } : null,
      transcript ? { id: 'transcript', label: 'Transcription', nodes: h('div', { class: 'card' }, transcript.node) } : null,
      { id: 'files', label: 'Fichiers', title: 'Fichiers du média', nodes: [h('div', { class: 'card' }, files.node), subclips.section ? null : annots.node] },
      sends ? { id: 'sends', label: 'Envois (Send to)', nodes: h('div', { class: 'card' }, sends.node) } : null,
      runs ? { id: 'workflows', label: runs.label, title: 'Workflows du média', nodes: h('div', { class: 'card' }, runs.node) } : null,
      air ? { id: 'air', label: 'Antenne', title: 'Passages à l’antenne', nodes: h('div', { class: 'card' }, air) } : null,
      { id: 'versions', label: 'Versions', title: `Versions (actuelle : v${asset.file_version || 1})`, nodes: h('div', { class: 'card' }, versions.node) },
      { id: 'history', label: 'Historique', nodes: h('div', { class: 'card' }, history.node) },
    ].filter(Boolean));
    const focusedTab = document.activeElement?.getAttribute('role') === 'tab' ? document.activeElement.id : null;

    replace(main,
      h('nav', { class: 'breadcrumb', 'aria-label': 'Fil d’Ariane' }, h('ol', {},
        h('li', {}, h('a', { href: '#/library' }, 'Médias')),
        folder ? folderPath(state.folders, folder.id).map((f) => h('li', {}, h('a', { href: `#/library?folder=${f.id}` }, f.name))) : null,
        h('li', {}, h('span', { 'aria-current': 'page' }, asset.title)))),
      pageHeader(asset.title, rename.control ? rename.control.node : null, statusBadge(asset.status),
        asset.location?.missing_since ? h('span', { class: 'badge badge-error', title: `Fichier absent de « ${asset.location.storage_name} » depuis le scan du ${formatDate(asset.location.missing_since)}` }, 'Haute résolution manquante') : null,
        assetMarks(asset),
        h('p', { class: 'page-sub' }, [mediaTypeLabel(asset.mime_type), asset.duration_seconds ? formatDuration(asset.duration_seconds) : null,
          video.width ? `${video.width}×${video.height}` : null, formatBytes(asset.size_bytes)].filter(Boolean).join(' · '),
        !can(rights, 'edit') && !can(rights, 'delete') ? ' · lecture seule' : '')),
      asset.clip ? h('a', { class: 'origin-link', href: `#/assets/${asset.clip.parent_id}?t=${asset.clip.tc_in}`, title: 'Ouvre le média d’origine au début de l’extrait' },
        h('span', { class: 'origin-arrow' }, icon('back', { size: 20 })),
        h('span', {}, h('strong', {}, 'Retour au média d’origine'),
          h('span', { class: 'origin-detail' }, h('span', {}, 'Extrait'), h('span', { class: 'mono' }, ` ${formatTimecode(asset.clip.tc_in, parseFps(meta) || 25)} → ${formatTimecode(asset.clip.tc_out, parseFps(meta) || 25)}`),
            ' · ', h('span', {}, 'original partagé, jamais recopié')))) : null,
      toolbar,
      msg,
      archive?.node || null,
      !can(rights, 'edit') && !can(rights, 'delete') ? h('p', { class: 'help' }, 'Vous consultez ce média en lecture seule.') : null,
      asset.location?.missing_since ? stateBox({ kind: 'error', title: 'Fichier absent du stockage',
        message: `Le fichier « ${asset.location.path} » n’a pas été trouvé sur « ${asset.location.storage_name} » lors du scan du ${formatDate(asset.location.missing_since)} (déplacé, renommé ou supprimé hors de Theia). L’aperçu existant reste consultable ; le média n’est pas supprimé.` }) : null,
      asset.archive?.kind === 'remote' ? stateBox({ kind: 'info', title: 'Original archivé',
        message: `L’original est archivé sur « ${asset.archive.target} » (${asset.archive.path}) depuis le ${formatDate(asset.archive.at)}. L’aperçu et les métadonnées restent consultables. ${asset.clip ? '« Restaurer l’extrait » ne rapatrie que ce passage.' : 'Pour télécharger ou traiter l’original, restaurez-le.'}` }) : null,
      h('div', { class: 'asset-layout' },
        h('section', { 'aria-labelledby': 'h-preview' }, h('h2', { id: 'h-preview', class: 'visually-hidden' }, 'Aperçu'), preview.node),
        h('div', {},
          h('section', { class: 'card', 'aria-labelledby': 'h-proc' }, h('h2', { id: 'h-proc' }, 'Traitements'),
            h('ul', { class: 'steps' },
              h('li', {}, h('strong', {}, 'Indexation (métadonnées)'),
                h('span', {}, statusBadge(asset.status), asset.error ? h('span', { class: 'field-error' }, ` ${asset.error}`) : '')),
              derivRows, pivotRow),
            asset.status === 'indexed' && !expected.length ? h('p', { class: 'help' }, 'Aucun dérivé n’est produit pour ce type de média.') : null,
            isProcessing(asset) ? h('p', { class: 'help', role: 'status' }, 'Traitement en cours : cette fiche s’actualise automatiquement.') : null,
            h('p', { class: 'help' }, `Dernière mise à jour : ${formatDate(asset.updated_at)}. `,
              asset.derivatives.length ? h('a', { href: `#/jobs?asset=${asset.id}` }, 'Voir ses jobs') : null)),
          h('section', { class: 'card', 'aria-labelledby': 'h-tech' }, h('h2', { id: 'h-tech' }, 'Informations techniques'), techInfo))),
      tabs);
    if (focusedTab) document.getElementById(focusedTab)?.focus();
    schedule(asset);
  };

  replace(main, loadingState('Chargement du média…'));
  const [first, spoken, aired] = await Promise.all([api.asset(args.id, signal), loadToken().then(() => api.transcript(args.id, signal).catch(() => null)),
    api.assetAirEvents(args.id, signal).catch(() => null)]);
  air = airSection(aired);
  if (spoken?.segments?.length) transcript = transcriptSection({ data: spoken, getVideo: () => preview.node?.querySelector?.('video') || null });
  draw(first);
  api.recordView(args.id).catch(() => {});
  const resume = followPlayback({ getVideo: () => preview.node?.querySelector?.('video') || null, startAt: Number(params.t) || 0,
    save: (position) => api.recordView(args.id, position).catch(() => {}) });
  const onVisible = () => { if (!document.hidden) delay = 4000; };
  document.addEventListener('visibilitychange', onVisible);
  return () => { resume.stop(); clearTimeout(timer); preview.node?.destroy?.(); sends?.destroy(); links?.destroy(); transcript?.destroy(); subclips.section?.destroy(); document.removeEventListener('visibilitychange', onVisible); };
}

const pair = (label, value) => [h('dt', {}, label), h('dd', {}, value ?? '—')];
