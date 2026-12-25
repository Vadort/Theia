import test from 'node:test';
import assert from 'node:assert/strict';
import { marksOf } from '../../mam/ui/static/js/marks.js';

test('repères Subclip, Archivé et fichier absent ; plus rien après une restauration', () => {
  const names = (a) => marksOf(a).map((m) => m.text);
  const archive = { kind: 'remote', target: 'Archive S3', at: '2026-12-24T10:00:00+00:00' };
  assert.deepEqual(names({}), []);
  assert.deepEqual(names({ clip: { id: '1' } }), ['Subclip']);
  assert.deepEqual(names({ archive }), ['Archivé']);
  assert.match(marksOf({ archive })[0].title, /Archive S3/);
  assert.deepEqual(names({ archive: null, restored_at: '2026-12-24T11:00:00+00:00' }), []);
  assert.deepEqual(names({ missing_since: '2026-12-24T11:00:00+00:00' }), ['Haute résolution manquante']);
  assert.deepEqual(names({ archive, restored_at: '2026-12-24T11:00:00+00:00' }), ['Archivé']);
  assert.deepEqual(names({ clip: { id: '1' }, archive }), ['Subclip', 'Archivé']);
});
