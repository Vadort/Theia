// Fiche média : projets de montage (Premiere Pro, After Effects, DaVinci Resolve…) et autres assets liés.
// Chaque projet se télécharge et se redépose ici même : le fichier redéposé devient une nouvelle version, l'ancienne est
// conservée. Un projet déposé est relié de lui-même aux médias qu'il cite (même nom de fichier).
import { mediaUrl } from './api.js';
import { announce, busy, formMessage, h, replace } from './dom.js';
import { formatBytes, formatDate } from './format.js';
import { icon } from './icons.js';

export const PROJECT_KINDS = { prproj: 'Premiere Pro', aep: 'After Effects', aepx: 'After Effects', drp: 'DaVinci Resolve', drt: 'DaVinci Resolve',
  fcpxml: 'Montage (FCPXML)', otio: 'Montage (OpenTimelineIO)', edl: 'Montage (EDL)' };
const GRADES = ['cube', '3dl', 'cdl'];                // LUT et CDL d'étalonnage : déposées comme les projets
const ACCEPT = [...Object.keys(PROJECT_KINDS), ...GRADES].map((e) => `.${e}`).join(',');
const BUSY = new Set(['pending', 'processing']);

export const extensionOf = (name) => (/\.([^.]+)$/.exec(name || '')?.[1] || '').toLowerCase();
/** Logiciel d'un fichier de projet, ou null. */
export const projectKind = (name) => PROJECT_KINDS[extensionOf(name)] || null;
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
  let timer = 0;
  let poll = 0;
  let sending = false;                                 // envoi en cours : la liste (et le bouton de progression) reste en place

  /** Bouton qui ouvre le choix de fichier puis l'envoie, avec la progression dans son libellé. */
  function fileButton(label, accept, send, cls = 'btn btn-small', folder = false) {
    const input = h('input', { type: 'file', accept, hidden: true, tabindex: '-1', 'aria-hidden': 'true' });
    if (folder) input.webkitdirectory = true;
    const button = h('button', { type: 'button', class: `${cls} requires-online`, onclick: () => input.click() }, icon('upload', { size: 14 }), ` ${label}`);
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
    if (!projectKind(file.name) && !GRADES.includes(extensionOf(file.name))) {
      throw new Error('Choisissez un projet Premiere Pro, After Effects ou DaVinci Resolve, une LUT (.cube, .3dl, .cdl), ou un FCPXML, OTIO, EDL.');
    }
    const made = await create(file, onProgress);
    await api.linkAsset(asset.id, made.id);
    formMessage(msg, 'ok', `« ${made.title} » déposé et lié à ce média.`);
  }

  /** Dossier de projet entier : chaque fichier devient un asset, rangé à la même place autour du projet. Redéposé, il met à
   * jour les fichiers déjà connus (nouvelle version) au lieu de les doubler. */
  async function addFolder(files, onProgress) {
    const chosen = folderFiles(files);
    if (!chosen.length) throw new Error('Ce dossier ne contient aucun fichier à déposer.');
    const heads = chosen.filter(({ file }) => projectKind(file.name));
    // Pivot : le projet du dossier s'il est seul, sinon l'asset affiché.
    const head = !projectKind(asset.filename) && heads.length === 1 ? heads[0] : null;
    const failed = [];
    let hub = asset;
    let known = items;
    let done = 0;
    const step = (p) => onProgress(p, `${done + 1}/${chosen.length} · `);
    const deposit = async ({ file, path }, existing) => {
      if (existing) {
        // Même taille : inchangé, sauf un projet ou une LUT, petits et souvent modifiés sans changer de taille.
        if (existing.size_bytes === file.size && !projectKind(file.name) && !GRADES.includes(extensionOf(file.name))) return existing;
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
        h('span', { class: 'linked-icon', 'aria-hidden': 'true' }, icon(it.software ? 'film' : 'file', { size: 18 })),
        h('div', { class: 'linked-text' },
          own ? h('strong', {}, it.title) : h('a', { href: `#/assets/${it.id}` }, it.title),
          h('div', { class: 'muted' }, [it.software || it.grade, `v${it.file_version}`, formatBytes(it.size_bytes),
            it.file_version_at ? `déposée le ${formatDate(it.file_version_at)}` : null, it.auto ? 'trouvé dans le projet' : null,
            pending ? 'enregistrement en cours' : null].filter(Boolean).join(' · ')))),
      h('div', { class: 'linked-actions' },
        token ? h('a', { class: 'btn btn-small', href: mediaUrl(it.id, 'original', token), download: it.filename,
          'aria-label': `Télécharger ${it.filename}` }, icon('download', { size: 14 }), ' Télécharger') : null,
        it.software && token ? h('a', { class: 'btn btn-small', href: mediaUrl(it.id, 'project.zip', token), download: '',
          title: 'Le projet et ses fichiers liés, avec leur arborescence' }, icon('folder', { size: 14 }), ' Tout le dossier (.zip)') : null,
        (it.software || it.grade) && it.can_edit && !pending ? fileButton('Déposer une nouvelle version', `.${extensionOf(it.filename)}`, depositVersion(it)) : null,
        rights.edit && !own ? h('button', { type: 'button', class: 'btn btn-small btn-ghost requires-online', title: 'Retirer le lien (les deux assets sont conservés)',
          onclick: (e) => removeLink(e.currentTarget, it) }, 'Délier') : null),
      it.software || it.grade ? versionList(it) : null);
  }

  async function removeLink(button, it) {
    busy(button, true, 'Retrait…');
    try { await api.unlinkAsset(asset.id, it.id); announce('Lien retiré.'); } catch (err) { formMessage(msg, 'error', err.message); }
    await load();
  }

  function render() {
    const software = projectKind(asset.filename);
    const cited = asset.media_metadata?.project?.media;
    const known = new Set(items.map((i) => i.filename.toLowerCase()));
    const missing = (cited || []).filter((n) => !known.has(n.toLowerCase()));
    const own = software ? { ...asset, software, can_edit: rights.edit, file_version: asset.file_version || 1 } : null;
    replace(list,
      own ? [h('h3', {}, `Projet ${software}`), h('ul', { class: 'linked-list' }, row(own, true)), h('h3', {}, `Médias du projet (${items.length})`)] : null,
      items.length ? byFolder(items).map(([dir, group]) => [dir ? h('h4', { class: 'linked-dir' }, icon('folder', { size: 14 }), ` ${dir}`) : null,
        h('ul', { class: 'linked-list' }, group.map((it) => row(it)))])
        : h('p', { class: 'muted' }, own ? 'Aucun média de Theia ne porte le nom d’un fichier utilisé par ce projet.' : 'Aucun projet lié à ce média.'),
      missing.length ? h('details', { class: 'linked-versions' }, h('summary', {}, `Fichiers utilisés par le projet et non liés (${missing.length})`),
        h('ul', { class: 'annot-list' }, missing.slice(0, 200).map((n) => h('li', { class: 'mono' }, n)))) : null);
  }

  function renderTools() {
    if (!rights.edit) { replace(tools); return; }
    const results = h('ul', { class: 'linked-results' });
    let last = 0;
    const search = h('input', { type: 'search', id: 'linked-q', autocomplete: 'off', placeholder: 'Titre, nom de fichier ou ID', oninput: () => {
      clearTimeout(timer);
      timer = setTimeout(async () => {
        const q = search.value.trim();
        last += 1;
        const mine = last;
        if (q.length < 2) { replace(results); return; }
        try {
          const found = (await api.searchAssets({ q, limit: 8 })).items.filter((a) => a.id !== asset.id && !items.some((i) => i.id === a.id));
          if (mine !== last) return;
          replace(results, found.length ? found.map((a) => h('li', {}, h('button', { type: 'button', class: 'btn btn-small', onclick: async (e) => {
            busy(e.currentTarget, true, 'Liaison…');
            try { await api.linkAsset(asset.id, a.id); search.value = ''; replace(results); } catch (err) { formMessage(msg, 'error', err.message); }
            await load();
          } }, 'Lier'), h('span', {}, a.title), h('span', { class: 'muted mono' }, a.filename))) : h('li', { class: 'muted' }, 'Aucun résultat.'));
        } catch (err) { if (mine === last) replace(results, h('li', {}, err.message)); }
      }, 300);
    } });
    replace(tools, h('div', { class: 'linked-tools' },
      rights.upload ? h('div', { class: 'linked-actions' }, fileButton('Ajouter un projet ou une LUT', ACCEPT, addProject, 'btn btn-primary'),
        fileButton('Ajouter un dossier de projet', '', addFolder, 'btn', true)) : null,
      h('div', { class: 'field' }, h('label', { for: 'linked-q' }, 'Lier un asset déjà dans Theia'), search)), results);
  }

  async function load() {
    clearTimeout(poll);
    if (sending) return;
    try { items = await api.links(asset.id); } catch (err) { formMessage(msg, 'error', err.message); return; }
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
    destroy() { clearTimeout(timer); clearTimeout(poll); },
  };
}
