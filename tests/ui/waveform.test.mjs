import test from 'node:test';
import assert from 'node:assert/strict';
import { FLOOR_DB, dbHeight, waveformColumns, waveformNote } from '../../mam/ui/static/js/waveform.js';
import { isProcessing } from '../../mam/ui/static/js/views/asset.js';

test('forme d’onde : échelle dB du plancher à 0 dBFS', () => {
  assert.equal(dbHeight(0), 1);
  assert.equal(dbHeight(FLOOR_DB), 0);
  assert.equal(dbHeight(-90), 0);                 // sous le plancher : axe
  assert.equal(dbHeight(-30), 0.5);
  assert.equal(dbHeight(-Infinity), 0);
});

test('forme d’onde : une colonne garde la crête maximale de sa durée (aucun pic perdu)', () => {
  const data = { bucket: 0.1, duration: 1, peaks: [[-60, -60, -60, 0, -60, -60, -60, -60, -60, -30], [-90, -90, -90, -90, -90, -90, -90, -90, -90, -90]] };
  const [left, right] = waveformColumns(data, 2, 1);
  assert.deepEqual(left, [1, 0.5]);               // pic à 0 dB dans la 1re moitié, -30 dB dans la 2de
  assert.deepEqual(right, [0, 0]);
  assert.equal(waveformColumns(data, 20, 1)[0].length, 20);      // plus de colonnes que de mesures : répété
  assert.deepEqual(waveformColumns({ peaks: [] }, 100, 1), []);
  assert.deepEqual(waveformColumns(data, 0, 1), []);
  assert.equal(waveformColumns({ ...data, peaks: [[0], [0], [0]] }, 4, 0.1).length, 2);   // au plus 2 canaux
});

test('forme d’onde : états affichés', () => {
  assert.equal(waveformNote({ status: 'processing' }, null), 'Forme d’onde en préparation…');
  assert.equal(waveformNote({ status: 'pending' }, null), 'Forme d’onde en préparation…');
  assert.equal(waveformNote({ status: 'failed' }, null), 'Forme d’onde indisponible');
  assert.equal(waveformNote({ status: 'ready' }, { channels: 0 }), 'Pas de piste son');
  assert.equal(waveformNote({ status: 'ready' }, { channels: 2 }), null);
  assert.equal(waveformNote(undefined, null), null);
});

test('fiche : relue tant que la forme d’onde est attendue ou en cours', () => {
  const base = { status: 'indexed', media_metadata: { detected_kind: 'video' } };
  const ready = [{ kind: 'thumbnail', status: 'ready' }, { kind: 'proxy', status: 'ready' }];
  assert.equal(isProcessing({ ...base, derivatives: ready }), true);                                        // attendue
  assert.equal(isProcessing({ ...base, derivatives: [...ready, { kind: 'waveform', status: 'processing' }] }), true);
  assert.equal(isProcessing({ ...base, derivatives: [...ready, { kind: 'waveform', status: 'ready' }] }), false);
  assert.equal(isProcessing({ ...base, derivatives: [...ready, { kind: 'waveform', status: 'failed' }] }), false);
  assert.equal(isProcessing({ ...base, derivatives: [{ kind: 'thumbnail', status: 'ready' }, { kind: 'proxy', status: 'failed' }] }), false);
});
