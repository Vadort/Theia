// Fiche média : aperçu (si disponible), statut de traitement, dérivés, métadonnées, actions permises.
import { announce, busy, confirmDialog, formMessage, h, loadingState, missingApi, pageHeader, replace, statusBadge } from '../dom.js';
import { KIND_LABELS, formatBytes, formatDate, formatDuration, mediaTypeLabel, statusLabel } from '../format.js';
import { can, folderPath } from '../perm.js';
import { folderById } from '../store.js';

const EXPECTED = { video: ['thumbnail', 'proxy'], image: ['thumbnail'] };
const ACTIVE = new Set(['pending', 'processing']);
const ALL = ['read', 'upload', 'edit', 'delete', 'admin'];

/** Le traitement est-il encore en cours (indexation ou dérivés) ? */
export function isProcessing(asset) {
  if (ACTIVE.has(asset.status)) return true;
  if (asset.status !== 'indexed') return false;
  const expected = EXPECTED[asset.media_metadata?.detected_kind] || [];
  return expected.some((k) => { const d = asset.derivatives.find((x) => x.kind === k); return !d || ACTIVE.has(d.status); });
}

export function canRetry(asset) {
  return asset.status === 'failed' || (asset.status === 'indexed' && asset.derivatives.some((d) => d.status === 'failed'));
}

