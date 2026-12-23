import test from 'node:test';
import assert from 'node:assert/strict';
import { keepSelected, removeAll } from '../../mam/ui/static/js/selection.js';

test('la sélection suit la liste : les lignes disparues ou reparties sont décochées', () => {
  assert.deepEqual([...keepSelected(new Set(['a', 'b', 'c']), ['c', 'd', 'a'])], ['c', 'a']);
  assert.equal(keepSelected(new Set(['a']), []).size, 0);
});

test('un refus n’arrête pas les autres suppressions', async () => {
  const seen = [];
  const res = await removeAll(['a', 'b', 'c'], async (id) => { seen.push(id); if (id === 'b') throw new Error('job introuvable'); });
  assert.deepEqual(seen, ['a', 'b', 'c']);
  assert.deepEqual(res, { done: 2, errors: ['job introuvable'] });
});
