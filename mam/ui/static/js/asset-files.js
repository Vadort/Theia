// Fiche média : section « Fichiers du média » — l'original (fichier noble) et, en arborescence, tout ce que Theia en a
// tiré : proxy, forme d'onde, vignette, format pivot, sous-titres, rapports, versions… avec l'emplacement de chacun.
// Source : GET /assets/{id}/files (droit « Lecture seule »).
import { attachmentUrl } from './api.js';
import { h, replace } from './dom.js';
import { formatBytes, formatDate, KIND_LABELS } from './format.js';
import { icon } from './icons.js';

const SUBTITLES = /\.(srt|vtt|ass|ttml)$/i;
const STATUS = {
  pending: ['badge-pending', 'en attente'], processing: ['badge-processing', 'en cours'], failed: ['badge-failed', 'en échec'],
  missing: ['badge-failed', 'absent du stockage'], archived: ['badge-pending', 'archivé'],
  original: ['badge-ready', 'l’original convient, aucun fichier de plus'],
};

/** Nature du fichier, en clair. */
export function fileLabel(f) {
  if (f.kind === 'original') return 'Fichier original';
  if (KIND_LABELS[f.kind]) return KIND_LABELS[f.kind];
  if (f.kind === 'version') return 'Version précédente';
  if (SUBTITLES.test(f.name)) return 'Sous-titres';
  if (f.kind === 'companion') return 'Fichier à côté de l’original';
  if (f.kind === 'attachment') return 'Pièce jointe';
  return 'Fichier produit par un workflow';
}

/** Liste à plat ({id, parent}) → arbre ; un parent inconnu ou en boucle est rattaché à la racine. */
export function fileTree(files) {
  const root = files.find((f) => !f.parent);
  if (!root) return null;
  const nodes = new Map(files.map((f) => [f.id, { ...f, children: [] }]));
  const top = nodes.get(root.id);
  for (const f of files) {
    if (f.id === root.id) continue;
    const parent = f.parent !== f.id && nodes.get(f.parent);
    (parent || top).children.push(nodes.get(f.id));
  }
  return top;
}

export function filesSection({ api, asset, getToken = () => null }) {
  const node = h('div', { class: 'asset-files' });
  let loadedAt = asset.updated_at;
  let loading = false;

  function item(f) {
    const st = STATUS[f.status];
    // Original sur un partage : protocole en plus (SMB, NFS).
    const place = f.kind === 'original' && asset.location ? `${(asset.location.protocol || '').toUpperCase()} « ${f.storage} »` : f.storage;
    const token = f.attachment_id ? getToken() : null;
    return h('li', {},
      h('div', { class: `file-node${f.kind === 'original' ? ' is-original' : ''}` },
        h('div', { class: 'file-head' },
          f.kind === 'original' ? null : h('span', { class: 'file-arrow', 'aria-hidden': 'true' }, icon('child', { size: 18 })),
          h('strong', {}, fileLabel(f)),
          token ? h('a', { href: attachmentUrl(f.attachment_id, token), download: f.name }, f.name) : h('span', { class: 'muted' }, f.name),
          st ? h('span', { class: `badge ${st[0]}` }, st[1]) : null,
          f.size_bytes ? h('span', { class: 'file-size' }, formatBytes(f.size_bytes)) : null),
        f.path ? h('div', { class: 'file-path' }, place ? `${place} › ` : null, h('span', {}, f.path)) : null,
        f.source ? h('div', { class: 'file-path' }, f.source, f.created_at ? ` · ${formatDate(f.created_at)}` : null) : null),
      f.children.length ? h('ul', {}, f.children.map(item)) : null);
  }

  async function load() {
    if (loading) return;
    loading = true;
    try {
      const top = fileTree(await api.assetFiles(asset.id));
      replace(node, top ? h('ul', { class: 'file-tree', 'aria-label': 'Fichiers du média' }, item(top)) : null,
        h('div', { class: 'actions' }, h('button', { type: 'button', class: 'btn btn-small btn-quiet', onclick: load }, 'Actualiser')));
    } catch (err) {
      replace(node, h('p', { class: 'form-msg form-msg-error', role: 'alert' }, `Fichiers indisponibles : ${err.message}`),
        h('button', { type: 'button', class: 'btn btn-small', onclick: load }, 'Réessayer'));
    } finally {
      loading = false;
    }
  }

  load();
  return {
    node,
    update(fresh) {
      asset = fresh;
      if (fresh.updated_at !== loadedAt) { loadedAt = fresh.updated_at; load(); }
    },
  };
}
