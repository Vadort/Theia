// Fiche média : renommage (titre) et versions successives du fichier original.
// Droits revérifiés par l'API (modification : droit « Modification » ; consultation : « Lecture seule »).
import { mediaUrl } from './api.js';
import { announce, busy, h, markInvalid, replace } from './dom.js';
import { formatBytes, formatDate } from './format.js';
import { icon } from './icons.js';

export const TITLE_MAX = 255;

/** Titre normalisé (espaces multiples réduits) ou message d'erreur, mêmes règles que l'API. */
export function checkTitle(raw) {
  const title = (raw || '').split(/\s+/).filter(Boolean).join(' ');
  if (!title) return { error: 'Saisissez un titre.' };
  if (title.length > TITLE_MAX) return { error: `Le titre dépasse ${TITLE_MAX} caractères.` };
  return { title };
}

/** Bouton « Renommer » et formulaire en place, à côté du titre de la fiche. */
export function renameControl({ api, asset, onRenamed }) {
  const host = h('div', { class: 'rename' });
  const msg = h('div', { 'aria-live': 'polite' });
  let editing = false;
  const show = () => {
    editing = false;
    replace(host, h('button', { type: 'button', class: 'btn btn-small requires-online', id: 'rename-open', onclick: edit },
      icon('edit', { size: 15 }), 'Renommer'), msg);
  };
  function edit() {
    editing = true;
    const input = h('input', { type: 'text', id: 'rename-title', value: asset.title, maxlength: String(TITLE_MAX), required: true,
      'aria-label': 'Nouveau titre' });
    const save = h('button', { type: 'submit', class: 'btn btn-primary btn-small requires-online' }, 'Enregistrer');
    const form = h('form', { class: 'rename-form', 'aria-label': 'Renommer le média' }, input, save,
      h('button', { type: 'button', class: 'btn btn-small', onclick: () => { show(); host.querySelector('#rename-open')?.focus(); } }, 'Annuler'));
    form.addEventListener('keydown', (e) => { if (e.key === 'Escape') { e.preventDefault(); show(); host.querySelector('#rename-open')?.focus(); } });
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const { title, error } = checkTitle(input.value);
      if (error) { markInvalid(input, error); input.focus(); return; }
      if (title === asset.title) { show(); return; }
      busy(save, true, 'Enregistrement…');
      try {
        const fresh = await api.renameAsset(asset.id, title);
        asset = { ...asset, title: fresh.title };
        show();
        announce(`Média renommé ${fresh.title}.`);
        onRenamed(fresh);
      } catch (err) {
        busy(save, false);
        markInvalid(input, err.fields?.title || err.message);
      }
    });
    replace(host, form, msg);
    input.focus();
    input.select();
  }
  show();
  return { node: host, editing: () => editing };
}

/** Section « Versions » : historique et téléchargement des versions du fichier original (dépôt d'une nouvelle
 * version : API `POST /assets/{id}/versions`, plus dans l'interface). */
export function versionsSection({ api, asset, token }) {
  const node = h('div', { class: 'versions' });
  let loadedFor = null;

  async function load(force = false) {
    if (!force && loadedFor === asset.file_version) return;
    loadedFor = asset.file_version;
    let data;
    try { data = await api.assetVersions(asset.id); } catch (err) {
      replace(node, h('p', { class: 'form-msg form-msg-error', role: 'alert' }, `Historique indisponible : ${err.message}`),
        h('button', { type: 'button', class: 'btn btn-small', onclick: () => load(true) }, 'Réessayer'));
      return;
    }
    render(data);
  }

  function render(data) {
    const rows = data.items.map((v) => h('tr', { class: v.current ? 'is-current' : null },
      h('td', {}, h('strong', {}, `v${v.number}`), v.current ? [' ', h('span', { class: 'badge badge-ready' }, 'actuelle')] : null),
      h('td', {}, h('span', { class: 'mono' }, v.filename), h('div', { class: 'muted' }, v.mime_type)),
      h('td', { class: 'num' }, formatBytes(v.size_bytes)),
      h('td', {}, formatDate(v.created_at), v.created_by ? h('div', { class: 'muted' }, v.created_by) : null),
      h('td', {}, v.comment || '—'),
      // Version actuelle : même fichier que « Télécharger l'original » (barre d'actions), pas de second bouton.
      h('td', {}, v.current ? h('span', { class: 'help' }, 'Bouton « Télécharger l’original »')
        : token ? h('a', { href: mediaUrl(asset.id, `versions/${v.number}/original`, token), download: v.filename,
          'aria-label': `Télécharger la version ${v.number} (${v.filename})` }, icon('download', { size: 15 }), ' Télécharger') : '—')));
    replace(node,
      h('div', { class: 'table-wrap' }, h('table', {},
        h('caption', {}, data.items.length > 1 ? `${data.items.length} versions du fichier original` : 'Une seule version du fichier original'),
        h('thead', {}, h('tr', {}, ['Version', 'Fichier', 'Taille', 'Déposée le', 'Commentaire', 'Original'].map((c, i) =>
          h('th', { scope: 'col', class: i === 2 ? 'num' : null }, c)))),
        h('tbody', {}, rows))));
  }

  load(true);
  return {
    node,
    update(fresh, freshToken) {
      asset = fresh;
      if (freshToken && freshToken !== token) { token = freshToken; loadedFor = null; }
      load();
    },
  };
}
