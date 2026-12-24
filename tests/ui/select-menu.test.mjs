// Menu des listes de choix : filtre et chemin des dossiers. node --test tests/ui/
import assert from 'node:assert/strict';
import { test } from 'node:test';

const { matchOptions, splitPath } = await import('../../mam/ui/static/js/select-menu.js');

test('filtre : tous les mots, sans casse ni accents', () => {
  const labels = ['Prêts', 'Rushes', 'Rushes › Jour 1', 'Rushes › Été'];
  assert.deepEqual(matchOptions(labels, ''), [0, 1, 2, 3]);
  assert.deepEqual(matchOptions(labels, 'PRET'), [0]);
  assert.deepEqual(matchOptions(labels, 'rush ete'), [3]);
  assert.deepEqual(matchOptions(labels, 'zzz'), []);
});

test('chemin d’un dossier : parents à part', () => {
  assert.deepEqual(splitPath('Rushes'), ['', 'Rushes']);
  assert.deepEqual(splitPath('A › B › Jour 1'), ['A › B › ', 'Jour 1']);
});
