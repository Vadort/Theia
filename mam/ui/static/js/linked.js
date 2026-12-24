// Projets de montage (Premiere Pro, After Effects, DaVinci Resolve). Sur un média : les projets déposés depuis sa fiche.
// Sur un projet : ses fichiers, rangés par dossier, et ses LUT (Resolve seulement, sans fiche). Un projet se télécharge et se
// redépose ici même : le fichier redéposé devient une nouvelle version, l'ancienne est conservée.
import { attachmentUrl, mediaUrl } from './api.js';
import { announce, busy, confirmDialog, formMessage, h, replace } from './dom.js';
import { formatBytes, formatDate } from './format.js';
import { icon } from './icons.js';
import { PROJECT_KINDS, extensionOf, projectKind, projectLogo } from './projectlogo.js';

const LUTS = ['cube', '3dl', 'cdl'];
const accept = (list) => list.map((e) => `.${e}`).join(',');
const isLut = (name) => LUTS.includes(extensionOf(name));
const BUSY = new Set(['pending', 'processing']);

/** Message si `file` ne peut pas devenir une version de `current` (autre type de fichier), sinon null. */
export function versionMismatch(current, file) {
  const want = extensionOf(current);
  return extensionOf(file) === want ? null : `Choisissez un fichier .${want} : c’est le type de « ${current} ».`;
}

/** Fichiers utiles d'un dossier choisi, avec leur place dans le projet (sans le nom du dossier choisi) : fichiers cachés,
 * vides et caches des logiciels de montage écartés. Fonction pure, testée. */
export function folderFiles(files) {
  return [...files].map((file) => ({ file, path: (file.webkitRelativePath || file.name).split('/').slice(file.webkitRelativePath ? 1 : 0).join('/') }))
    .filter(({ file, path }) => file.size > 0 && !path.split('/').some((p) => p.startsWith('.') || p === 'Thumbs.db' || p === 'desktop.ini'
      || /^(Adobe Premiere Pro (Audio|Video) Previews|Media Cache( Files)?|CacheClip|\.gallery)$/i.test(p)));
}

/** Assets rangés par dossier du projet : [[dossier, assets]…], sans dossier d'abord. Fonction pure, testée. */
export function byFolder(items) {
  const groups = new Map();
  for (const it of items) {
    const dir = it.path ? it.path.split('/').slice(0, -1).join('/') : '';
    groups.set(dir, [...(groups.get(dir) || []), it]);
  }
  return [...groups].sort(([a], [b]) => a.localeCompare(b));
}

