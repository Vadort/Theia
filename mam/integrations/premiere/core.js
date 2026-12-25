/* Panneau Theia pour Premiere Pro : échanges avec Theia et remplacement des proxys par les masters.
   Aucun accès direct à Premiere ni à UXP ici : `ppro`, `fs` et `fetch` sont reçus en paramètre (testé avec un Premiere simulé). */
const BLOCK = 8 * 1024 * 1024;
const TRIES = 4;
const ID = '[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}';
const PROXY_PATH = new RegExp(`[\\\\/]theia-(${ID})-v(\\d+)[\\\\/]proxy[\\\\/][^\\\\/]+$`, 'i');

class Stop extends Error {}                        // refus expliqué au monteur : rien n'a été envoyé
const wait = (ms) => new Promise((ok) => setTimeout(ok, ms));
const sepOf = (path) => (/^[A-Za-z]:\\|^\\\\/.test(path) ? '\\' : '/');
const join = (root, ...parts) => [root.replace(/[\\/]+$/, ''), ...parts].join(sepOf(root));
/** Nom de fichier accepté par Windows et macOS. */
const safeName = (name) => (String(name).replace(/[\\/:*?"<>|\u0000-\u001f]+/g, '_').replace(/[. ]+$/, '').slice(0, 120) || 'media');
const splitExt = (name) => { const m = /^(.+)(\.[A-Za-z0-9]{1,8})$/.exec(name); return m ? [m[1], m[2]] : [name, '']; };
const folderOf = (root, asset) => join(root, `theia-${asset.id}-v${asset.file_version || 1}`);
const proxyPath = (root, asset) => join(folderOf(root, asset), 'proxy', `${safeName(asset.title)}.mp4`);
const masterPath = (root, asset) => { const [base, ext] = splitExt(asset.filename); return join(folderOf(root, asset), 'master', safeName(base) + ext); };
/** Média Theia d'un proxy importé par ce panneau, d'après son chemin ; null pour tout autre fichier. */
function sourceOf(path) { const m = PROXY_PATH.exec(path || ''); return m ? { id: m[1].toLowerCase(), version: Number(m[2]) } : null; }

class Theia {
  constructor(server, token, fetcher) { this.server = server.replace(/\/+$/, ''); this.token = token; this.fetch = fetcher; }

  async request(method, path, { json, bytes, headers = {} } = {}) {
    let res;
    for (let i = 1; ; i += 1) {
      try {
        res = await this.fetch(this.server + path, { method, headers: { Authorization: `Bearer ${this.token}`, ...headers,
          ...(json ? { 'Content-Type': 'application/json' } : {}), ...(bytes ? { 'Content-Type': 'application/octet-stream' } : {}) },
        body: json ? JSON.stringify(json) : bytes });
      } catch (err) {
        if (i >= TRIES) throw new Error(`Theia ne répond pas (${err.message})`);
        await wait(500 * 2 ** i); continue;
      }
      if (![502, 503, 504].includes(res.status) || i >= TRIES) break;
      await wait(500 * 2 ** i);
    }
    if (res.ok) return res;
    let detail = '';
    try { const d = (await res.json()).detail; detail = typeof d === 'string' ? d : (d && d[0] && d[0].msg) || ''; } catch { /* pas du JSON */ }
    if (res.status === 401) throw new Stop('Jeton refusé : il a expiré ou a été révoqué. Collez-en un nouveau.');
    const err = new Error(detail || `Theia a répondu ${res.status}`);
    err.status = res.status;
    throw err;
  }

  async json(method, path, body) { const res = await this.request(method, path, { json: body }); return res.status === 204 ? null : res.json(); }
  me() { return this.json('GET', '/auth/me'); }
  asset(id) { return this.json('GET', `/assets/${id}`); }
  search(text) { return this.json('GET', `/assets?limit=20${text ? `&q=${encodeURIComponent(text)}` : ''}`); }
  async folders() { return (await this.json('GET', '/folders')).filter((f) => f.rights.includes('upload')); }
}

async function sizeOf(fs, path) { try { return (await fs.lstat(path)).size; } catch { return null; } }
async function mkdirs(fs, path) { try { await fs.mkdir(path, { recursive: true }); } catch (err) { if ((await sizeOf(fs, path)) == null) throw err; } }

/** Télécharge par blocs dans un fichier « .part », renommé une fois complet : un fichier au bon nom est toujours entier. */
async function download(theia, fs, path, dest, size, onProgress = () => {}) {
  if (size && (await sizeOf(fs, dest)) === size) { onProgress(1); return dest; }
  await mkdirs(fs, dest.slice(0, dest.lastIndexOf(sepOf(dest))));
  const part = `${dest}.part`;
  const fd = await fs.open(part, 'w');
  let at = 0;
  let total = null;
  try {
    while (total == null || at < total) {
      const res = await theia.request('GET', path, { headers: { Range: `bytes=${at}-${at + BLOCK - 1}` } });
      const range = /^bytes (\d+)-(\d+)\/(\d+)$/.exec(res.headers.get('content-range') || '');
      const data = await res.arrayBuffer();
      if (!range || Number(range[1]) !== at || !data.byteLength) throw new Error('réponse incomplète pendant le téléchargement');
      if (total != null && total !== Number(range[3])) throw new Error('le fichier a changé pendant le téléchargement');
      total = Number(range[3]);
      for (let done = 0; done < data.byteLength;) {
        const { bytesWritten } = await fs.write(fd, data, done, data.byteLength - done, at + done);
        if (!bytesWritten) throw new Error('écriture impossible : disque plein ?');
        done += bytesWritten;
      }
      at += data.byteLength;
      onProgress(at / total);
    }
  } finally { await fs.close(fd); }
  if (size && total !== size) throw new Error('taille inattendue du fichier téléchargé');
  if ((await sizeOf(fs, dest)) != null) await fs.unlink(dest);
  await fs.rename(part, dest);
  return dest;
}

/** Envoie un fichier par morceaux et rend le média créé. */
async function upload(theia, fs, file, { title, folder, filename }, onProgress = () => {}) {
  const size = await sizeOf(fs, file);
  if (!size) throw new Error('fichier à envoyer introuvable ou vide');
  const job = await theia.json('POST', '/uploads', { title, filename, size_bytes: size, folder_id: folder || null });
  const fd = await fs.open(file, 'r');
  try {
    for (let n = 1; n <= job.parts; n += 1) {
      const start = (n - 1) * job.part_size;
      const length = Math.min(job.part_size, size - start);
      const bytes = new ArrayBuffer(length);
      for (let got = 0; got < length;) {
        const { bytesRead } = await fs.read(fd, bytes, got, length - got, start + got);
        if (!bytesRead) throw new Error('le fichier a été raccourci pendant l’envoi');
        got += bytesRead;
      }
      await theia.request('PUT', `/uploads/${job.id}/parts/${n}`, { bytes });
      onProgress((start + length) / size);
    }
    return await theia.json('POST', `/uploads/${job.id}/complete`);
  } catch (err) {
    try { await theia.json('DELETE', `/uploads/${job.id}`); } catch { /* effacé par Theia après 24 h */ }
    throw err;
  } finally { await fs.close(fd); }
}

/** Avertissement à l'import : le proxy de Theia ne porte que la première piste, en stéréo. */
function audioWarning(asset) {
  const audio = ((asset.media_metadata || {}).streams || []).filter((s) => s.codec_type === 'audio');
  const channels = audio.reduce((n, s) => n + (s.channels || 0), 0);
  return audio.length > 1 || channels > 2 ? { tracks: audio.length, channels } : null;
}

async function clipOf(ppro, item) { try { return ppro.ClipProjectItem.cast(item); } catch { return null; } }

/** Tous les plans de la séquence, séquences imbriquées comprises. */
async function timeline(ppro, sequence, seen = new Set()) {
  const id = String(sequence.guid);
  if (seen.has(id)) return [];
  seen.add(id);
  const out = [];
  for (const kind of ['Video', 'Audio']) {
    const count = await sequence[`get${kind}TrackCount`]();
    for (let t = 0; t < count; t += 1) {
      const track = await sequence[`get${kind}Track`](t);
      for (const plan of await track.getTrackItems(ppro.Constants.TrackItemType.CLIP, false)) {
        const item = await plan.getProjectItem();
        const clip = item && await clipOf(ppro, item);
        if (!clip) continue;
        if (await clip.isSequence()) {
          const nested = await clip.getSequence();
          if (nested) out.push(...await timeline(ppro, nested, seen));
          continue;
        }
        out.push({ plan, clip, itemId: ppro.ProjectItem.cast(clip).getId(), name: clip.name, sequence: id, where: `${kind}${t}` });
      }
    }
  }
  return out;
}

const seconds = async (promise) => (await promise).seconds;
async function position({ plan }) {
  return { start: await seconds(plan.getStartTime()), end: await seconds(plan.getEndTime()), in: await seconds(plan.getInPoint()), out: await seconds(plan.getOutPoint()) };
}
async function frameRate(clip) { try { return (await clip.getFootageInterpretation()).getFrameRate(); } catch { return 0; } }
const samePath = (a, b) => { const n = (p) => String(p || '').replace(/^\\\\\?\\/, '').replace(/\\/g, '/').normalize('NFC').toLowerCase(); return n(a) === n(b); };

/** Remplace dans le projet les proxys de la séquence par leurs masters. Tout est vérifié plan par plan ; au premier écart, les proxys sont
    remis partout et l'opération s'arrête avec la raison. Rend les médias remplacés. */
async function useMasters({ ppro, theia, fs, root, sequence, say = () => {} }) {
  const plans = await timeline(ppro, sequence);
  const items = new Map();
  for (const p of plans) {
    if (items.has(p.itemId)) continue;
    const path = await p.clip.getMediaFilePath();
    const source = sourceOf(path);
    if (source) items.set(p.itemId, { clip: p.clip, name: p.name, path, ...source });
  }
  if (!items.size) return [];

  // 1. Tout vérifier et tout télécharger avant de toucher au projet.
  const assets = new Map();
  for (const it of items.values()) {
    if (!assets.has(it.id)) {
      let asset;
      try { asset = await theia.asset(it.id); } catch (err) { throw err.status === 404 ? new Stop(`« ${it.name} » n’existe plus dans Theia.`) : err; }
      if (asset.archive && asset.archive.kind === 'remote') throw new Stop(`Le master de « ${asset.title} » est archivé : restaurez-le dans Theia, puis recommencez.`);
      assets.set(it.id, asset);
    }
    const asset = assets.get(it.id);
    if ((asset.file_version || 1) !== it.version) throw new Stop(`« ${asset.title} » a une nouvelle version dans Theia depuis l’import du proxy : réimportez-le.`);
  }
  let n = 0;
  for (const asset of assets.values()) {
    n += 1;
    asset.local = masterPath(root, asset);
    await download(theia, fs, `/assets/${asset.id}/original`, asset.local, asset.size_bytes, (p) => say(`Master ${n} sur ${assets.size} : ${asset.title}`, p));
  }

  // 2. Remplacer, puis comparer chaque plan à ce qu'il était.
  say('Remplacement des proxys', null);
  const before = [];
  for (const p of plans) before.push(await position(p));
  for (const it of items.values()) it.rate = await frameRate(it.clip);
  const swapped = [];
  try {
    for (const it of items.values()) {
      const asset = assets.get(it.id);
      if (!await it.clip.canChangeMediaPath()) throw new Stop(`Premiere ne permet pas de changer le fichier de « ${it.name} ».`);
      swapped.push(it);
      if (!await it.clip.changeMediaFilePath(asset.local, false)) throw new Stop(`Premiere refuse le master de « ${it.name} » : pistes son ou format différents du proxy.`);
      if (await it.clip.isOffline() || !samePath(await it.clip.getMediaFilePath(), asset.local)) throw new Stop(`Le master de « ${it.name} » n’a pas été relié.`);
      const rate = await frameRate(it.clip);
      if (it.rate && Math.abs(rate - it.rate) > 0.01) throw new Stop(`La cadence de « ${it.name} » diffère : proxy ${it.rate} i/s, master ${rate} i/s.`);
    }
    const after = await timeline(ppro, sequence);
    if (after.length !== plans.length) throw new Stop('Le nombre de plans a changé après le remplacement.');
    for (let i = 0; i < after.length; i += 1) {
      const now = await position(after[i]);
      const tolerance = 0.5 / ((items.get(plans[i].itemId) || {}).rate || 25);
      const moved = Object.keys(now).find((k) => Math.abs(now[k] - before[i][k]) > tolerance);
      if (moved) throw new Stop(`« ${plans[i].name} » s’est décalé après le remplacement (timecode ou durée différents).`);
    }
  } catch (err) {
    const stuck = [];
    for (const it of swapped.reverse()) { try { if (!await it.clip.changeMediaFilePath(it.path, true)) stuck.push(it.name); } catch { stuck.push(it.name); } }
    if (stuck.length) err.message += ` Proxy à relier à la main : ${stuck.join(', ')}.`;
    throw err;
  }
  return [...assets.values()];
}

/** Éléments du projet qui lisent ce fichier, dans tous les chutiers. */
async function itemsOf(ppro, folder, path) {
  const out = [];
  for (const item of await folder.getItems()) {
    let sub = null;
    try { sub = ppro.FolderItem.cast(item); } catch { /* pas un chutier */ }
    if (sub && sub.getItems) { out.push(...await itemsOf(ppro, sub, path)); continue; }
    const clip = await clipOf(ppro, item);
    if (clip && !await clip.isSequence() && samePath(await clip.getMediaFilePath(), path)) out.push(clip);
  }
  return out;
}

/** Importe un fichier et règle l'élément : à la taille de la séquence (le proxy est plus petit que le master), points du subclip. */
async function importFile(ppro, project, path, clip) {
  if (!await project.importFiles([path], true, await project.getInsertionBin(), false)) throw new Error('Premiere n’a pas importé le fichier.');
  const items = await itemsOf(ppro, await project.getRootItem(), path);
  if (!items.length) throw new Error('Premiere n’a pas importé le fichier.');
  const at = (s) => ppro.TickTime.createWithSeconds(s);
  project.lockedAccess(() => project.executeTransaction((t) => {
    for (const it of items) {
      t.addAction(it.createSetScaleToFrameSizeAction());
      if (clip) t.addAction(it.createSetInOutPointsAction(at(clip.tc_in), at(clip.tc_out)));
    }
  }, 'Theia'));
}

function base64(bytes) {
  const abc = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
  let out = '';
  for (let i = 0; i < bytes.length; i += 3) {
    const n = (bytes[i] << 16) | ((bytes[i + 1] || 0) << 8) | (bytes[i + 2] || 0);
    out += abc[n >> 18] + abc[(n >> 12) & 63] + (i + 1 < bytes.length ? abc[(n >> 6) & 63] : '=') + (i + 2 < bytes.length ? abc[n & 63] : '=');
  }
  return out;
}

/** Attend qu'un fichier exporté existe et ne grossisse plus. */
async function settled(fs, path, { every = 1000, still = 3, limit = 60 } = {}) {
  let last = null;
  let same = 0;
  for (let empty = 0; empty < limit;) {
    const size = await sizeOf(fs, path);
    if (!size) empty += 1;
    else if (size === last) { same += 1; if (same >= still) return size; } else { same = 0; last = size; }
    await wait(every);
  }
  throw new Error('le fichier exporté n’apparaît pas');
}

/** « Renvoyer » : masters à la place des proxys, export avec le préréglage choisi, envoi du montage dans Theia. */
async function sendBack({ ppro, theia, fs, root, sequence, preset, title, folder, stamp, say = () => {}, timing }) {
  const masters = await useMasters({ ppro, theia, fs, root, sequence, say });
  say('Export par Premiere', null);
  const ext = String(await ppro.EncoderManager.getExportFileExtension(sequence, preset) || '').replace(/^\./, '');
  if (!ext) throw new Stop('Préréglage d’export illisible : choisissez-en un autre.');
  const dir = join(root, 'exports');
  await mkdirs(fs, dir);
  const file = join(dir, `${safeName(title)}_${stamp}.${ext}`);
  const ok = await ppro.EncoderManager.getManager().exportSequence(sequence, ppro.Constants.ExportType.IMMEDIATELY, file, preset, true);
  if (!ok) throw new Error('Premiere n’a pas exporté la séquence');
  await settled(fs, file, timing);
  const asset = await upload(theia, fs, file, { title, folder, filename: `${safeName(title)}.${ext}` }, (p) => say('Envoi dans Theia', p));
  return { asset, masters: masters.length, file };
}

module.exports = { Stop, Theia, audioWarning, base64, download, importFile, join, masterPath, proxyPath, safeName, sendBack, settled, sourceOf, timeline, upload, useMasters };
