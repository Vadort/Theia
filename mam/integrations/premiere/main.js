/* Panneau Theia pour Premiere Pro : l'écran. La logique est dans core.js. */
const ppro = require('premierepro');
const uxp = require('uxp');
const fs = require('fs');
const core = require('./core.js');
const { server: SERVER } = require('./config.js');

const EN = {
  'Adresse de Theia': 'Theia address', 'Jeton (Theia → Mon compte → Tokens d’API, permissions « Lire » et « Déposer »)': 'Token (Theia → My account → API tokens, “Read” and “Upload” permissions)',
  'Se connecter': 'Sign in', 'Se déconnecter': 'Sign out', 'Chercher un média': 'Search media', 'Chercher': 'Search', 'Aucun média trouvé.': 'No media found.',
  'Importer le proxy': 'Import proxy', 'Importer le master': 'Import master', 'proxy pas prêt': 'proxy not ready', 'master archivé': 'master archived',
  'Renvoyer le montage': 'Send the edit back', 'Titre dans Theia': 'Title in Theia', 'Dossier': 'Folder', 'Préréglage d’export…': 'Export preset…', 'aucun choisi': 'none selected',
  'Renvoyer': 'Send back', 'Télécharger les masters seulement': 'Only download the masters', 'Envoyer un fichier déjà exporté…': 'Send an already exported file…',
  'Dossier de travail…': 'Work folder…', 'Choisissez d’abord le dossier de travail.': 'Choose the work folder first.', 'Ouvrez d’abord une séquence.': 'Open a sequence first.',
  'Ouvrez d’abord un projet.': 'Open a project first.', 'Choisissez un préréglage d’export (.epr).': 'Choose an export preset (.epr).', 'Proxy importé.': 'Proxy imported.', 'Master importé.': 'Master imported.',
  'Premiere n’a pas importé le fichier.': 'Premiere did not import the file.', 'Aucun proxy de Theia dans cette séquence.': 'No Theia proxy in this sequence.',
  'Les proxys sont remplacés par leurs masters.': 'The proxies have been replaced by their masters.', 'Montage envoyé dans Theia :': 'Edit sent to Theia:',
  'Le proxy n’a que la première piste son, en stéréo, et ce master en a davantage : Premiere refusera sans doute le remplacement. Importez plutôt le master.':
    'The proxy only has the first audio track, in stereo, and this master has more: Premiere will probably refuse the replacement. Import the master instead.',
};
const english = !String((uxp.host || {}).uiLocale || 'fr').toLowerCase().startsWith('fr');
const T = (text) => (english && EN[text]) || text;
const app = () => document.getElementById('app');
const saved = (k, v) => (v === undefined ? localStorage.getItem(`theia.${k}`) || '' : localStorage.setItem(`theia.${k}`, v));
let theia = null;
let working = false;

function el(tag, attrs, ...kids) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k.startsWith('on')) node.addEventListener(k.slice(2), v); else if (k === 'class') node.className = v; else if (v != null) node.setAttribute(k, v);
  }
  for (const kid of kids.flat()) if (kid != null) node.appendChild(typeof kid === 'string' ? document.createTextNode(kid) : kid);
  return node;
}
function clear(node, ...kids) { while (node.firstChild) node.removeChild(node.firstChild); for (const k of kids) if (k) node.appendChild(k); }

const status = el('div', {});
function say(text, part) {
  clear(status, el('p', {}, T(text) + (part == null ? '…' : ` — ${Math.floor(part * 100)} %`)),
    part == null ? null : el('div', { class: 'bar' }, el('div', { class: 'fill', style: `width: ${Math.floor(part * 100)}%` })));
}
const done = (text) => clear(status, el('p', { class: 'ok' }, text));
const failed = (err) => clear(status, el('p', { class: 'error' }, err.message || String(err)));
/** Une action à la fois ; l'erreur s'affiche au même endroit que l'avancement. */
const run = (action) => async () => {
  if (working) return;
  working = true;
  try { await action(); } catch (err) { failed(err); } finally { working = false; }
};

