/* Panneau Theia pour Premiere Pro et After Effects : échanges avec Theia, communs aux deux logiciels (premiere.js, aftereffects.js).
   Aucun accès direct à UXP ici : `fs` et `fetch` sont reçus en paramètre. */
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

const samePath = (a, b) => { const n = (p) => String(p || '').replace(/^\\\\\?\\/, '').replace(/\\/g, '/').normalize('NFC').toLowerCase(); return n(a) === n(b); };

/** Vérifie les masters de ces proxys ({id, version, name}) et les télécharge tous ; rend les médias par identifiant, chemin local dans `local`. */
async function fetchMasters({ theia, fs, root, items, say }) {
  const assets = new Map();
  for (const it of items) {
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
  return assets;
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

module.exports = { Stop, Theia, audioWarning, base64, download, fetchMasters, join, masterPath, mkdirs, proxyPath, safeName, samePath, settled, sourceOf, upload };
