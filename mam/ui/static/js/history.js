// Fiche média : section « Historique » — qui a fait quoi sur le média (dépôt, renommage, déplacement, métadonnées,
// relance ou régénération d'un dérivé, Send to, subclips, téléchargement, workflows lancés ou déclenchés).
// Source : GET /assets/{id}/history (journal d'audit et jobs de workflow du média ; droit « Lecture seule »).
import { h, replace } from './dom.js';
import { formatDate, KIND_LABELS } from './format.js';
import { priorityLabel } from './priority.js';

const kind = (d) => KIND_LABELS[d.kind] || d.kind || 'dérivé';

const RUN_STATUS = {
  pending: ['badge-pending', 'en attente'], running: ['badge-processing', 'en cours'],
  succeeded: ['badge-ready', 'réussi'], failed: ['badge-failed', 'en échec'], cancelled: ['badge-pending', 'abandonné'],
};

/** Libellé de l'action et précision éventuelle (phrases complètes : traduites telles quelles). */
export function describe(item) {
  const d = item.details || {};
  switch (item.action) {
    case 'asset_uploaded': return ['Média déposé', d.agent ? `Poste d’ingest : ${d.agent}` : null];
    case 'asset_renamed': return [`Renommé en « ${d.new_title} »`, d.old_title ? `Ancien titre : « ${d.old_title} »` : null];
    case 'asset_moved': return [d.to_folder_name ? `Déplacé vers le dossier « ${d.to_folder_name} »` : 'Déplacé vers un autre dossier',
      d.from_folder_name ? `Depuis « ${d.from_folder_name} »` : null];
    case 'asset_metadata_updated': return ['Métadonnées personnalisées modifiées'];
    case 'asset_fields_updated': return ['Informations de production modifiées',
      d.keys?.length ? `Champs renseignés : ${d.keys.join(', ')}` : null];
    case 'asset_version_added': return [`Nouvelle version du fichier déposée (v${d.version})`];
    case 'asset_retried': return ['Traitement relancé après un échec'];
    case 'asset_pivot_requested': return ['Format pivot demandé', d.profile ? `Profil : ${d.profile}` : null];
    case 'asset_downloaded': return ['Original téléchargé'];
    case 'job_priority_changed': return [`Priorité : ${priorityLabel(d.priority)}`, d.kind ? kind(d) : null];
    case 'job_retried': return [`Job relancé : ${kind(d)}`];
    case 'job_deleted': return [d.cancelled ? `Job annulé : ${kind(d)}` : `Job retiré de la liste : ${kind(d)}`];
    case 'derivative_regenerated': return [`Génération relancée : ${kind(d)}`];
    case 'asset_send_requested': return [d.storage ? `Send to vers « ${d.storage} »` : 'Send to demandé',
      d.overwrite ? 'Remplacement du fichier existant' : null];
    case 'asset_send_retried': return ['Send to relancé'];
    case 'asset_send_forced_pivot': return [d.storage ? `Send to forcé au format pivot vers « ${d.storage} »` : 'Send to forcé au format pivot'];
    case 'send_deleted': return ['Envoi retiré de la liste', d.send_filename ? `Fichier : ${d.send_filename}` : null];
    case 'asset_linked': return ['Projet rattaché'];
    case 'asset_lut_added': return ['LUT ajoutée', d.attachment ? `Fichier : ${d.attachment}` : null];
    case 'asset_unlinked': return ['Lien retiré'];
    case 'subclip_created': return ['Subclip créé'];
    case 'subclip_updated': return ['Subclip modifié'];
    case 'subclip_deleted': return ['Subclip supprimé'];
    case 'asset_markers_cleared': return ['Marqueurs effacés'];
    case 'asset_attachment_deleted': return ['Pièce jointe supprimée', d.attachment ? `Fichier : ${d.attachment}` : null];
    case 'workflow_report_downloaded': return ['Rapport de workflow téléchargé'];
    case 'workflow_run': return [d.manual ? `Workflow « ${d.workflow} » lancé` : `Workflow « ${d.workflow} » déclenché automatiquement`,
      d.subclip ? `Sur le subclip « ${d.subclip} »` : null];
    default: return [item.action];
  }
}

/** Auteur affiché : compte, « Automatique » (déclencheur de workflow) ou « Compte supprimé ». */
export function author(item) {
  if (item.user) return item.via_token ? `${item.user.username} (token d’API)` : item.user.username;
  if (item.action === 'workflow_run' && !item.details?.manual) return 'Automatique';
  return 'Compte supprimé';
}

export function historySection({ api, asset }) {
  const node = h('div', { class: 'asset-history' });
  let items = [];
  let next = null;
  let loadedAt = null;
  let loading = false;

  async function load({ more = false } = {}) {
    if (loading) return;
    loading = true;
    try {
      const data = await api.assetHistory(asset.id, more ? next : null);
      items = more ? items.concat(data.items) : data.items;
      next = data.next_before;
      render();
    } catch (err) {
      replace(node, h('p', { class: 'form-msg form-msg-error', role: 'alert' }, `Historique indisponible : ${err.message}`),
        h('button', { type: 'button', class: 'btn btn-small', onclick: () => load() }, 'Réessayer'));
    } finally {
      loading = false;
    }
  }

  function row(item) {
    const [label, extra] = describe(item);
    const st = item.action === 'workflow_run' ? RUN_STATUS[item.details?.status] : null;
    return h('tr', {},
      h('td', { class: 'nowrap' }, formatDate(item.at)),
      h('td', {}, item.action === 'workflow_run' && item.details?.workflow_id
        ? h('a', { href: `#/workflows?id=${encodeURIComponent(item.details.workflow_id)}` }, label) : label,
        st ? [' ', h('span', { class: `badge ${st[0]}` }, st[1])] : null,
        extra ? h('div', { class: 'muted' }, extra) : null),
      h('td', {}, author(item)));
  }

  function render() {
    replace(node, items.length
      ? h('div', { class: 'table-wrap' }, h('table', {},
        h('caption', { class: 'visually-hidden' }, 'Historique des actions sur ce média, la plus récente d’abord'),
        h('thead', {}, h('tr', {}, ['Date', 'Action', 'Utilisateur'].map((c) => h('th', { scope: 'col' }, c)))),
        h('tbody', {}, items.map(row))))
      : h('p', { class: 'help' }, 'Aucune action enregistrée sur ce média.'),
    h('div', { class: 'actions' },
      next ? h('button', { type: 'button', class: 'btn btn-small', onclick: () => load({ more: true }) }, 'Afficher plus') : null,
      h('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: () => load() }, 'Actualiser')));
  }

  load();
  loadedAt = asset.updated_at;
  return {
    node,
    /** Fiche rafraîchie : l'historique est relu si le média a changé (sans perdre les pages déjà chargées sinon). */
    update(fresh) {
      asset = fresh;
      if (fresh.updated_at !== loadedAt) { loadedAt = fresh.updated_at; load(); }
    },
  };
}
