/* After Effects : import, remplacement des proxys par les masters, rendu. `ae` est reçu en paramètre (testé avec un After Effects simulé).
   Un proxy est importé comme « espace réservé » à la taille du master, avec le fichier du proxy attaché : c'est le mécanisme de proxy
   d'After Effects. Positions et échelles sont donc celles du master dès le début, rien ne bouge au remplacement. */
const { Stop, fetchMasters, join, mkdirs, safeName, samePath, settled, sourceOf, upload } = require('./core.js');

const MAX_SECONDS = 10800;
const EXTENSIONS = [[/quicktime|prores/i, 'mov'], [/h\.?264|mp4/i, 'mp4'], [/mxf/i, 'mxf'], [/avi/i, 'avi'], [/wav/i, 'wav'], [/aiff/i, 'aif'], [/mp3/i, 'mp3']];
const pause = (ms) => new Promise((ok) => setTimeout(ok, ms));
const isComp = (item) => Boolean(item && item.layers && item.numLayers !== undefined);
const isFootage = (item) => Boolean(item && item.mainSource && !isComp(item));

/** Taille, cadence et durée du master, d'après la fiche du média. */
function shape(asset) {
  const video = ((asset.media_metadata || {}).streams || []).find((s) => s.codec_type === 'video' && s.width && s.height && !['png', 'mjpeg'].includes(s.codec_name))
    || ((asset.media_metadata || {}).streams || []).find((s) => s.codec_type === 'video' && s.width && s.height);
  const [a, b] = String((video || {}).r_frame_rate || '').split('/').map(Number);
  const rate = a / (b || 1);
  if (!video || !(rate >= 1 && rate <= 99) || !(asset.duration_seconds > 0)) throw new Stop('Ce média n’a pas d’image : importez plutôt le master.');
  if (asset.duration_seconds > MAX_SECONDS) throw new Stop('Ce média dépasse 3 heures, la limite d’After Effects : importez plutôt le master.');
  return { width: video.width, height: video.height, rate, duration: asset.duration_seconds };
}

const clock = (s) => [Math.floor(s / 3600), Math.floor(s / 60) % 60, Math.floor(s) % 60].map((n) => String(n).padStart(2, '0')).join(':');

function importFile(ae, path, { asset, kind, clip }) {
  const { project } = ae.app;
  if (!project) throw new Stop('Ouvrez d’abord un projet.');
  let item;
  if (kind === 'proxy') {
    const m = shape(asset);
    item = project.importPlaceholder(asset.title, m.width, m.height, m.rate, m.duration);
    if (!item || item.setProxy(path) === false || !item.proxySource) { if (item) item.remove(); throw new Error('After Effects n’a pas importé le fichier.'); }
  } else {
    item = project.importFile(new ae.ImportOptions(path));
    if (!item) throw new Error('After Effects n’a pas importé le fichier.');
  }
  if (clip) item.comment = `${clip.title || 'Extrait'} : ${clock(clip.tc_in)} → ${clock(clip.tc_out)}`;      // pas de points d'entrée et de sortie sur un élément
  return item;
}

/** Tous les calques qui lisent un fichier, compositions imbriquées comprises. */
function layersOf(comp, seen = new Set()) {
  if (seen.has(comp.id)) return [];
  seen.add(comp.id);
  const out = [];
  for (let i = 1; i <= comp.numLayers; i += 1) {
    const layer = comp.layer(i);
    const source = layer.source;
    if (isComp(source)) out.push(...layersOf(source, seen)); else if (isFootage(source)) out.push({ layer, item: source });
  }
  return out;
}

const position = (l) => ({ start: l.startTime, in: l.inPoint, out: l.outPoint, width: l.width, height: l.height });

/** Remplace par leurs masters les proxys de la composition. Tout est vérifié calque par calque ; au premier écart, les proxys sont remis
    partout et l'opération s'arrête avec la raison. Rend les médias remplacés. */
