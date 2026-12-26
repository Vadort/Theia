import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import fsp from 'node:fs/promises';
import { createRequire } from 'node:module';
import { fs, premiere } from './premiere-sim.mjs';

const core = createRequire(import.meta.url)('../../mam/integrations/adobe/core.js');
const { importFile, sendBack, useMasters } = createRequire(import.meta.url)('../../mam/integrations/adobe/premiere.js');
const ID = '11111111-2222-3333-4444-555555555555';
const PAD = 'x'.repeat(9 * 1024 * 1024);                                       // plus d'un bloc de 8 Mo
const file = (info, pad = '') => Buffer.from(`${JSON.stringify(info)}\n${pad}`);
const probe = async (p) => JSON.parse((await fsp.readFile(p, 'utf8')).split('\n', 1)[0]);

/** Theia simulé : proxy, original, envoi par morceaux (vrai HTTP). */
async function world(t, { master = { rate: 25, duration: 60, start: 0, channels: 2 }, asset = {}, cut = 0 } = {}) {
  const proxy = file({ rate: 25, duration: 60, start: 0, channels: 2 });
  const original = file(master, PAD);
  const detail = { id: ID, code: 'ABC123', title: 'Journal: 20h', filename: 'RUSH 01.mxf', size_bytes: original.length, file_version: 1, archive: null,
    media_metadata: { streams: [{ codec_type: 'video' }, { codec_type: 'audio', channels: 2 }] }, derivatives: [{ kind: 'proxy', status: 'ready', size_bytes: proxy.length }], ...asset };
  const got = { parts: [], calls: [], cut };
  const server = http.createServer(async (req, res) => {
    const chunks = [];
    for await (const c of req) chunks.push(c);
    const body = Buffer.concat(chunks);
    got.calls.push(`${req.method} ${req.url}`);
    const json = (code, o) => { res.writeHead(code, { 'content-type': 'application/json' }); res.end(o ? JSON.stringify(o) : ''); };
    if (req.headers.authorization !== 'Bearer bon') return json(401, { detail: 'non' });
    if (req.method === 'GET' && /\/(proxy|original)$/.test(req.url)) {
      if (got.cut > 0) { got.cut -= 1; return json(503, { detail: 'saturé' }); }
      const data = req.url.endsWith('proxy') ? proxy : original;
      const [, a, b] = /bytes=(\d+)-(\d+)/.exec(req.headers.range);
      const end = Math.min(Number(b), data.length - 1);
      res.writeHead(206, { 'content-range': `bytes ${a}-${end}/${data.length}` });
      return res.end(data.subarray(Number(a), end + 1));
    }
    if (req.method === 'GET') return json(200, detail);
    if (req.url === '/uploads') { got.upload = JSON.parse(body); return json(201, { id: 'u1', part_size: 1000, parts: Math.ceil(got.upload.size_bytes / 1000) }); }
    if (req.method === 'PUT') { got.parts.push(body); return json(204); }
    if (req.url.endsWith('/complete')) return json(201, { id: 'n1', code: 'NEW001', title: got.upload.title });
    return json(204);
  });
  await new Promise((ok) => server.listen(0, '127.0.0.1', ok));
  const root = await fsp.mkdtemp(path.join(os.tmpdir(), 'theia-ppro-'));
  t.after(async () => { server.close(); await fsp.rm(root, { recursive: true }); });
  const theia = new core.Theia(`http://127.0.0.1:${server.address().port}/`, 'bon', fetch);
  const sim = premiere({ probe, exportTo: async (seq, out) => fsp.writeFile(out, `montage ${seq.name} ${'y'.repeat(2500)}`) });
  await importFile(sim.ppro, sim.project, await core.download(theia, fs, `/assets/${ID}/proxy`, core.proxyPath(root, detail), proxy.length));
  const [item] = sim.root.items;
  const inner = sim.sequence('Imbriquée', [[sim.plan(item, 0, 40, 50)]]);
  const seq = sim.sequence('Sujet', [[sim.plan(item, 0, 5, 15), sim.plan(inner.item, 10, 0, 10)]], [[sim.plan(item, 0, 5, 15)]]);
  return { root, theia, detail, got, item, seq, sim, proxyFile: item.path, original };
}
const timing = { every: 5, still: 2, limit: 50 };
const send = (w, more = {}) => sendBack({ ppro: w.sim.ppro, theia: w.theia, fs, root: w.root, sequence: w.seq, preset: '/p.epr', title: 'Sujet monté', folder: 'f1', stamp: '1', timing, ...more });

