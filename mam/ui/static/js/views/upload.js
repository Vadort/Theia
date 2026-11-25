// Dépôt : choix du dossier (droit « déposer »), fichiers multiples, progression, annulation,
// reprise en cas d'erreur, puis suivi du traitement jusqu'à l'indexation.
import { announce, deniedState, field, formMessage, h, missingApi, pageHeader, replace, statusBadge } from '../dom.js';
import { formatBytes, statusLabel, titleFromFilename } from '../format.js';
import { folderPath, uploadableFolders } from '../perm.js';
import { isProcessing } from './asset.js';

export async function render({ api, state, params, main, signal }) {
  const folders = uploadableFolders(state.folders);
  const header = pageHeader('Déposer des médias');
  if (!folders.length) {
    replace(main, header, deniedState('Vous n’avez le droit de déposer dans aucun dossier. Demandez un accès « Modification » au responsable d’un dossier.'));
    return;
  }
  const label = (f) => folderPath(state.folders, f.id).map((x) => x.name).join(' › ');
  const folderSelect = h('select', { name: 'folder', required: true },
    folders.sort((a, b) => label(a).localeCompare(label(b), 'fr'))
      .map((f) => h('option', { value: f.id, selected: f.id === params.folder }, label(f))));
  const files = h('input', { type: 'file', name: 'files', multiple: true, required: true });
  const title = h('input', { type: 'text', name: 'title', maxlength: '255' });
  const submit = h('button', { type: 'submit', class: 'btn btn-primary requires-online' }, 'Déposer');
  const msg = h('div', {});
  const list = h('ul', { class: 'upload-list', 'aria-label': 'Dépôts en cours' });
  const dropzone = h('div', { class: 'dropzone' },
    field({ label: 'Fichiers', input: files, help: 'Vous pouvez aussi glisser-déposer des fichiers ici. La taille maximale est fixée par le serveur (non communiquée par l’API).' }));
  const form = h('form', { class: 'card', novalidate: true },
    field({ label: 'Dossier de destination', input: folderSelect }),
    dropzone,
    field({ label: 'Titre (facultatif)', input: title, help: 'Utilisé si un seul fichier est déposé ; sinon le titre est tiré du nom de chaque fichier.' }),
    msg, h('div', { class: 'actions' }, submit));

  let pending = 0;
  let pollTimer = null;
  const tracked = new Map();  // asset id → mise à jour de la ligne
  const beforeUnload = (e) => { if (pending) { e.preventDefault(); e.returnValue = ''; } };
  window.addEventListener('beforeunload', beforeUnload);

  ['dragenter', 'dragover'].forEach((t) => dropzone.addEventListener(t, (e) => { e.preventDefault(); dropzone.classList.add('drag'); }));
  ['dragleave', 'drop'].forEach((t) => dropzone.addEventListener(t, () => dropzone.classList.remove('drag')));
  dropzone.addEventListener('drop', (e) => { e.preventDefault(); files.files = e.dataTransfer.files; });

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const chosen = [...files.files];
    if (!chosen.length) { formMessage(msg, 'error', 'Choisissez au moins un fichier.'); files.focus(); return; }
    formMessage(msg, null, '');
    const folderId = folderSelect.value;
    const singleTitle = chosen.length === 1 ? title.value.trim() : '';
    form.reset();
    folderSelect.value = folderId;
    for (const file of chosen) {
      await uploadOne(file, singleTitle || titleFromFilename(file.name), folderId);
    }
  });

  async function uploadOne(file, itemTitle, folderId) {
    const progress = h('progress', { max: '100', value: '0', 'aria-label': `Progression de ${file.name}` });
    const status = h('span', {}, 'En attente…');
    const actions = h('div', { class: 'actions' });
    const row = h('li', { class: 'card' }, h('div', {}, h('strong', {}, itemTitle), ' ',
      h('span', { class: 'muted' }, `${file.name} · ${formatBytes(file.size)}`)), progress, h('div', { class: 'actions' }, status, actions));
    list.prepend(row);
    if (file.size === 0) { fail('Fichier vide : rien à déposer.'); return; }

    const body = new FormData();
    body.append('title', itemTitle);
    body.append('folder_id', folderId);
    body.append('file', file, file.name);
    pending += 1;
    status.textContent = 'Envoi…';
    const job = api.upload(body, { onProgress: (p) => { progress.value = Math.round(p * 100); } });
    replace(actions, h('button', { type: 'button', class: 'btn btn-small', onclick: () => job.abort() }, 'Annuler'));
    try {
      const asset = await job.promise;
      progress.value = 100;
      announce(`${file.name} déposé. Traitement en cours.`);
      replace(actions, h('a', { class: 'btn btn-small', href: `#/assets/${asset.id}` }, 'Ouvrir la fiche'));
      track(asset, status);
    } catch (err) {
      if (err.kind === 'unauthorized') return;
      fail(err.message, ['network', 'unavailable'].includes(err.kind) ? () => { row.remove(); uploadOne(file, itemTitle, folderId); } : null);
    } finally {
      pending -= 1;
    }

    function fail(text, retry) {
      progress.hidden = true;
      replace(status, h('span', { class: 'field-error', role: 'alert' }, `Échec : ${text}`));
      replace(actions, retry ? h('button', { type: 'button', class: 'btn btn-small', onclick: retry }, 'Réessayer') : '');
    }
  }

  /** Suivi groupé des médias déposés (un appel par média, espacé, arrêté une fois terminé). */
  function track(asset, status) {
    const update = (a) => {
      replace(status, statusBadge(a.status), ' ', a.status === 'failed' ? (a.error || 'Erreur de traitement.')
        : isProcessing(a) ? 'Traitement en cours…' : 'Traitement terminé.');
      return isProcessing(a);
    };
    if (update({ ...asset, derivatives: [], media_metadata: null })) tracked.set(asset.id, update);
    if (!pollTimer) poll(4000);
  }

  function poll(delay) {
    pollTimer = setTimeout(async () => {
      for (const [id, update] of [...tracked]) {
        if (signal.aborted) return;
        try {
          const a = await api.asset(id, signal);
          if (!update(a)) { tracked.delete(id); announce(`Média ${statusLabel(a.status).toLowerCase()} : ${a.title}.`); }
        } catch { /* nouvel essai au prochain tour */ }
      }
      pollTimer = tracked.size && !signal.aborted ? poll(Math.min(delay * 1.5, 30000)) : null;
    }, delay);
    return pollTimer;
  }

  replace(main, header, form,
    h('section', { 'aria-labelledby': 'h-queue' }, h('h2', { id: 'h-queue' }, 'Suivi des dépôts'),
      h('p', { class: 'help' }, 'Les dépôts de cette page apparaissent ici. Après l’envoi, l’indexation puis la vignette et le proxy sont produits automatiquement.'),
      list),
    h('section', { 'aria-labelledby': 'h-watch' }, h('h2', { id: 'h-watch' }, 'Watchfolders et connecteurs'),
      missingApi('Watchfolders, SRT', 'l’ingest automatique n’est pas encore implémenté côté serveur ; seul le dépôt manuel ci-dessus est disponible.')));

  return () => { clearTimeout(pollTimer); window.removeEventListener('beforeunload', beforeUnload); };
}
