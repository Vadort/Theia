// Paramètres → Sauvegardes de la base (backup-admin.js). node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { backupPayload, needsDestination, replicaText } from '../../mam/ui/static/js/backup-admin.js';

test('seule la destination choisie est envoyée, jours triés, dossier nettoyé', () => {
  const c = { enabled: true, mode: 'daily', time: '03:00', days: [4, 0], every_hours: '6', keep: '7', storage_id: 's', target_id: 't', folder: ' base ' };
  const a = backupPayload({ ...c, destination: 'storage' });
  assert.deepEqual([a.storage_id, a.target_id, a.days, a.keep, a.folder], ['s', null, [0, 4], 7, 'base']);
  const b = backupPayload({ ...c, destination: 'target' });
  assert.deepEqual([b.storage_id, b.target_id], [null, 't']);
  assert.deepEqual([a.local, backupPayload({ ...c, local: false }).local], [true, false]);
});

test('« Où sauvegarder » caché quand seule la copie locale est cochée', () => {
  assert.equal(needsDestination({ local: true, enabled: false }), false);
  assert.equal(needsDestination({ enabled: false }), false);
  assert.equal(needsDestination({ local: true, enabled: true }), true);
  assert.equal(needsDestination({ local: false, enabled: false }), true);
});

test('état de la réplique', () => {
  assert.match(replicaText(null), /Pas de réplique/);
  assert.match(replicaText({ connected: true, lag_bytes: 0, on_replica: false }), /manager.*à jour/);
  assert.match(replicaText({ connected: false, on_replica: true }), /worker.*déconnectée/);
});
