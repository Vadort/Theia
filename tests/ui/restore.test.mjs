// Paramètres → restaurer la base (restore-admin.js) : textes de l'aperçu, états. node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { countRows, isSwapping, isWorking, warnings } from '../../mam/ui/static/js/restore-admin.js';

test('aperçu : écarts et conséquences en clair', () => {
  const p = { counts: [{ what: 'assets', now: 29, backup: 25 }, { what: 'users', now: 2, backup: 2 }], lost: 5, back: 1, back_without_file: 1, running: 0, upgraded: false };
  assert.deepEqual(countRows(p).map((r) => [r.label, r.diff]), [['Médias', -4], ['Utilisateurs', 0]]);
  const w = warnings(p);
  assert.equal(w.length, 3);
  assert.match(w[0], /^5 médias .*disparaîtront/);
  assert.match(w[2], /sans son fichier/);
  assert.deepEqual(warnings({ ...p, lost: 0, back: 0, back_without_file: 0 }), []);
});

test('états : suivi pendant le travail, annulation impossible pendant l’échange', () => {
  assert.ok(['waiting', 'preparing', 'applying'].every((status) => isWorking({ status })));
  assert.ok(![null, { status: null }, { status: 'ready' }, { status: 'done' }, { status: 'failed' }].some(isWorking));
  assert.ok(isSwapping({ status: 'revert' }) && !isSwapping({ status: 'preparing' }));
});
