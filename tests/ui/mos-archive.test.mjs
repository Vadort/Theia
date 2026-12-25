import test from 'node:test';
import assert from 'node:assert/strict';
const { airClock, readiness } = await import('../../mam/ui/static/js/views/rundowns.js');
const { jobLine } = await import('../../mam/ui/static/js/archive.js');
const { allAlerts, systemRows } = await import('../../mam/ui/static/js/views/activity.js');

test('conduite : heure de la rédaction et vidéos à venir', () => {
  assert.equal(airClock('2026-12-25T20:00:00'), '20:00');
  assert.equal(airClock('ce soir'), 'ce soir');
  assert.equal(airClock(null), '');
  assert.equal(readiness({ videos: 0, waiting: 0 }).kind, 'pending');
  assert.equal(readiness({ videos: 3, waiting: 0 }).text, '3 vidéos prêtes');
  assert.deepEqual(readiness({ videos: 3, waiting: 1 }), { kind: 'warn', text: '1 sur 3 à venir' });
});

test('archivage : ligne de suivi du job', () => {
  const job = { action: 'restore_part', status: 'running', detail: 'lecture', progress: 40, error: null, result_asset_id: null };
  assert.equal(jobLine(null), null);
  assert.equal(jobLine(job).progress, 40);
  assert.equal(jobLine({ ...job, status: 'failed', error: 'panne' }).detail, 'panne');
  assert.equal(jobLine({ ...job, action: 'archive', status: 'succeeded' }), null, 'ancien archivage : rien à dire');
  assert.equal(jobLine({ ...job, action: 'archive', status: 'succeeded' }, true).kind, 'ok');
  assert.equal(jobLine({ ...job, status: 'succeeded', result_asset_id: 'x' }).link, 'x');
});

test('état du système : rédactions reliées par MOS', () => {
  const system = { workers: [], services: [{ service: 'workflow', online: true }, { service: 'mos-gateway', online: true }],
    newsrooms: [{ id: 'ncs.a', connected: true, pending: 0, last_seen_seconds: 3, error: false }, { id: 'ncs.b', connected: false, pending: 2, last_seen_seconds: null, error: true }] };
  const rows = systemRows(null, system).filter((r) => r.group === 'Rédaction');
  assert.deepEqual(rows.map((r) => [r.name, r.badge]), [['Conduites (MOS)', 'ok'], ['ncs.a', 'ok'], ['ncs.b', 'error']]);
  assert.equal(rows[2].role, '2 messages en attente d’envoi');
  assert.equal(allAlerts({ ready: null, system, stats: null }).filter((a) => a.includes('ncs.')).length, 1);
});