export async function render({ api, state, args, main, signal, navigate }) {
  let timer = null;
  let delay = 4000;
  let lastStatus = null;
  const msg = h('div', { 'aria-live': 'polite' });

  const schedule = (asset) => {
    clearTimeout(timer);
    if (!isProcessing(asset) || signal.aborted) return;
    timer = setTimeout(async () => {
      if (document.hidden) { schedule(asset); return; }  // pas d'appel inutile si l'onglet est masqué
      try {
        const fresh = await api.asset(args.id, signal);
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
    if (can(rights, 'edit') && canRetry(asset)) {
      const retry = h('button', { type: 'button', class: 'btn requires-online', onclick: async () => {
        busy(retry, true, 'Relance…');
        try {
          const res = await api.retryAsset(asset.id);
          formMessage(msg, 'ok', `Relance demandée : ${res.queued.map((k) => KIND_LABELS[k] || 'indexation').join(', ')}.`);
          delay = 4000;
          draw(await api.asset(asset.id, signal));
        } catch (err) { busy(retry, false); formMessage(msg, 'error', err.message); }
      } }, 'Relancer le traitement');
      actions.push(retry);
    }
    if (can(rights, 'delete')) {
      const del = h('button', { type: 'button', class: 'btn btn-danger requires-online', onclick: async () => {
        const ok = await confirmDialog({
          title: `Supprimer « ${asset.title} » ?`,
          message: 'Cette action est définitive.',
          consequences: ['Le fichier original est supprimé du stockage.', 'La vignette et le proxy sont supprimés.',
            'Le média disparaît de la recherche pour tous les utilisateurs.', 'La suppression est inscrite au journal d’audit.'],
          confirmLabel: 'Supprimer définitivement' });
        if (!ok) return;
        busy(del, true, 'Suppression…');
        try {
          await api.deleteAsset(asset.id);
          announce(`« ${asset.title} » a été supprimé.`);
          navigate('/library', asset.folder_id ? { folder: asset.folder_id } : {});
        } catch (err) { busy(del, false); formMessage(msg, 'error', err.message); }
      } }, 'Supprimer');
      actions.push(del);
    }

    const expected = EXPECTED[meta.detected_kind] || [];
    const derivRows = expected.map((kind) => {
      const d = asset.derivatives.find((x) => x.kind === kind);
      return h('li', {}, h('span', {}, h('strong', {}, KIND_LABELS[kind])),
        h('span', {}, d ? statusBadge(d.status) : statusBadge('pending'),
          d && d.status === 'ready' ? ` ${d.format.toUpperCase()} · ${d.width ?? '?'}×${d.height ?? '?'} · ${formatBytes(d.size_bytes)}` : '',
          d && d.error ? h('span', { class: 'field-error' }, ` ${d.error}`) : ''));
    });
    const video = (meta.streams || []).find((s) => s.codec_type === 'video') || {};
    const audio = (meta.streams || []).find((s) => s.codec_type === 'audio') || {};

    replace(main, 
      h('nav', { class: 'breadcrumb', 'aria-label': 'Fil d’Ariane' }, h('ol', {},
        h('li', {}, h('a', { href: '#/library' }, 'Bibliothèque')),
        folder ? folderPath(state.folders, folder.id).map((f) => h('li', {}, h('a', { href: `#/library?folder=${f.id}` }, f.name))) : null,
        h('li', {}, h('span', { 'aria-current': 'page' }, asset.title)))),
      pageHeader(asset.title, h('div', { class: 'actions' }, statusBadge(asset.status), actions)),
      msg,
      !can(rights, 'edit') && !can(rights, 'delete') ? h('p', { class: 'help' }, 'Vous consultez ce média en lecture seule.') : null,
      h('div', { class: 'two-cols' },
        h('section', { 'aria-labelledby': 'h-preview' }, h('h2', { id: 'h-preview' }, 'Aperçu'),
          h('div', { class: 'preview' }, h('p', {}, mediaTypeLabel(asset.mime_type), h('br', {}),
            'Aperçu non disponible : l’API ne fournit pas encore l’accès à la vignette, au proxy ni à l’original.'))),
        h('section', { 'aria-labelledby': 'h-proc' }, h('h2', { id: 'h-proc' }, 'Traitements'),
          h('ul', { class: 'steps' },
            h('li', {}, h('strong', {}, 'Indexation (métadonnées)'),
              h('span', {}, statusBadge(asset.status), asset.error ? h('span', { class: 'field-error' }, ` ${asset.error}`) : '')),
            derivRows),
          asset.status === 'indexed' && !expected.length ? h('p', { class: 'help' }, 'Aucun dérivé n’est produit pour ce type de média.') : null,
          isProcessing(asset) ? h('p', { class: 'help', role: 'status' }, 'Traitement en cours : cette fiche s’actualise automatiquement.') : null,
          h('p', { class: 'help' }, `Dernière mise à jour : ${formatDate(asset.updated_at)}.`))),
      h('section', { 'aria-labelledby': 'h-meta' }, h('h2', { id: 'h-meta' }, 'Métadonnées'),
        h('div', { class: 'card' }, h('dl', { class: 'meta' },
          ...pair('Nom du fichier', asset.filename),
          ...pair('Type MIME', asset.mime_type),
          ...pair('Type détecté', meta.detected_kind ? `${meta.detected_kind}${meta.type_mismatch ? ' (différent du type déclaré)' : ''}` : '—'),
          ...pair('Taille', formatBytes(asset.size_bytes)),
          ...pair('Durée', formatDuration(asset.duration_seconds)),
          ...pair('Dimensions', video.width ? `${video.width} × ${video.height}` : '—'),
          ...pair('Codec vidéo', video.codec_name || '—'),
          ...pair('Codec audio', audio.codec_name ? `${audio.codec_name}${audio.channels ? `, ${audio.channels} ${audio.channels > 1 ? 'canaux' : 'canal'}` : ''}` : '—'),
          ...pair('Conteneur', meta.format_name || '—'),
          ...pair('Dossier', folder ? folderPath(state.folders, folder.id).map((f) => f.name).join(' › ') : '—'),
          ...pair('Déposé le', formatDate(asset.created_at)),
          ...pair('Identifiant', h('span', { class: 'mono' }, asset.id))))),
      h('section', { 'aria-labelledby': 'h-versions' }, h('h2', { id: 'h-versions' }, 'Versions'),
        missingApi('Historique des versions', 'l’API ne conserve pas encore les versions successives d’un média.'),
        can(rights, 'edit') ? missingApi('Modification des métadonnées', 'aucune route ne permet encore de modifier le titre ou les informations d’un média.') : null));
    schedule(asset);
  };

  replace(main, loadingState('Chargement du média…'));
  draw(await api.asset(args.id, signal));
  const onVisible = () => { if (!document.hidden) delay = 4000; };
  document.addEventListener('visibilitychange', onVisible);
  return () => { clearTimeout(timer); document.removeEventListener('visibilitychange', onVisible); };
}

const pair = (label, value) => [h('dt', {}, label), h('dd', {}, value ?? '—')];
