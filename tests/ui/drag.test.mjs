// Glisser des médias vers un dossier (drag.js) : ce qui est emporté, et où l'on peut déposer. node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { pickSelection } from '../../mam/ui/static/js/bulk.js';
import { draggedAssets, dropPlan } from '../../mam/ui/static/js/drag.js';

const folders = [{ id: 'a', rights: ['read', 'edit'] }, { id: 'b', rights: ['read', 'edit'] }, { id: 'c', rights: ['read'] }];
const items = [{ id: '1', folder_id: 'a' }, { id: '2', folder_id: 'b' }, { id: '3', folder_id: 'c' }];

test('partir d’un média coché emporte la sélection, sinon ce média seul', () => {
  assert.deepEqual(draggedAssets(items[0], items, new Set(['1', '2'])), [items[0], items[1]]);
  assert.deepEqual(draggedAssets(items[2], items, new Set(['1', '2'])), [items[2]]);
  assert.deepEqual(draggedAssets(items[0], items, new Set()), [items[0]]);
});

test('dépôt : les médias déjà dans le dossier sont laissés, un seul refus interdit le dossier', () => {
  assert.deepEqual(dropPlan([items[0], items[1]], folders[1], folders), { ok: true, moving: [items[0]] });
  assert.equal(dropPlan([items[1]], folders[1], folders).ok, false);           // rien à déplacer
  assert.equal(dropPlan([items[0], items[2]], folders[1], folders).ok, false); // origine en lecture seule
  assert.equal(dropPlan([items[0]], folders[2], folders).ok, false);           // cible en lecture seule
  assert.equal(dropPlan([items[0]], undefined, folders).ok, false);
});

test('clics sur les médias : même logique qu’un explorateur de fichiers', () => {
  const ids = ['a', 'b', 'c', 'd', 'e'];
  const checked = new Set();
  const pick = (id, options) => { const next = pickSelection(checked, ids, id, options); return [next, [...checked].sort().join('')]; };
  assert.deepEqual(pick('c', { mode: 'toggle', anchor: 'a', current: 'a' }), ['c', 'ac']);       // clic sur a, Ctrl + clic sur c
  assert.deepEqual(pick('a', { mode: 'toggle', anchor: 'c' }), ['a', 'c']);                      // Ctrl + clic de nouveau : retiré
  assert.deepEqual(pick('d', { mode: 'range', anchor: 'b' }), ['b', 'bcd']);                     // Maj + clic : la plage remplace
  assert.deepEqual(pick('a', { mode: 'range', anchor: 'b' }), ['b', 'ab']);                      // autre Maj + clic : même départ
  assert.deepEqual(pick('e', { mode: 'range', anchor: 'd', keep: true }), ['d', 'abde']);        // Ctrl + Maj : s'ajoute
  assert.deepEqual(pick('c', { mode: 'range', anchor: 'disparu' }), ['c', 'c']);                 // départ masqué par un filtre
  assert.deepEqual(pick('zz', { mode: 'toggle', anchor: 'c' }), ['c', 'c']);
});