async function useMasters({ ae, theia, fs, root, comp, say = () => {} }) {
  const items = new Map();
  for (const { item } of layersOf(comp)) {
    const path = item.proxySource && item.proxySource.file;
    const source = sourceOf(path);
    if (source && !items.has(item.id)) items.set(item.id, { item, name: item.name, path, ...source });
  }
  if (!items.size) return [];
  const assets = await fetchMasters({ theia, fs, root, items: [...items.values()], say });

  say('Remplacement des proxys', null);
  // Relevé après le téléchargement : le montage a pu changer entre-temps.
  const layers = layersOf(comp).filter(({ item }) => items.has(item.id));
  const before = layers.map(({ layer }) => ({ ...position(layer), hasAudio: layer.hasAudio, audio: layer.audioEnabled }));
  for (const it of items.values()) Object.assign(it, { was: { width: it.item.width, height: it.item.height, rate: it.item.frameRate, duration: it.item.duration, ratio: it.item.pixelAspect } });
  const swapped = [];
  ae.app.beginUndoGroup('Theia');
  try {
    for (const it of items.values()) {
      const { item, was } = it;
      const master = assets.get(it.id).local;
      swapped.push(it);
      if (item.replace(master) === false || item.footageMissing || !samePath(item.file, master)) throw new Stop(`After Effects refuse le master de « ${it.name} ».`);
      item.setProxyToNone();
      if (item.width !== was.width || item.height !== was.height || Math.abs(item.pixelAspect - was.ratio) > 0.001) throw new Stop(`L’image de « ${it.name} » n’a pas la taille attendue : importez plutôt le master.`);
      if (Math.abs(item.frameRate - was.rate) > 0.01) throw new Stop(`La cadence de « ${it.name} » diffère : ${was.rate} i/s attendues, ${item.frameRate} i/s dans le master.`);
    }
    layers.forEach(({ layer, item }, i) => {
      const now = position(layer);
      const moved = Object.keys(now).some((k) => Math.abs(now[k] - before[i][k]) > 1.01 / items.get(item.id).was.rate);
      if (moved) throw new Stop(`« ${layer.name} » s’est décalé après le remplacement (durée différente).`);
      if (!before[i].hasAudio && layer.hasAudio && !layer.audioEnabled) layer.audioEnabled = true;       // l'espace réservé n'avait pas de son : personne ne l'a coupé
    });
  } catch (err) {
    const stuck = [];
    for (const { item, name, path, was } of swapped.reverse()) {
      try {
        item.replaceWithPlaceholder(name, was.width, was.height, was.rate, was.duration);
        item.pixelAspect = was.ratio;
        if (item.setProxy(path) === false) stuck.push(name);
      } catch { stuck.push(name); }
    }
    layers.forEach(({ layer }, i) => { try { if (layer.startTime !== before[i].start) layer.startTime = before[i].start; if (layer.inPoint !== before[i].in) layer.inPoint = before[i].in; if (layer.outPoint !== before[i].out) layer.outPoint = before[i].out; } catch { /* calque verrouillé */ } });
    if (stuck.length) err.message += ` Proxy à relier à la main : ${stuck.join(', ')}.`;
    throw err;
  } finally { ae.app.endUndoGroup(); }
  return [...assets.values()];
}

/** Modèles de sortie enregistrés dans After Effects (lisibles seulement depuis un élément de la file de rendu, ajouté puis retiré). */
function templates(ae, comp) {
  const entry = ae.app.project.renderQueue.items.add(comp);
  try {
    const names = [...entry.outputModule(1).templates].filter((n) => !n.startsWith('_HIDDEN'));
    if (!names.length) throw new Stop('Aucun modèle de sortie dans After Effects.');
    return names;
  } finally { entry.remove(); }
}