/** `rights` : { edit, upload } sur l'asset affiché ; `onVersion` : appelé quand sa propre version vient de changer. */
export function linkedSection({ api, asset, rights, getToken, onVersion = () => {} }) {
  const node = h('div', { class: 'linked' });
  const msg = h('div', { 'aria-live': 'polite' });
  const list = h('div', {});
  const tools = h('div', {});
  let items = [];
  let luts = [];
  let poll = 0;
  let sending = false;                                 // envoi en cours : la liste (et le bouton de progression) reste en place

  /** Bouton qui ouvre le choix de fichier puis l'envoie, avec la progression dans son libellé. */
  function fileButton(label, types, send, cls = 'btn btn-small', folder = false, title = null) {
    const input = h('input', { type: 'file', accept: types, hidden: true, tabindex: '-1', 'aria-hidden': 'true' });
    if (folder) input.webkitdirectory = true;
    const button = h('button', { type: 'button', class: `${cls} requires-online`, title, onclick: () => input.click() }, icon('upload', { size: 14 }), ` ${label}`);
    input.addEventListener('change', async () => {
      const file = folder ? (input.files.length ? [...input.files] : null) : input.files[0];
      input.value = '';
      if (!file) return;
      formMessage(msg, 'ok', '');
      busy(button, true, 'Envoi…');
      sending = true;
      try {
        await send(file, (p, prefix = '') => { button.textContent = `Envoi ${prefix}${Math.round(p * 100)} %`; });
      } catch (err) { formMessage(msg, 'error', err.fields?.file || err.message); } finally {
        sending = false;
        busy(button, false);
        await load();
      }
    });
    return [button, input];
  }

  const depositVersion = (target) => async (file, onProgress) => {
    const wrong = versionMismatch(target.filename, file.name);
    if (wrong) throw new Error(wrong);
    const form = new FormData();
    form.append('file', file, file.name);
    await api.addVersion(target.id, form, { onProgress }).promise;
    formMessage(msg, 'ok', `« ${target.title} » : version ${target.file_version + 1} déposée, la précédente est conservée.`);
    if (target.id === asset.id) onVersion();
  };

  async function create(file, onProgress) {
    const form = new FormData();
    form.append('title', file.name.replace(/\.[^.]+$/, '').slice(0, 255) || file.name);
    if (asset.folder_id) form.append('folder_id', asset.folder_id);
    form.append('file', file, file.name);
    return api.upload(form, { onProgress }).promise;
  }

  async function addProject(file, onProgress) {
    if (!projectKind(file.name)) throw new Error('Choisissez un projet Premiere Pro (.prproj), After Effects (.aep, .aepx) ou DaVinci Resolve (.drp).');
    const made = await create(file, onProgress);
    await api.linkAsset(asset.id, made.id);
    formMessage(msg, 'ok', `Projet « ${made.title} » déposé.`);
  }

  async function putLut(projectId, file, path, onProgress) {
    const form = new FormData();
    if (path) form.append('path', path);
    form.append('file', file, file.name);
    await api.addLut(projectId, form, { onProgress }).promise;
  }

  async function addLut(file, onProgress) {
    if (!isLut(file.name)) throw new Error('Choisissez une LUT : .cube, .3dl ou .cdl.');
    await putLut(asset.id, file, null, onProgress);
    formMessage(msg, 'ok', `LUT « ${file.name} » ajoutée au projet.`);
  }

  /** Dossier de projet entier : chaque fichier devient un asset, rangé à la même place autour du projet. Redéposé, il met à
   * jour les fichiers déjà connus (nouvelle version) au lieu de les doubler. */
  async function addFolder(files, onProgress) {
    const chosen = folderFiles(files);
    if (!chosen.length) throw new Error('Ce dossier ne contient aucun fichier à déposer.');
    const heads = chosen.filter(({ file }) => projectKind(file.name));
    // Pivot : le projet affiché, sinon celui du dossier.
    const head = projectKind(asset.filename) ? null : heads[0];
    if (!projectKind(asset.filename) && heads.length !== 1) {
      throw new Error(heads.length ? 'Ce dossier contient plusieurs projets : déposez un dossier par projet.' : 'Ce dossier ne contient aucun projet Premiere Pro, After Effects ou DaVinci Resolve.');
    }
    const failed = [];
    let hub = asset;
    let known = items;
    let done = 0;
    const step = (p) => onProgress(p, `${done + 1}/${chosen.length} · `);
    const deposit = async ({ file, path }, existing) => {
      if (existing) {
        // Même taille : inchangé, sauf un projet, souvent modifié sans changer de taille.
        if (existing.size_bytes === file.size && !projectKind(file.name)) return existing;
        const form = new FormData();
        form.append('file', file, file.name);
        await api.addVersion(existing.id, form, { onProgress: step }).promise;
        return existing;
      }
      return create(file, step);
    };
    if (head) {
      hub = await deposit(head, items.find((i) => i.filename === head.file.name));
      await api.linkAsset(asset.id, hub.id);
      await api.linkAsset(hub.id, hub.id, head.path);
      known = await api.links(hub.id);
      done = 1;
    }
    for (const entry of chosen) {
      if (entry === head) continue;
      try {
        if (isLut(entry.file.name)) {
          await putLut(hub.id, entry.file, entry.path, step);
          done += 1;
          continue;
        }
        const self = hub.id === asset.id && entry.file.name === asset.filename && projectKind(asset.filename);
        const made = await deposit(entry, self ? asset : known.find((i) => i.path === entry.path));
        await api.linkAsset(hub.id, made.id, entry.path);
        if (self) onVersion();
      } catch (err) { failed.push(`${entry.path} (${err.message})`); }
      done += 1;
    }
    if (failed.length) throw new Error(`${chosen.length - failed.length} fichier(s) déposé(s), ${failed.length} en échec : ${failed.slice(0, 5).join(', ')}`);
    formMessage(msg, 'ok', `Dossier déposé : ${chosen.length} fichier(s), arborescence conservée.`);
  }

  function versionList(it) {
    if (it.file_version < 2) return null;
    const body = h('ul', { class: 'annot-list' });
    const details = h('details', { class: 'linked-versions' }, h('summary', {}, `Versions précédentes (${it.file_version - 1})`), body);
    details.addEventListener('toggle', async () => {
      if (!details.open || body.childElementCount) return;
      try {
        const token = getToken();
        replace(body, (await api.assetVersions(it.id)).items.filter((v) => !v.current).map((v) => h('li', {}, h('strong', {}, `v${v.number}`),
          h('span', { class: 'muted' }, [formatDate(v.created_at), v.created_by, formatBytes(v.size_bytes)].filter(Boolean).join(' · ')),
          token ? h('a', { href: mediaUrl(it.id, `versions/${v.number}/original`, token), download: v.filename }, 'Télécharger') : null)));
      } catch (err) { replace(body, h('li', {}, err.message)); }
    });
    return details;
  }

  function row(it, own = false) {
    const token = getToken();
    const pending = BUSY.has(it.status);
    return h('li', { class: 'linked-item' },
      h('div', { class: 'linked-main' },
        h('span', { class: 'linked-icon', 'aria-hidden': 'true' }, projectLogo(it.filename, 32) || icon('file', { size: 18 })),
        h('div', { class: 'linked-text' },
          own ? h('strong', {}, it.title) : h('a', { href: `#/assets/${it.id}` }, it.title),
          h('div', { class: 'muted' }, [it.software, `v${it.file_version}`, formatBytes(it.size_bytes),
            it.file_version_at ? `déposée le ${formatDate(it.file_version_at)}` : null, pending ? 'enregistrement en cours' : null].filter(Boolean).join(' · ')))),
      h('div', { class: 'linked-actions' },
        token ? h('a', { class: 'btn btn-small', href: mediaUrl(it.id, 'original', token), download: it.filename,
          'aria-label': `Télécharger ${it.filename}` }, icon('download', { size: 14 }), ' Télécharger') : null,
        it.software && token ? h('a', { class: 'btn btn-small', href: mediaUrl(it.id, 'project.zip', token), download: '',
          title: 'Le projet, ses fichiers et ses LUT, avec leur arborescence' }, icon('folder', { size: 14 }), ' Tout le dossier (.zip)') : null,
        it.software && it.can_edit && !pending ? fileButton('Déposer une nouvelle version', `.${extensionOf(it.filename)}`, depositVersion(it), 'btn btn-small', false, 'La version actuelle est conservée : elle reste téléchargeable dans l’onglet Versions.') : null,
        rights.edit && !own ? h('button', { type: 'button', class: 'btn btn-small btn-ghost requires-online', title: 'Retirer de cette liste (le fichier est conservé dans Theia)',
          onclick: (e) => removeLink(e.currentTarget, it) }, 'Retirer') : null),
      it.software ? versionList(it) : null);
  }

  async function removeLink(button, it) {
    busy(button, true, 'Retrait…');
    try { await api.unlinkAsset(asset.id, it.id); announce('Retiré de la liste.'); } catch (err) { formMessage(msg, 'error', err.message); }
    await load();
  }

  function lutRow(lut) {
    const token = getToken();
    const parts = lut.name.split('/');
    return h('li', { class: 'linked-item' },
      h('div', { class: 'linked-main' }, h('span', { class: 'linked-icon', 'aria-hidden': 'true' }, icon('file', { size: 18 })),
        h('div', { class: 'linked-text' }, h('span', {}, parts.pop()), h('div', { class: 'muted' }, [parts.join('/'), formatBytes(lut.size_bytes),
          formatDate(lut.created_at)].filter(Boolean).join(' · ')))),
      h('div', { class: 'linked-actions' },
        token ? h('a', { class: 'btn btn-small', href: attachmentUrl(lut.id, token), download: '', 'aria-label': `Télécharger ${lut.name}` }, icon('download', { size: 14 }), ' Télécharger') : null,
        rights.edit ? h('button', { type: 'button', class: 'btn btn-small btn-ghost requires-online', 'aria-label': `Supprimer ${lut.name}`, onclick: async (e) => {
          const button = e.currentTarget;
          if (!await confirmDialog({ title: 'Supprimer cette LUT ?', message: `« ${lut.name} » est supprimée du projet.`, confirmLabel: 'Supprimer', danger: true })) return;
          busy(button, true, 'Suppression…');
          try { await api.deleteAttachment(lut.id); announce('LUT supprimée.'); } catch (err) { formMessage(msg, 'error', err.message); }
          await load();
        } }, 'Supprimer') : null));
  }

  function render() {
    const software = projectKind(asset.filename);
    const used = asset.media_metadata?.project?.media || [];
    const files = items.length ? byFolder(items).map(([dir, group]) => [dir ? h('h4', { class: 'linked-dir' }, icon('folder', { size: 14 }), ` ${dir}`) : null,
      h('ul', { class: 'linked-list' }, group.map((it) => row(it)))]) : null;
    if (!software) { replace(list, files || h('p', { class: 'muted' }, 'Aucun projet déposé pour ce média.')); return; }
    const own = { ...asset, software, can_edit: rights.edit, file_version: asset.file_version || 1 };
    replace(list, h('h3', {}, `Projet ${software}`), h('ul', { class: 'linked-list' }, row(own, true)),
      files ? [h('h3', {}, `Fichiers du projet (${items.length})`), files] : null,
      software === 'DaVinci Resolve' ? [h('h3', {}, `LUT (${luts.length})`), luts.length ? h('ul', { class: 'linked-list' }, luts.map(lutRow))
        : h('p', { class: 'muted' }, 'Aucune LUT dans ce projet.')] : null,
      used.length ? h('details', { class: 'linked-versions' }, h('summary', {}, `Médias utilisés par le projet (${used.length})`),
        h('ul', { class: 'annot-list' }, used.slice(0, 200).map((n) => h('li', { class: 'mono' }, n)))) : null);
  }

  function renderTools() {
    const software = projectKind(asset.filename);
    replace(tools, rights.edit ? h('div', { class: 'linked-tools' }, h('div', { class: 'linked-actions' },
      software === 'DaVinci Resolve' ? fileButton('Ajouter une LUT', accept(LUTS), addLut, 'btn btn-primary') : null,
      rights.upload && !software ? fileButton('Déposer un projet', accept(Object.keys(PROJECT_KINDS)), addProject, 'btn btn-primary') : null,
      rights.upload ? fileButton('Déposer un dossier de projet', '', addFolder, 'btn', true) : null)) : null);
  }

  async function load() {
    clearTimeout(poll);
    if (sending) return;
    const resolve = projectKind(asset.filename) === 'DaVinci Resolve';
    try {
      const [links, files] = await Promise.all([api.links(asset.id), resolve ? api.attachments(asset.id) : []]);
      items = links;
      luts = files.filter((f) => f.source === 'LUT');
    } catch (err) { formMessage(msg, 'error', err.message); return; }
    if (sending) return;
    render();
    // Fichier déposé, pas encore enregistré : son bouton « nouvelle version » apparaît sans recharger la page.
    if (items.some((i) => BUSY.has(i.status))) poll = setTimeout(() => { if (node.isConnected) load(); }, 4000);
  }

  replace(node, list, msg, tools);
  renderTools();
  load();
  return {
    node,
    update(fresh, freshRights) {
      const changed = fresh.file_version !== asset.file_version || fresh.status !== asset.status;
      const newRights = JSON.stringify(freshRights) !== JSON.stringify(rights);
      asset = fresh;
      rights = freshRights;
      if (newRights) renderTools();
      if (changed || newRights) load();
    },
    destroy() { clearTimeout(poll); },
  };
}
