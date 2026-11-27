// Fiche média : renommage (titre) et versions successives du fichier original.
// Droits revérifiés par l'API (modification : droit « Modification » ; consultation : « Lecture seule »).
import { mediaUrl } from './api.js';
import { announce, busy, confirmDialog, formMessage, h, markInvalid, replace } from './dom.js';
import { formatBytes, formatDate } from './format.js';
import { icon } from './icons.js';

export const TITLE_MAX = 255;
export const COMMENT_MAX = 500;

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

/** Section « Versions » : historique, téléchargement, dépôt d'une nouvelle version. */
export function versionsSection({ api, asset, token, onChanged }) {
  const node = h('div', { class: 'versions' });
  const msg = h('div', { 'aria-live': 'polite' });
  let uploading = null;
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
        h('tbody', {}, rows))),
      data.can_add ? addForm() : h('p', { class: 'help' }, asset.location
        ? 'Média indexé sur un stockage réseau : déposez la nouvelle version directement sur le stockage.'
        : 'Une personne ayant le droit « Modification » sur ce dossier peut déposer une nouvelle version.'),
      msg);
  }

  function addForm() {
    const file = h('input', { type: 'file', id: 'version-file', required: true });
    const comment = h('input', { type: 'text', id: 'version-comment', maxlength: String(COMMENT_MAX),
      placeholder: 'Ex. : montage final, son mixé' });
    const submit = h('button', { type: 'submit', class: 'btn requires-online' }, icon('upload', { size: 15 }), 'Déposer la nouvelle version');
    const progress = h('progress', { max: '100', value: '0', hidden: true, 'aria-label': 'Progression de l’envoi' });
    const form = h('form', { class: 'version-form', 'aria-labelledby': 'h-new-version' },
      h('h3', { id: 'h-new-version' }, 'Nouvelle version'),
      h('div', { class: 'field' }, h('label', { for: 'version-file' }, 'Fichier'), file),
      h('div', { class: 'field' }, h('label', { for: 'version-comment' }, 'Commentaire (facultatif)'), comment),
      h('div', { class: 'actions' }, submit, progress));
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const chosen = file.files[0];
      if (!chosen) { markInvalid(file, 'Choisissez un fichier.'); return; }
      if (asset.status === 'pending' || asset.status === 'processing') {
        formMessage(msg, 'error', 'Traitement en cours : attendez qu’il soit terminé pour déposer une nouvelle version.');
        return;
      }
      const ok = await confirmDialog({
        title: `Déposer une nouvelle version de « ${asset.title} » ?`,
        message: `« ${chosen.name} » (${formatBytes(chosen.size)}) deviendra la version ${asset.file_version + 1}.`,
        consequences: [`Le fichier actuel (version ${asset.file_version}) est conservé dans l’historique et reste téléchargeable.`,
          'La vignette, le proxy et le format pivot sont supprimés puis régénérés : l’aperçu est indisponible pendant le traitement.',
          'Le titre, le dossier, les droits et les métadonnées personnalisées sont conservés.'],
        confirmLabel: 'Déposer la nouvelle version', danger: false });
      if (!ok) return;
      const body = new FormData();
      body.append('file', chosen);
      if (comment.value.trim()) body.append('comment', comment.value.trim());
      busy(submit, true, 'Envoi…');
      progress.hidden = false;
      uploading = api.addVersion(asset.id, body, { onProgress: (p) => { progress.value = Math.round(p * 100); } });
      try {
        const data = await uploading.promise;
        uploading = null;
        const n = data.items[0].number;
        formMessage(msg, 'ok', `Version ${n} déposée. Indexation, vignette et proxy sont en cours de génération.`);
        announce(`Version ${n} déposée.`);
        loadedFor = n;
        render(data);
        formMessage(msg, 'ok', `Version ${n} déposée. Indexation, vignette et proxy sont en cours de génération.`);
        onChanged();
      } catch (err) {
        uploading = null;
        busy(submit, false);
        progress.hidden = true;
        formMessage(msg, 'error', `Nouvelle version refusée : ${err.message}`);
      }
    });
    return form;
  }

  load(true);
  return {
    node,
    busy: () => Boolean(uploading),
    update(fresh, freshToken) {
      asset = fresh;
      if (freshToken && freshToken !== token) { token = freshToken; loadedFor = null; }
      if (!uploading) load();
    },
  };
}
