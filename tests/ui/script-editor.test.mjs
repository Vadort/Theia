// Éditeur de la brique « Script » : décalage des lignes et présentation d'un essai (script-editor.js). node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { indent, lineNumbers, trialParts } from '../../mam/ui/static/js/script-editor.js';

test('tabulation : quatre espaces au curseur, ou lignes choisies décalées et ramenées', () => {
  assert.deepEqual(indent('ab', 1, 1), { text: 'a    b', start: 5, end: 5 });
  const moved = indent('if x:\na\n\nb', 6, 10);
  assert.equal(moved.text, 'if x:\n    a\n\n    b');
  const back = indent(moved.text, moved.start, moved.end, true);
  assert.equal(back.text, 'if x:\na\n\nb');
  assert.equal(indent('  a', 3, 3, true).text, 'a');
  assert.equal(lineNumbers('a\nb\n'), '1\n2\n3');
});

test('résultat d’un essai : seulement ce que le script a rendu', () => {
  assert.deepEqual(trialParts({ message: 'ok', data: 0, log: '', error: null, calls: [] }), [['Message', 'ok'], ['Données', '0']]);
  assert.deepEqual(trialParts({ error: 'ValueError', log: 'x' }).map(([k]) => k), ['Erreur', 'Journal']);
});