function extensionOf(module) {
  const known = /\.([A-Za-z0-9]{2,4})$/.exec(module.file || '');
  let format = '';
  if (!known) { try { format = String((module.getSettings() || {}).Format || ''); } catch { /* illisible */ } }
  const ext = known ? known[1].toLowerCase() : (EXTENSIONS.find(([re]) => re.test(format)) || [])[1];
  if (!ext || /\[#+\]/.test(module.file || '')) throw new Stop('Ce modèle ne produit pas un fichier vidéo ou son unique : choisissez-en un autre.');
  return ext;
}

/** Rend la composition seule, avec ce modèle ; les autres éléments de la file sont mis de côté puis remis. */
async function render({ ae, fs, comp, template, base, every = 1000 }) {
  const queue = ae.app.project.renderQueue;
  if (queue.rendering) throw new Stop('Un rendu est déjà en cours dans After Effects.');
  const { QUEUED, DONE, ERR_STOPPED, USER_STOPPED } = ae.RQItemStatus;
  const others = [];
  for (let i = 1; i <= queue.numItems; i += 1) { const q = queue.item(i); if (q.status === QUEUED) others.push(q); }
  const entry = queue.items.add(comp);
  try {
    for (const q of others) q.render = false;
    const module = entry.outputModule(1);
    if (module.applyTemplate(template) === false) throw new Stop('Modèle de sortie introuvable : choisissez-en un autre.');
    const file = `${base}.${extensionOf(module)}`;
    module.file = file;
    entry.render = true;
    if (queue.renderAsync() === false) throw new Error('After Effects n’a pas lancé le rendu');
    for (let idle = 0; entry.status !== DONE;) {
      if (entry.status === USER_STOPPED) throw new Stop('Rendu arrêté.');
      if (entry.status === ERR_STOPPED) throw new Error('le rendu d’After Effects a échoué');
      idle = queue.rendering ? 0 : idle + 1;
      if (idle > 30) throw new Error('After Effects n’a pas lancé le rendu');
      await pause(every);
    }
    return file;
  } finally {
    if (!queue.rendering) { try { entry.remove(); } catch { /* resté dans la file */ } }
    for (const q of others) { try { q.render = true; } catch { /* retiré de la file entre-temps */ } }
  }
}

/** « Renvoyer » : masters à la place des proxys, rendu avec le modèle choisi, envoi dans Theia. */
async function sendBack({ ae, theia, fs, root, comp, preset, title, folder, stamp, say = () => {}, timing = {} }) {
  const masters = await useMasters({ ae, theia, fs, root, comp, say });
  say('Rendu par After Effects', null);
  await mkdirs(fs, join(root, 'exports'));
  const file = await render({ ae, fs, comp, template: preset, base: join(root, 'exports', `${safeName(title)}_${stamp}`), every: timing.every });
  await settled(fs, file, timing);
  const asset = await upload(theia, fs, file, { title, folder, filename: `${safeName(title)}.${file.split('.').pop()}` }, (p) => say('Envoi dans Theia', p));
  return { asset, masters: masters.length, file };
}

/** Ce que l'écran (main.js) attend d'un logiciel. */
const host = {
  app: 'After Effects', module: 'aftereffects', preset: 'template', noProxy: 'Aucun proxy de Theia dans cette composition.',
  async work(ae) {
    const item = ae.app.project && ae.app.project.activeItem;
    if (!isComp(item)) throw new Stop('Ouvrez d’abord une composition.');
    return item;
  },
  async bring(ae, { path, clip, asset, kind }) {
    importFile(ae, path, { asset, kind, clip });
    const sound = ((asset.media_metadata || {}).streams || []).some((s) => s.codec_type === 'audio');
    return kind === 'proxy' && sound ? 'Le son peut n’être entendu qu’une fois les masters en place.' : null;
  },
  async presets(ae, comp) { return templates(ae, comp); },
  useMasters: ({ native, work, ...rest }) => useMasters({ ae: native, comp: work, ...rest }),
  sendBack: ({ native, work, ...rest }) => sendBack({ ae: native, comp: work, ...rest }),
};

module.exports = { host, importFile, sendBack, templates, useMasters };
