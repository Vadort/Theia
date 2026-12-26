import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import fsp from 'node:fs/promises';
import fss from 'node:fs';
import { createRequire } from 'node:module';
import { fs } from './premiere-sim.mjs';
import { aftereffects } from './aftereffects-sim.mjs';

const require = createRequire(import.meta.url);
const core = require('../../mam/integrations/adobe/core.js');
const { host, importFile } = require('../../mam/integrations/adobe/aftereffects.js');
const ID = '11111111-2222-3333-4444-555555555555';
const info = (file) => JSON.parse(fss.readFileSync(file, 'utf8').split('\n', 1)[0]);

const MASTER = { width: 1920, height: 1080, rate: 25, duration: 60, audio: true };
async function world(t, { master = MASTER, ends } = {}) {
  const files = { proxy: Buffer.from(`${JSON.stringify({ width: 960, height: 540, rate: 25, duration: 60, audio: true })}\n`), original: Buffer.from(`${JSON.stringify(master)}\nxxxx`) };
  const asset = { id: ID, code: 'ABC123', title: 'Journal: 20h', filename: 'RUSH 01.mxf', size_bytes: files.original.length, file_version: 1, archive: null, duration_seconds: 60,
    media_metadata: { streams: [{ codec_type: 'video', codec_name: 'prores', width: 1920, height: 1080, r_frame_rate: '25/1' }, { codec_type: 'audio', channels: 2 }] } };
  const got = {};
  const server = http.createServer(async (req, res) => {
    const chunks = [];
    for await (const c of req) chunks.push(c);
    const json = (code, o) => { res.writeHead(code, { 'content-type': 'application/json' }); res.end(o ? JSON.stringify(o) : ''); };
    const kind = /\/(proxy|original)$/.exec(req.url);
    if (kind) { const d = files[kind[1]]; res.writeHead(206, { 'content-range': `bytes 0-${d.length - 1}/${d.length}` }); return res.end(d); }
    if (req.method === 'GET') return json(200, asset);
    if (req.url === '/uploads') { got.upload = JSON.parse(Buffer.concat(chunks)); return json(201, { id: 'u1', part_size: 1e6, parts: 1 }); }
    if (req.method === 'PUT') { got.body = Buffer.concat(chunks); return json(204); }
    return json(req.url.endsWith('/complete') ? 201 : 204, req.url.endsWith('/complete') ? { id: 'n1', title: got.upload.title } : null);
  });
  await new Promise((ok) => server.listen(0, '127.0.0.1', ok));
  const root = await fsp.mkdtemp(path.join(os.tmpdir(), 'theia-ae-'));
  t.after(async () => { server.close(); await fsp.rm(root, { recursive: true }); });
  const theia = new core.Theia(`http://127.0.0.1:${server.address().port}`, 'bon', fetch);
  const sim = aftereffects({ info, ends, render: (comp, file) => fss.writeFileSync(file, 'rendu'.repeat(600)) });
  const proxy = await core.download(theia, fs, `/assets/${ID}/proxy`, core.proxyPath(root, asset), files.proxy.length);
  await host.bring(sim.ae, { path: proxy, asset, kind: 'proxy' });
  const [item] = sim.items;
  const plan = sim.layer(item, 2, 5, 15);
  const full = sim.layer(item);
  const work = sim.comp('Habillage', [plan, sim.layer(sim.comp('Dedans', [full])), { name: 'Texte', source: null }]);
  sim.ae.app.project.activeItem = work;
  const send = (preset = 'ProRes') => host.sendBack({ native: sim.ae, theia, fs, root, work, preset, title: 'Générique', folder: 'f1', stamp: '1', timing: { every: 5, still: 2, limit: 50 } });
  return { sim, item, plan, full, work, asset, proxy, got, send, root };
}

test('le proxy est importé à la taille du master', async (t) => {
  const w = await world(t);
  assert.deepEqual([w.item.width, w.item.height, w.item.frameRate, w.item.duration, w.item.proxySource.file], [1920, 1080, 25, 60, w.proxy]);
  assert.equal(await host.work(w.sim.ae), w.work);
  const cut = importFile(w.sim.ae, w.proxy, { asset: w.asset, kind: 'proxy', clip: { title: 'But', tc_in: 12, tc_out: 3725 } });
  assert.equal(cut.comment, 'But : 00:00:12 → 01:02:05');
  for (const more of [{ media_metadata: { streams: [{ codec_type: 'audio' }] } }, { duration_seconds: 10801 }]) assert.throws(() => importFile(w.sim.ae, w.proxy, { asset: { ...w.asset, ...more }, kind: 'proxy' }), core.Stop);
  w.sim.ae.app.project.activeItem = w.item;
  await assert.rejects(host.work(w.sim.ae), /composition/);
});

test('renvoi : masters reliés, son rétabli, seule cette composition est rendue', async (t) => {
  const w = await world(t);
  const other = w.sim.queue.items.add(w.sim.comp('Autre', []));
  const out = await w.send();
  assert.equal(out.masters, 1);
  assert.equal(w.item.proxySource, null);
  assert.match(w.item.file, /master\/RUSH 01\.mxf$/);
  assert.ok(w.plan.audioEnabled && w.full.audioEnabled);
  assert.deepEqual(w.sim.log.rendered, ['Habillage']);
  assert.deepEqual(w.sim.list, [other]);
  assert.equal(other.status, w.sim.ae.RQItemStatus.QUEUED);
  assert.deepEqual([w.got.upload.filename, w.got.upload.folder_id, w.got.body.length], ['Générique.mov', 'f1', 3000]);
  assert.equal(w.sim.log.undo, 0);
});

for (const [name, master, message] of [['autre taille', { ...MASTER, width: 1280, height: 720 }, /taille/], ['autre cadence', { ...MASTER, rate: 50 }, /cadence/i], ['plus court', { ...MASTER, duration: 40 }, /décalé/], ['pixels non carrés', { ...MASTER, ratio: 1.33 }, /taille/]]) {
  test(`master refusé (${name}) : proxys remis, rien d'envoyé`, async (t) => {
    const w = await world(t, { master });
    const before = w.full.outPoint;
    await assert.rejects(w.send(), message);
    assert.deepEqual([w.item.width, w.item.height, w.item.frameRate, w.item.duration, w.item.proxySource.file], [1920, 1080, 25, 60, w.proxy]);
    assert.equal(w.full.outPoint, before);
    assert.equal(w.got.upload, undefined);
    assert.equal(w.sim.log.undo, 0);
  });
}

test('rendu échoué ou arrêté, suite d’images : rien d’envoyé, file de rendu remise en ordre', async (t) => {
  for (const ends of ['ERR_STOPPED', 'USER_STOPPED']) {
    const w = await world(t, { ends });
    await assert.rejects(w.send(), /échoué|arrêté/);
    assert.deepEqual([w.got.upload, w.sim.list.length], [undefined, 0]);
  }
  const w = await world(t);
  assert.deepEqual(await host.presets(w.sim.ae, w.work), ['ProRes', 'Séquence PNG']);
  assert.equal(w.sim.list.length, 0);
  await assert.rejects(w.send('Séquence PNG'), /fichier vidéo/);
  await assert.rejects(w.send('Inconnu'), /introuvable/);
  assert.equal(w.sim.list.length, 0);
});