async function workFolder() {
  if (!saved('root')) throw new core.Stop(T('Choisissez d’abord le dossier de travail.'));
  return saved('root');
}
async function project() {
  const p = await ppro.Project.getActiveProject();
  if (!p) throw new core.Stop(T('Ouvrez d’abord un projet.'));
  return p;
}
async function sequence() {
  const s = await (await project()).getActiveSequence();
  if (!s) throw new core.Stop(T('Ouvrez d’abord une séquence.'));
  return s;
}

async function bring(found, kind) {
  const root = await workFolder();
  const asset = await theia.asset(found.clip ? found.clip.parent_id : found.id);
  const label = `${asset.title}`;
  if (kind === 'proxy') {
    const d = asset.derivatives.find((x) => x.kind === 'proxy' && x.status === 'ready');
    if (!d) throw new core.Stop(T('proxy pas prêt'));
    const path = await core.download(theia, fs, `/assets/${asset.id}/proxy`, core.proxyPath(root, asset), d.size_bytes, (n) => say(label, n));
    await core.importFile(ppro, await project(), path, found.clip);
    if (core.audioWarning(asset)) clear(status, el('p', { class: 'ok' }, T('Proxy importé.')),
      el('p', { class: 'error' }, T('Le proxy n’a que la première piste son, en stéréo, et ce master en a davantage : Premiere refusera sans doute le remplacement. Importez plutôt le master.')));
    else done(T('Proxy importé.'));
  } else {
    if (asset.archive && asset.archive.kind === 'remote') throw new core.Stop(T('master archivé'));
    const path = await core.download(theia, fs, `/assets/${asset.id}/original`, core.masterPath(root, asset), asset.size_bytes, (n) => say(label, n));
    await core.importFile(ppro, await project(), path, found.clip);
    done(T('Master importé.'));
  }
}

async function thumbnail(img, id) {
  try {
    const bytes = new Uint8Array(await (await theia.request('GET', `/assets/${id}/thumbnail`)).arrayBuffer());
    img.setAttribute('src', `data:image/jpeg;base64,${core.base64(bytes)}`);
  } catch { /* pas de vignette */ }
}

function result(a) {
  const img = el('img', { class: 'thumb', width: '80px', height: '45px' });
  if (a.thumbnail_ready) thumbnail(img, a.id);
  const gone = a.archive && a.archive.kind === 'remote';
  return el('div', { class: 'item' }, img, el('div', { class: 'grow' }, el('div', { class: 'title' }, a.title), el('div', { class: 'soft' }, a.code),
    el('div', { class: 'row' }, el('span', { class: 'link', onclick: run(() => bring(a, 'proxy')) }, T('Importer le proxy')),
      gone ? el('span', { class: 'off' }, T('master archivé')) : el('span', { class: 'link', onclick: run(() => bring(a, 'master')) }, T('Importer le master')))));
}

async function pickFile(types) { return uxp.storage.localFileSystem.getFileForOpening({ types }); }