test('import du proxy : chemin reconnu, mis à la taille de la séquence', async (t) => {
  const w = await world(t);
  assert.deepEqual(core.sourceOf(w.proxyFile), { id: ID, version: 1 });
  assert.deepEqual(core.sourceOf(`C:\\Montage\\theia-${ID}-v3\\proxy\\a.mp4`), { id: ID, version: 3 });
  assert.equal(core.sourceOf('/rushes/autre.mp4'), null);
  assert.equal(path.basename(w.proxyFile), 'Journal_ 20h.mp4');
  assert.equal(w.item.scaled, true);
  await importFile(w.sim.ppro, w.sim.project, w.proxyFile, { tc_in: 3, tc_out: 8 });
  assert.deepEqual(w.sim.root.items[1].points, [3, 8]);
});

test('renvoyer : masters à la place des proxys, export, montage dans Theia', async (t) => {
  const w = await world(t, { cut: 2 });                                          // deux 503 : réessayés
  const out = await send(w);
  assert.equal(out.masters, 1);
  assert.equal(w.item.path, core.masterPath(w.root, w.detail));
  assert.ok((await fsp.readFile(w.item.path)).equals(w.original), 'master identique octet pour octet');
  assert.equal(w.item.changes.length, 1, 'un seul remplacement pour trois plans');
  assert.deepEqual([w.got.upload.title, w.got.upload.filename, w.got.upload.folder_id], ['Sujet monté', 'Sujet monté.mxf', 'f1']);
  assert.ok(Buffer.concat(w.got.parts).equals(await fsp.readFile(out.file)), 'montage reçu en entier');
  assert.equal(out.asset.code, 'NEW001');
  const before = w.got.calls.length;
  await send(w, { stamp: '2' });
  assert.ok(!w.got.calls.slice(before).some((c) => c.endsWith('/original')), 'deuxième envoi : rien à télécharger');
});

for (const [name, master, message] of [['cadence', { rate: 50, duration: 60, start: 0, channels: 2 }, /cadence/], ['durée', { rate: 25, duration: 45, start: 0, channels: 2 }, /décalé/],
  ['timecode', { rate: 25, duration: 60, start: 36000, channels: 2 }, /décalé/], ['pistes son', { rate: 25, duration: 60, start: 0, channels: 8 }, /refuse/]]) {
  test(`renvoyer : ${name} différente du proxy, proxy remis et rien n’est envoyé`, async (t) => {
    const w = await world(t, { master });
    await assert.rejects(send(w), (err) => err instanceof core.Stop && message.test(err.message));
    assert.equal(w.item.path, w.proxyFile);
    assert.equal(w.sim.exports.length, 0);
    assert.equal(w.got.upload, undefined);
  });
}

test('renvoyer : master archivé ou nouvelle version, arrêt avant de toucher au projet', async (t) => {
  for (const [asset, message] of [[{ archive: { kind: 'remote' } }, /archivé/], [{ file_version: 2 }, /nouvelle version/]]) {
    const w = await world(t);
    Object.assign(w.detail, asset);
    await assert.rejects(send(w), message);
    assert.equal(w.item.changes.length, 0);
  }
});

test('jeton refusé, base64, alerte son', async (t) => {
  const w = await world(t);
  await assert.rejects(new core.Theia(w.theia.server, 'faux', fetch).me(), /Jeton refusé/);
  for (const s of ['', 'a', 'ab', 'abc', 'abcd']) assert.equal(core.base64(Buffer.from(s)), Buffer.from(s).toString('base64'));
  assert.equal(core.audioWarning(w.detail), null);
  assert.equal(core.audioWarning({ media_metadata: { streams: Array(8).fill({ codec_type: 'audio', channels: 1 }) } }).channels, 8);
});