async function home(me) {
  const list = el('div', {});
  const query = el('input', { type: 'text', placeholder: T('Chercher un média') });
  const search = run(async () => {
    const found = (await theia.search(query.value.trim())).items;
    clear(list, ...(found.length ? found.map(result) : [el('p', { class: 'soft' }, T('Aucun média trouvé.'))]));
  });
  query.addEventListener('keydown', (e) => { if (e.key === 'Enter') search(); });
  const rootName = el('span', { class: 'soft grow' }, saved('root') || T('aucun choisi'));
  const presetName = el('span', { class: 'soft grow' }, saved('preset').split(/[\\/]/).pop() || T('aucun choisi'));
  const title = el('input', { type: 'text' });
  try { title.value = (await sequence()).name; } catch { /* aucune séquence ouverte */ }
  const folders = await theia.folders();
  const folder = el('select', {}, folders.map((f) => el('option', { value: f.id }, f.name)));
  if (folders.length) folder.value = folders.some((f) => f.id === saved('folder')) ? saved('folder') : folders[0].id;
  folder.addEventListener('change', () => saved('folder', folder.value));
  const sent = (asset) => done(`${T('Montage envoyé dans Theia :')} ${asset.title} (${asset.code})`);
  clear(app(), el('div', { class: 'row' }, el('h1', { class: 'grow' }, 'Theia'), el('span', { class: 'soft' }, me.username || ''),
    el('span', { class: 'link', onclick: run(async () => { await uxp.storage.secureStorage.removeItem('token'); login(); }) }, T('Se déconnecter'))),
  el('div', { class: 'row' }, el('button', { onclick: run(async () => {
    const f = await uxp.storage.localFileSystem.getFolder();
    if (f) { saved('root', f.nativePath); rootName.textContent = f.nativePath; }
  }) }, T('Dossier de travail…')), rootName),
  status,
  el('h2', {}, T('Renvoyer le montage')),
  el('label', {}, T('Titre dans Theia')), title, el('label', {}, T('Dossier')), folder,
  el('div', { class: 'row' }, el('button', { onclick: run(async () => {
    const f = await pickFile(['epr']);
    if (f) { saved('preset', f.nativePath); presetName.textContent = f.name; }
  }) }, T('Préréglage d’export…')), presetName),
  el('div', { class: 'row' }, el('button', { onclick: run(async () => {
    const root = await workFolder();
    const seq = await sequence();
    if (!saved('preset')) throw new core.Stop(T('Choisissez un préréglage d’export (.epr).'));
    const out = await core.sendBack({ ppro, theia, fs, root, sequence: seq, preset: saved('preset'), title: title.value.trim() || seq.name,
      folder: folder.value, stamp: new Date().toISOString().replace(/\D/g, '').slice(0, 14), say });
    sent(out.asset);
  }) }, T('Renvoyer'))),
  el('p', {}, el('span', { class: 'link', onclick: run(async () => {
    const masters = await core.useMasters({ ppro, theia, fs, root: await workFolder(), sequence: await sequence(), say });
    done(T(masters.length ? 'Les proxys sont remplacés par leurs masters.' : 'Aucun proxy de Theia dans cette séquence.'));
  }) }, T('Télécharger les masters seulement'))),
  el('p', {}, el('span', { class: 'link', onclick: run(async () => {
    const f = await pickFile(['mov', 'mxf', 'mp4', 'wav', 'm4v', 'ts']);
    if (!f) return;
    sent(await core.upload(theia, fs, f.nativePath, { title: title.value.trim() || f.name, folder: folder.value, filename: f.name }, (n) => say('Envoi dans Theia', n)));
  }) }, T('Envoyer un fichier déjà exporté…'))),
  el('h2', {}, T('Chercher un média')), el('div', { class: 'row' }, query, el('button', { onclick: search }, T('Chercher'))), list);
  search();
}

async function enter(address, token) {
  theia = new core.Theia(address, token, (url, options) => fetch(url, options));
  await home(await theia.me());
}

function login(message) {
  const address = el('input', { type: 'text' });
  address.value = saved('server') || SERVER;
  const token = el('input', { type: 'text' });
  clear(status);
  if (message) failed(new Error(message));
  clear(app(), el('h1', {}, 'Theia'), el('label', {}, T('Adresse de Theia')), address,
    el('label', {}, T('Jeton (Theia → Mon compte → Tokens d’API, permissions « Lire » et « Déposer »)')), token,
    el('button', { onclick: run(async () => {
      const [a, t] = [address.value.trim(), token.value.trim()];
      await enter(a, t);
      saved('server', a);
      await uxp.storage.secureStorage.setItem('token', t);                 // coffre du système, jamais dans un fichier
    }) }, T('Se connecter')), status);
}

async function boot() {
  let token = '';
  try { const raw = await uxp.storage.secureStorage.getItem('token'); if (raw) token = typeof raw === 'string' ? raw : String.fromCharCode(...raw); } catch { /* premier lancement */ }
  if (!token) { login(); return; }
  try { await enter(saved('server') || SERVER, token); } catch (err) { login(err.message); }
}
document.addEventListener('DOMContentLoaded', boot);
